"""Model provenance and counted review requirements."""
import hashlib
import json
import os
from pathlib import Path
import re

from policy import MERGE_VERDICTS, review_has_evidence

def load_registry(additional_models=None):
    registry = json.loads(Path(__file__).with_name("review-policy.json").read_text())
    if not additional_models:
        return registry
    data = json.loads(Path(additional_models).read_text())
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, dict):
        raise ValueError("The local reviewer registry needs a models object")
    for uid, model in models.items():
        if (not re.fullmatch(r"[A-Za-z0-9._-]+", uid) or uid in registry["models"]
                or not isinstance(model, dict) or type(model.get("reviewer_level")) is not int
                or not 3 <= model["reviewer_level"] <= 5):
            raise ValueError("Each local reviewer needs a distinct model UID and a level from 3 to 5")
    registry["models"].update(models)
    encoded = json.dumps(registry, sort_keys=True, separators=(",", ":")).encode()
    registry["source_revision"] = hashlib.sha256(encoded).hexdigest()
    return registry


REGISTRY = load_registry(os.environ.get("YF_REVIEW_MODELS_FILE"))
DEFAULT_MODEL = REGISTRY["default_model"]


def reviewer_level(model):
    return REGISTRY["models"].get(model, {}).get("reviewer_level")


def review_receipt(review, purpose):
    model = review["agent"].get("model")
    result = {
        "head": review["head"], "base": review["base"], "verdict": review["verdict"],
        "agent": review["agent"], "purpose": purpose, "reviewer_level": reviewer_level(model),
        "registry": REGISTRY["source_revision"], "followups": review.get("followups", []),
    }
    if purpose == "counted":
        result.update(evidence=review.get("evidence", {}), split_evidence=review.get("split_evidence"))
    return result


def review_status(job, head, base):
    risk = job.get("risk", "high")
    rule = REGISTRY["risk_requirements"][risk]
    writers = job.get("writer_sessions", [])
    author_verified = bool(writers) and all(isinstance(session, str) and session.strip() for session in writers)
    writer_sessions = set(writers) if author_verified else set()
    counted = []
    attempts = 0
    attempts_by_model = {}
    rejected = False
    seen = set()
    followups = {}
    for entry in job.get("review_history", []):
        model = entry["agent"].get("model")
        session = entry["agent"].get("session")
        fresh = isinstance(session, str) and session.strip() and session not in seen
        if fresh:
            seen.add(session)
        if entry["head"] != head or entry["base"] != base:
            continue
        if entry.get("purpose") == "counted":
            attempts += 1
            if model:
                attempts_by_model[model] = attempts_by_model.get(model, 0) + 1
        if entry["verdict"] not in MERGE_VERDICTS:
            if entry["verdict"] == "REJECT":
                rejected = True
            counted.clear()
            followups.clear()
            continue
        if entry["verdict"] == "MERGE WITH ISSUES":
            followups.update(dict.fromkeys(entry.get("followups", [])))
        level = reviewer_level(model)
        if (
            author_verified and entry.get("purpose") == "counted"
            and review_has_evidence(entry, risk_level=risk, factors=job.get("flags", ()))
            and (not job.get("split") or entry.get("split_evidence"))
            and entry.get("registry") == REGISTRY["source_revision"]
            and level is not None and level == entry.get("reviewer_level") and level >= rule["minimum_level"]
            and fresh and session not in writer_sessions
        ):
            counted.append({"model": model, "session": session, "level": level})
    return {
        **rule, "risk": risk, "head": head, "base": base, "author_verified": author_verified,
        "counted": counted, "attempts": attempts, "attempts_by_model": attempts_by_model, "rejected": rejected,
        "followups": list(followups),
        "satisfied": not rejected and len(counted) >= rule["required_count"],
        "registry": REGISTRY["source_revision"],
    }
