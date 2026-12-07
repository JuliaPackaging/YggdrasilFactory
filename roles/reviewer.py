"""Collect exact-head evidence without checking out pull request code."""
import base64
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from github import GitHub, GitHubError
from policy import CRITERIA, MAX_DIFF, MERGE_VERDICTS, VERDICTS, diff_flags, flags, short
from roles.guidance import trusted_guidance
from roles.runner import RoleError
from tools.upstream import collect_failing_buildkite_logs


def split_proposal(value):
    if not isinstance(value, dict) or type(value.get("needs_decision")) is not bool:
        raise ValueError("Invalid split proposal")
    try:
        return {
            "keep": short(value.get("keep")), "defer": short(value.get("defer")),
            "invariant": short(value.get("invariant")),
            "follow_up_title": short(value.get("follow_up_title"), 180),
            "needs_decision": value["needs_decision"],
        }
    except ValueError as error:
        raise ValueError("Invalid split proposal") from error


def https_url(value):
    value = short(value)
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or not url.path.strip("/"):
        raise ValueError("An upstream location must be an HTTPS project or issue URL")
    return value


def upstream_redirect(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid upstream redirect")
    target = value.get("upstream_target")
    result = {
        "upstream_repo": https_url(value.get("upstream_repo")),
        "upstream_target": target if target == "new" else https_url(target),
        "upstream_title": short(value.get("upstream_title"), 180),
        "root_cause": short(value.get("root_cause"), 800),
        "isolated_mwe": short(value.get("isolated_mwe"), 1200),
    }
    if value.get("downstream_followup") is not None:
        result["downstream_followup"] = short(value["downstream_followup"])
    return result


def review_input(github, pull, checks, recipe, issue, *, log_fetcher=None):
    number, sha = pull["number"], pull["head"]["sha"]
    files = github.pull_files(number)
    diff = github.pull_diff(number)
    current = github.pull(number)
    if current["head"]["sha"] != sha or current["base"]["sha"] != pull["base"]["sha"]:
        return None, set()
    if len(diff.encode()) > MAX_DIFF or len(files) != current["changed_files"] or len(files) > 80:
        raise RoleError("Diff is incomplete or exceeds the review limit")
    candidate = github.contents(github.push, f"{recipe}/build_tarballs.jl", sha)
    if not isinstance(candidate, dict) or candidate.get("type") != "file" or candidate.get("encoding") != "base64":
        raise RoleError("The exact candidate recipe is unavailable for review")
    recipe_content = base64.b64decode(candidate["content"])
    if len(recipe_content) > MAX_DIFF:
        raise RoleError("The candidate recipe exceeds the review limit")
    try:
        recipe_text = recipe_content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RoleError("The candidate recipe must be UTF-8") from error
    data = {
        "issue": issue["url"], "issue_title": issue["title"], "pr": pull["html_url"],
        "head": sha, "base": pull["base"]["sha"], "recipe": recipe, "diff": diff,
        "checks": checks, "recipe_content": recipe_text,
        "trusted_guidance": trusted_guidance(github, pull["base"]["sha"]),
    }
    if log_fetcher is not None:
        ci_logs = collect_failing_buildkite_logs(checks, fetcher=log_fetcher)
        if ci_logs:
            data["ci_logs"] = ci_logs
    elif isinstance(github, GitHub):
        ci_logs = collect_failing_buildkite_logs(checks)
        if ci_logs:
            data["ci_logs"] = ci_logs
    pr_comments = []
    for method in ("issue_comments", "pull_review_comments"):
        fn = getattr(github, method, None)
        if callable(fn):
            try:
                rows = fn(number)
            except GitHubError:
                rows = None
            if isinstance(rows, list):
                pr_comments.extend(rows)
    if pr_comments:
        data["pr_comments"] = pr_comments[-25:]
    return data, diff_flags(diff, files, recipe)


def text(name, value, limit=500):
    """`short`, naming the review field so a rejected result can be diagnosed."""
    try:
        return short(value, limit)
    except ValueError as error:
        raise ValueError(f"Review {name}: {error}") from None


def review(agent, model, data):
    with tempfile.TemporaryDirectory(prefix="yggdrasil-review-") as scratch:
        raw, identity = agent.run("reviewer", model, data, Path(scratch))
    verdict = raw.get("verdict")
    if verdict == "MERGE-WITH-ISSUES":
        verdict = "MERGE WITH ISSUES"
    if not isinstance(verdict, str) or verdict not in VERDICTS:
        raise ValueError("Invalid reviewer verdict")
    evidence = raw.get("evidence")
    keys = {"provenance", "matrix", "abi_products", "jll_smoke", "audit_license"}
    if not isinstance(evidence, dict) or set(evidence) != keys:
        raise ValueError("Review misses evidence fields")
    evidence = {
        key: text(f"evidence.{key}", value, 700) if value is not None else None
        for key, value in evidence.items()
    }
    findings = raw.get("findings", [])
    followups = raw.get("followups", [])
    if not isinstance(findings, list) or not isinstance(followups, list):
        raise ValueError("Invalid review findings")
    if len(findings) > 8 or len(followups) > 8:
        raise ValueError("Too many review findings")
    if verdict == "CHANGES" and not findings or verdict == "MERGE WITH ISSUES" and not followups:
        raise ValueError("Review verdict requires actionable records")
    needs_verification = raw.get("needs_verification", False)
    if type(needs_verification) is not bool or (needs_verification and verdict != "CHANGES"):
        raise ValueError("needs_verification is a boolean CHANGES modifier")
    criterion = raw.get("criterion")
    if criterion is not None and (not isinstance(criterion, str) or criterion not in CRITERIA):
        raise ValueError("Invalid risk criterion")
    result = {
        "verdict": verdict, "flags": sorted(flags(raw)), "evidence": evidence,
        "findings": [text(f"finding {index}", item) for index, item in enumerate(findings, 1)],
        "followups": [text(f"follow-up {index}", item) for index, item in enumerate(followups, 1)],
        "reason": text("reason", raw.get("reason")), "head": data["head"], "base": data["base"], "agent": identity,
    }
    if criterion is not None:
        result["criterion"] = criterion
    if verdict == "SPLIT":
        result["split_proposal"] = split_proposal(raw.get("split_proposal"))
    if verdict == "UPSTREAM":
        result["upstream_redirect"] = upstream_redirect(raw.get("upstream_redirect"))
    if data.get("split") and verdict in MERGE_VERDICTS and raw.get("split_evidence") is not None:
        result["split_evidence"] = short(raw["split_evidence"], 700)
    if needs_verification:
        result["needs_verification"] = True
    return result
