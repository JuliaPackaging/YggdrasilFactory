#!/usr/bin/env python3
"""Single YggdrasilFactory scheduler and operator commands."""
import argparse
import base64
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import uuid

from github import ACTIVE, INACTIVE, GitHub, GitHubError, State
from policy import (
    CRITICAL, FLAGS, MAINTAINER_ONLY, MERGE_VERDICTS, RECIPE, ci_state, flags, recommendation, risk, short,
)
from review_levels import REGISTRY, review_receipt, review_status, reviewer_level
from roles.reviewer import review, review_input
from roles.runner import MODEL, Devin, RoleError, attribution
from roles.worker import implement

TARGET = "JuliaPackaging/Yggdrasil"
FACTORY = "JuliaPackaging/YggdrasilFactory"
TERMINAL = {"inactive", "merged", "closed"}
MAX_ROUNDS = 3
JOB_CALL_LIMIT = 12
LEASE_SECONDS = 3600
CI_HOURS = 18
OPERATOR_ACTIONS = {"activate", "pause", "published", "link-follow-up"}
COUNTED_REVIEW = "NEEDS COUNTED REVIEW"


class LeaseBusy(RuntimeError):
    pass


class OperatorRequestError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def expires(*, seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def label_names(issue):
    return {entry["name"] for entry in issue["labels"]["nodes"]}


def active_issue(issue, cutoff, job, *, backfill=False):
    if issue["state"] != "OPEN" or (job and job["phase"] in TERMINAL):
        return False
    if job and "enroll" in job:
        return job["enroll"]
    if backfill and issue["createdAt"] <= cutoff:
        return False
    labels = label_names(issue)
    if INACTIVE in labels:
        return False
    return ACTIVE in labels or issue["createdAt"] > cutoff


def task_branch(number, key):
    return f"yggdrasil-factory/issue-{number}-{key}"


def marker(number, operation):
    return f"Factory-Operation: issue-{number}/{operation}"


def new_job():
    return {"phase": "triage", "calls": 0, "rounds": 0, "strong_used": False}


def operator_note(job):
    return next(
        (note["reason"] for note in reversed(job.get("operator_notes", [])) if note["action"] == "activate"),
        None,
    )


def stop(job, reason, verdict="DECISION"):
    job.update(phase="decision", reason=reason, recommendation=verdict)


def review_snapshot(job):
    if job["phase"] != "ready":
        return job
    view = dict(job)
    review = job.get("review", {})
    if not review.get("head") or not review.get("base"):
        view.update(phase="review", recommendation=COUNTED_REVIEW, reason="Review the current candidate.")
        return view
    status = review_status(job, review["head"], review["base"])
    view["review_requirements"] = status
    if status["rejected"]:
        stop(view, "A REJECT review blocks this head and base.", "REJECT")
    elif not status["satisfied"]:
        view.update(phase="review", recommendation=COUNTED_REVIEW, reason="Counted review requirements are pending.")
    elif status["maintainer_decision"]:
        stop(view, "High-risk work needs a maintainer decision. The counted review is recorded.")
    return view


class Master:
    def __init__(self, github, store, agent, args):
        self.gh, self.store, self.agent, self.args = github, store, agent, args
        self.data = None
        self.token = None

    def load(self):
        self.data = self.store.load()
        if self.data and (self.data["version"] != 1 or self.data["target"] != self.gh.target
                          or self.data["push"] != self.gh.push):
            raise ValueError("Runtime state uses a different schema or target/push repository")
        return self.data

    def claim(self):
        loaded = self.load()
        if loaded is None:
            self.store.init_branch()
            self.data = self.load()
        if self.data is None:
            self.data = {
                "version": 1, "target": self.gh.target, "push": self.gh.push, "cutoff": now(),
                "bootstrapped": False, "labels_ready": False, "jobs": {}, "day": "", "calls": 0,
            }
        if self.data.get("lease", {}).get("until", "") > now():
            return False
        self.token = uuid.uuid4().hex
        self.data["lease"] = {"token": self.token, "until": expires(seconds=LEASE_SECONDS)}
        self.save("claim scheduler lease")
        return True

    def save(self, message):
        if self.token and self.data.get("lease", {}).get("token") == self.token:
            self.data["lease"]["until"] = expires(seconds=LEASE_SECONDS)
        self.store.save(self.data, message)

    def renew_if_needed(self):
        if self.token and self.data["lease"]["until"] <= expires(seconds=600):
            self.save("renew scheduler lease")

    def release(self):
        # Reload so an interrupted mutation never overwrites a newer remote state.
        self.load()
        if self.data and self.data.get("lease", {}).get("token") == self.token:
            del self.data["lease"]
            self.save("release scheduler lease")

    def snapshot(self, *, summary=False, number=None):
        state = self.load()
        cutoff = state["cutoff"] if state else now()
        jobs = state["jobs"] if state else {}
        if number is not None:
            issue = self.gh.issue(number)
            stored = jobs.get(str(number))
            job = dict(review_snapshot(stored)) if stored else {}
            if "pending" in job:
                job["pending"] = {key: value for key, value in job["pending"].items()
                                  if key not in {"additions", "deletions"}}
            result = {
                "issue": issue["html_url"], "title": issue["title"], "state": issue["state"],
                "labels": [label["name"] for label in issue["labels"]], "job": job,
            }
            print(json.dumps(result, indent=2))
            return
        issues = self.gh.issues()
        enrolled = [
            issue["number"] for issue in issues if active_issue(
                issue, cutoff, jobs.get(str(issue["number"])), backfill=bool(state and not state["bootstrapped"]),
            )
        ]
        result = {
            "target": self.gh.target, "cutoff": cutoff, "initialized": bool(state),
            "issues": len(issues), "open_issues": sum(issue["state"] == "OPEN" for issue in issues),
        }
        if summary:
            jobs = {key: review_snapshot(job) for key, job in jobs.items()}
            result.update(
                enrolled_count=len(enrolled), enrolled_sample=enrolled[:20],
                phases=dict(Counter(job["phase"] for job in jobs.values())),
            )
            for phase in ("decision", "ready", "review"):
                result[phase] = [
                    {"issue": int(key), **{field: job[field] for field in
                                          ("pr_url", "recommendation", "reason", "review_requirements")
                                          if field in job}}
                    for key, job in sorted(jobs.items(), key=lambda item: int(item[0]))
                    if job["phase"] == phase and job.get("enroll") is not False
                ][:12]
        else:
            result.update(enrolled=enrolled, jobs={key: review_snapshot(job) for key, job in jobs.items()})
        print(json.dumps(result, indent=2))

    def reconcile_labels(self, issues):
        before = self.data["cutoff"]
        jobs = self.data["jobs"]
        outstanding = 0
        for issue in sorted(issues, key=lambda row: row["createdAt"] <= before):
            key = str(issue["number"])
            job = jobs.get(key)
            active = active_issue(issue, before, job, backfill=not self.data["bootstrapped"])
            if job and not active and job["phase"] != "merged":
                pull = None
                if job.get("pr") and not job.get("pr_unavailable"):
                    try:
                        pull = self.gh.pull(job["pr"])
                    except GitHubError as error:
                        if error.status not in {404, 410}:
                            raise
                        job["pr_unavailable"] = True
                        job.pop("recommendation", None)
                        job["reason"] = str(error)
                        self.save(f"record unavailable PR for issue {key}")
                if pull and pull["merged"]:
                    self.mark_merged(job, pull)
                    self.save(f"observe merge for issue {key}")
                elif issue["state"] != "OPEN" and job["phase"] not in TERMINAL:
                    job["phase"] = "closed"
                    self.save(f"close task {key}")
            labels = label_names(issue)
            expected = {ACTIVE if active else INACTIVE}
            if labels & {ACTIVE, INACTIVE} != expected:
                outstanding += 1
                if outstanding <= self.args.label_batch:
                    self.renew_if_needed()
                    self.gh.set_label(issue["number"], active, labels)
                    issue["labels"]["nodes"] = [
                        {"name": name} for name in sorted(labels - {ACTIVE, INACTIVE} | expected)
                    ]
        if outstanding <= self.args.label_batch and not self.data["bootstrapped"]:
            self.data["bootstrapped"] = True
            self.save("complete issue label backfill")
        return outstanding

    def model(self, job):
        selected = job.get("strong_model")
        if selected and selected != self.args.strong_model:
            raise RoleError(f"Opt in to the assigned escalation model {selected} before resuming the task")
        return selected or MODEL

    def escalation(self, job, reason):
        if self.args.strong_model and not job["strong_used"]:
            job.update(strong_used=True, strong_model=self.args.strong_model, reason=reason)
        else:
            stop(job, f"Escalation needs maintainer attention. {reason}")

    def spend(self, job):
        day = now()[:10]
        if self.data["day"] != day:
            self.data.update(day=day, calls=0)
        if job["calls"] >= JOB_CALL_LIMIT:
            stop(job, "Task exhausted its model-call allowance")
            self.save("record task call limit")
            return False
        if self.data["calls"] >= self.args.daily_calls:
            return False
        self.data["calls"] += 1
        job["calls"] += 1
        self.save("reserve one Devin call")
        return True

    def has_budget(self):
        return self.data["day"] != now()[:10] or self.data["calls"] < self.args.daily_calls

    def triage(self, issue, job):
        if not self.spend(job):
            return
        data = {
            "issue": issue["url"], "title": issue["title"],
            "body": self.gh.issue_body(issue["number"])[:18_000], "policy_flags": sorted(FLAGS),
            "operator_note": operator_note(job),
        }
        with tempfile.TemporaryDirectory(prefix="yggdrasil-triage-") as scratch:
            result, identity = self.agent.run("triage", MODEL, data, Path(scratch))
        route, difficulty, recipe = result.get("route"), result.get("difficulty"), result.get("recipe")
        factors = flags(result)
        reason = short(result.get("reason"))
        if route not in ("WORK", "DECISION", "INACTIVE") or difficulty not in ("easy", "medium", "hard"):
            raise ValueError("Invalid triage route or difficulty")
        job.update(difficulty=difficulty, flags=sorted(factors), reason=reason, triage_agent=identity)
        if route == "INACTIVE" and not factors & MAINTAINER_ONLY:
            job["phase"] = "inactive"
        elif (route != "WORK" or not isinstance(recipe, str) or not RECIPE.fullmatch(recipe)
              or factors & MAINTAINER_ONLY or CRITICAL.match(recipe)):
            stop(job, reason)
        else:
            job.update(recipe=recipe, risk=risk(recipe, factors), phase="work")
            if difficulty == "hard":
                self.escalation(job, reason)
        self.save(f"record triage for issue {issue['number']}")

    def work(self, issue, job, pull=None):
        number = issue["number"]
        if pull is not None:
            if not pull["draft"] or pull["head"]["sha"] != job["owned_head"]:
                stop(job, "The maintainer owns edits to this PR head")
                self.save(f"hand off issue {number}")
                return
            base, parent = pull["base"]["sha"], job["owned_head"]
        else:
            upstream = self.gh.repo(self.gh.target)["default_branch"]
            base = self.gh.branch(self.gh.target, upstream)
            if self.gh.push != self.gh.target and self.gh.branch(self.gh.push, upstream) != base:
                stop(job, "Sync the push fork with Yggdrasil master before publishing a new branch")
                self.save(f"wait for fork sync for issue {number}")
                return
            job.update(branch_base=base, base_branch=upstream)
            parent = base
        if not self.spend(job):
            return
        data = {
            "issue": issue["url"], "title": issue["title"], "base": base,
            "body": self.gh.issue_body(number)[:18_000],
            "recipe": job["recipe"], "assessment": job["reason"],
            "review": job.get("review"), "parent": parent,
            "operator_note": operator_note(job), "split": job.get("split"),
        }
        result, identity, additions, deletions = implement(
            self.gh, self.agent, self.model(job), recipe=job["recipe"],
            base=base, parent=parent, data=data,
        )
        reason = short(result.get("reason"))
        status = result.get("status")
        if status == "READY":
            factors = set(job["flags"]) | set(result["publication_factors"])
            job.update(flags=sorted(factors), risk=risk(job["recipe"], factors))
            operation_id = uuid.uuid4().hex
            if not job.get("pr"):
                job["branch"] = task_branch(number, operation_id[:16])
                if self.gh.branch(self.gh.push, job["branch"]):
                    raise RoleError("The newly reserved factory branch already exists")
            job["pending"] = {
                "id": operation_id, "parent": parent, "agent": identity,
                "guidance_base": base,
                "validation": short(result.get("validation")),
                "additions": {path: base64.b64encode(value).decode() for path, value in additions.items()},
                "deletions": deletions,
            }
            job["phase"] = "publish"
        elif status == "ESCALATE":
            self.escalation(job, reason)
        elif status == "DECISION":
            stop(job, reason)
        else:
            raise ValueError("Invalid worker status")
        self.save(f"record worker result for issue {number}")

    def publish(self, issue, job):
        number, pending = issue["number"], job["pending"]
        branch, parent = job["branch"], pending["parent"]
        operation = marker(number, pending["id"])
        expected = pending.get("head")
        if expected and not job.get("pr"):
            matches = self.gh.owned_pulls(branch)
            if matches:
                self.record_publication(issue, job, expected, matches)
                return
        sha = self.gh.branch(self.gh.push, branch)
        if job.get("pr"):
            pull = self.poll_pull(issue, job, publishing=sha)
            if pull is None:
                return
            if not pull["draft"] or pull["head"]["sha"] != sha:
                raise RoleError("The PR changed during publication. Maintainer review is required.")
        if expected and sha != expected:
            raise RoleError("Factory branch no longer points at the reserved commit")
        if sha is None:
            if job.get("pr") or parent != job["branch_base"]:
                raise RoleError("Factory branch disappeared during publication")
            self.renew_if_needed()
            self.gh.create_branch(self.gh.push, branch, parent)
            sha = parent
        if sha == parent:
            self.renew_if_needed()
            sha = self.gh.commit_files(
                branch, parent, f"Update {job['recipe']} for issue {number}",
                f"{operation}\n\n{attribution(pending['agent'])}",
                {path: base64.b64decode(value) for path, value in pending["additions"].items()},
                pending["deletions"],
            )
        elif not expected:
            commit = self.gh.commit_info(self.gh.push, sha)
            parents = [entry["sha"] for entry in commit["parents"]]
            if parents != [parent] or operation not in commit["message"].splitlines():
                raise RoleError("Factory branch moved outside the reserved publication")
        if expected is None:
            pending["head"] = sha
            self.save(f"record reserved commit for issue {number}")
        matches = []
        if not job.get("pr"):
            matches = self.gh.owned_pulls(branch)
            if not matches:
                pending_agent = pending["agent"]
                operator = self.gh.request("user")["login"]
                provenance = attribution(pending_agent)
                body = (
                    f"> 🚧 **UNREVIEWED — awaiting maintainer review.** Filed by an AI agent running as @{operator}.\n"
                    f"> Harness: {pending_agent['harness']} · Model: {pending_agent['model']}\n"
                    f"> {provenance.splitlines()[-1]}\n\n"
                    f"Proposed recipe update for {issue['url']}.\n\n"
                    "Buildkite and the recipe review supply the validation record before a maintainer merges.\n\n"
                    f"<!-- yggdrasil-factory issue={number} -->\n\n---\n{provenance}"
                )
                self.renew_if_needed()
                if self.gh.branch(self.gh.push, branch) != sha:
                    raise RoleError("Factory branch moved before draft creation")
                pull = self.gh.draft(branch, job["base_branch"], f"Update {job['recipe']} recipe", body)
                matches = [pull]
        self.record_publication(issue, job, sha, matches)

    def record_publication(self, issue, job, head, matches):
        number, pending = issue["number"], job["pending"]
        if matches:
            if (len(matches) != 1 or not self.owns_pull(matches[0], number, job)
                    or matches[0]["head"]["sha"] != head):
                raise RoleError("Draft PR does not match the reserved branch and commit")
            pull = matches[0]
            job.update(pr=pull["number"], pr_url=pull["html_url"])
        job.update(
            phase="review", owned_head=head, first_seen=now(), validation=pending["validation"],
            worker_agent=pending["agent"],
            worker_guidance_base=pending.get("guidance_base"),
        )
        job.setdefault("writer_sessions", []).append(pending["agent"].get("session"))
        del job["pending"]
        if matches and pull.get("merged_at"):
            self.mark_merged(job, pull)
        self.save(f"record published head for issue {number}")

    def owns_pull(self, pull, number, job):
        return (
            (pull["head"].get("repo") or {}).get("full_name") == self.gh.push
            and pull["head"]["ref"] == job["branch"] and pull["base"]["ref"] == job["base_branch"]
            and f"<!-- yggdrasil-factory issue={number} -->" in (pull.get("body") or "")
        )

    def formal_block(self, number):
        rows = self.gh.request(f"repos/{self.gh.target}/pulls/{number}/reviews?per_page=100", pages=True)
        latest = {}
        for page in rows:
            for row in page:
                if row["user"] and row["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                    latest[row["user"]["login"]] = row["state"]
        return "CHANGES_REQUESTED" in latest.values()

    def mark_merged(self, job, pull):
        job.update(
            phase="merged", merged_at=pull["merged_at"], merge_commit=pull["merge_commit_sha"],
            publication={"state": "unverified"},
        )
        if job.get("owned_head"):
            job["merged_head"] = pull["head"]["sha"]
            job["merged_factory_head"] = job["merged_head"] == job["owned_head"]
        job.pop("pending", None)
        job.pop("recommendation", None)

    def poll_pull(self, issue, job, *, publishing=None):
        pull = self.gh.pull(job["pr"])
        if pull["merged"]:
            self.mark_merged(job, pull)
        elif pull["state"] != "open":
            if job["phase"] == "decision":
                return None
            stop(job, "The draft PR closed without a merge")
        elif not self.owns_pull(pull, issue["number"], job):
            if job["phase"] == "decision":
                return None
            stop(job, "The PR no longer has the expected factory head, base and issue marker")
        elif pull["head"]["sha"] not in (job["owned_head"], publishing):
            if job["phase"] == "decision":
                return None
            stop(job, "A maintainer owns the new PR head. Factory recommendations are withdrawn.")
        else:
            return pull
        self.save(f"reconcile PR for issue {issue['number']}")
        return None

    def route_split(self, job, answer, factors):
        if factors & MAINTAINER_ONLY:
            stop(job, "The proposed split involves maintainer-owned work.", "SPLIT")
        elif job.get("split") or job["rounds"] >= MAX_ROUNDS:
            stop(job, "The remaining split needs a maintainer decision.", "SPLIT")
        else:
            job["split"] = {"original_head": answer["head"], "proposal": answer["split_proposal"]}
            job["phase"] = "fix"

    def counted_model(self, status):
        selected = getattr(self.args, "counted_review_model", None)
        level = reviewer_level(selected)
        if (status["author_verified"] and status["attempts_by_model"].get(selected, 0) < status["required_count"]
                and level is not None and level >= status["minimum_level"]
                and selected in self.agent.available_models()):
            return selected
        return None

    def record_merge_candidate(self, job, verdict, review):
        split = job.get("split")
        if split:
            if split["original_head"] == review["head"]:
                stop(job, "The kept scope of the split needs a new head and fresh review.", "SPLIT")
                return
            if not review.get("split_evidence"):
                stop(job, "Fresh review needs evidence for the kept scope and split invariant.", "SPLIT")
                return
            follow_up = split.get("follow_up")
            try:
                linked = follow_up and self.gh.issue(follow_up["number"])["state"] == "open"
            except GitHubError as error:
                if error.status not in {404, 410}:
                    job.update(phase="review", recommendation="SPLIT", reason="Follow-up verification will retry.")
                    raise
                linked = False
            if not linked:
                stop(job, "Link an open Yggdrasil follow-up for the deferred scope.", "SPLIT")
                return
            verdict = "MERGE WITH ISSUES"
        status = review_status(job, review["head"], review["base"])
        job["review_requirements"] = status
        if status["rejected"]:
            stop(job, "A REJECT review blocks this head and base.", "REJECT")
            return
        if not status["satisfied"]:
            if not status["author_verified"]:
                reason = "The factory needs native session IDs for the author history."
            else:
                reason = (f"Counted reviews at level {status['minimum_level']} or higher: "
                          f"{len(status['counted'])}/{status['required_count']}.")
            if self.counted_model(status):
                job.update(phase="review", recommendation=COUNTED_REVIEW, reason=reason)
            else:
                stop(job, reason, COUNTED_REVIEW)
            return
        if status["maintainer_decision"]:
            stop(job, "High-risk work needs a maintainer decision. The counted review is recorded.")
            return
        if status["followups"]:
            verdict = "MERGE WITH ISSUES"
        job.update(phase="ready", recommendation=verdict, reason=review["reason"])

    def assess_pull(self, issue, job, pull):
        head = pull["head"]["sha"]
        current_review = job.get("review", {})
        same = current_review.get("head") == head and current_review.get("base") == pull["base"]["sha"]
        status = review_status(job, head, pull["base"]["sha"])
        withdraw = job["phase"] == "ready" and (not same or not status["satisfied"])
        if withdraw:
            job["phase"] = "review"
            if same:
                job["recommendation"] = COUNTED_REVIEW
            else:
                job.pop("recommendation", None)
        if withdraw or job.get("review_requirements") != status:
            job["review_requirements"] = status
            self.save(f"record review requirements for PR {pull['number']}")
        if job.get("observed_head") != head:
            job.update(first_seen=now(), observed_head=head)
            self.save(f"record observed head for PR {pull['number']}")
        checks = self.gh.checks(head)
        ci = ci_state(checks)
        if self.formal_block(pull["number"]):
            stop(job, "A GitHub changes-requested review needs maintainer attention")
            self.save(f"record blocking GitHub review for PR {pull['number']}")
            return False
        if ci == "waiting":
            cutoff = expires(seconds=-CI_HOURS * 3600)
            if job["first_seen"] < cutoff:
                stop(job, "Current head has no complete Buildkite result after 18 hours")
                self.save(f"record Buildkite timeout for PR {pull['number']}")
            elif job["phase"] == "ready":
                job["phase"] = "review"
                job["recommendation"] = "WAIT FOR CI"
                self.save(f"withdraw recommendation for PR {pull['number']}")
            return False
        counted_model = None
        recheck = job.get("recommendation") in (MERGE_VERDICTS | {"WAIT FOR CI", COUNTED_REVIEW}) or (
            job.get("recommendation") == "SPLIT" and current_review.get("verdict") in MERGE_VERDICTS
        )
        if same and recheck:
            next_step = recommendation(current_review, ci, pull["mergeable"], False)
            if next_step in MERGE_VERDICTS:
                before = job["phase"], job["recommendation"]
                self.record_merge_candidate(job, next_step, current_review)
                if before != (job["phase"], job["recommendation"]):
                    self.save(f"recheck recommendation for PR {pull['number']}")
                if job["phase"] != "review" or job["recommendation"] != COUNTED_REVIEW:
                    return False
                counted_model = self.counted_model(job["review_requirements"])
            if next_step == "WAIT FOR CI":
                if job["phase"] == "ready":
                    job.update(phase="review", recommendation=next_step)
                    self.save(f"withdraw recommendation for PR {pull['number']}")
                return False
            if job["phase"] == "ready":
                job["phase"] = "review"
                job.pop("recommendation", None)
                self.save(f"withdraw recommendation for PR {pull['number']}")
        if counted_model is None and job["rounds"] >= MAX_ROUNDS:
            stop(job, "Review round limit reached")
            self.save(f"record review limit for PR {pull['number']}")
            return False
        data, factors = review_input(self.gh, pull, checks, job["recipe"], issue)
        if data is None or not self.spend(job):
            return False
        data["policy_flags"] = sorted(FLAGS)
        data["operator_note"] = operator_note(job)
        data["issue_body"] = self.gh.issue_body(issue["number"])[:18_000]
        data["split"] = job.get("split")
        purpose = "counted" if counted_model else "findings"
        data["review_purpose"] = purpose
        answer = review(self.agent, counted_model or self.model(job), data)
        latest = self.gh.pull(pull["number"])
        if latest["merged"]:
            self.mark_merged(job, latest)
            self.save(f"observe merge for PR {pull['number']}")
            return True
        if (latest["state"] != "open" or latest["head"]["sha"] != head
                or latest["base"]["sha"] != pull["base"]["sha"]):
            return True
        if not self.owns_pull(latest, issue["number"], job):
            stop(job, "The draft changed its factory association during review.")
            self.save(f"withdraw recommendation for PR {pull['number']}")
            return True
        if not counted_model:
            job["rounds"] += 1
        job.setdefault("review_history", []).append(review_receipt(answer, purpose))
        job["review"] = answer
        factors |= set(job["flags"]) | set(answer["flags"])
        job.update(flags=sorted(factors), risk=risk(job["recipe"], factors))
        job["review_requirements"] = review_status(job, head, latest["base"]["sha"])
        actual_ci = ci_state(self.gh.checks(head))
        formal_block = self.formal_block(pull["number"])
        next_step = recommendation(answer, actual_ci, latest["mergeable"], formal_block)
        if next_step not in MERGE_VERDICTS:
            job.update(recommendation=next_step, reason=answer["reason"])
        if formal_block:
            stop(job, "A GitHub changes-requested review needs maintainer attention")
        elif next_step in {"UPSTREAM", "REJECT"}:
            stop(job, answer["reason"], next_step)
        elif next_step == "SPLIT":
            self.route_split(job, answer, factors)
        elif factors & MAINTAINER_ONLY:
            stop(job, "Review found a maintainer-owned risk")
        elif next_step == "ESCALATE":
            if counted_model:
                stop(job, f"Counted review requests additional maintainer input. {answer['reason']}")
            else:
                self.escalation(job, answer["reason"])
        elif next_step == "DECISION":
            stop(job, answer["reason"])
        elif next_step == "CHANGES":
            if answer["verdict"] != "CHANGES":
                stop(job, "CI or mergeability blocks the recommendation")
            elif answer.get("needs_verification"):
                stop(job, answer["reason"], "NEEDS VERIFICATION")
            else:
                job["phase"] = "fix"
                if job["rounds"] >= 2:
                    self.escalation(job, answer["reason"])
        elif next_step == "WAIT FOR CI":
            job["phase"] = "review"
        elif next_step in MERGE_VERDICTS:
            self.record_merge_candidate(job, next_step, answer)
        else:
            raise ValueError(f"Unknown review recommendation: {next_step}")
        self.save(f"record review of PR {pull['number']}")
        return True

    def tick(self):
        if not self.claim():
            print("A scheduler lease is active")
            return
        try:
            if not self.data["labels_ready"]:
                self.renew_if_needed()
                self.gh.ensure_labels()
                self.data["labels_ready"] = True
                self.save("initialize issue labels")
            issues = self.gh.issues()
            outstanding = self.reconcile_labels(issues)
            if not self.data["bootstrapped"]:
                print(f"Backfill in progress. {outstanding} issues needed labels at the start of this tick.")
            candidates = []
            for issue in issues:
                key = str(issue["number"])
                job = self.data["jobs"].get(key)
                if ACTIVE in label_names(issue) and active_issue(
                    issue, self.data["cutoff"], job, backfill=not self.data["bootstrapped"]
                ):
                    if job is None:
                        job = self.data["jobs"][key] = new_job()
                    candidates.append((issue, job))
            for issue, job in sorted(candidates, key=lambda pair: pair[1].get("touched", "")):
                if self.advance(issue, job):
                    break
        finally:
            self.release()

    def advance(self, issue, job):
        phase = job["phase"]
        try:
            # Recover publication before inspecting the PR's previous head.
            pull = self.poll_pull(issue, job) if job.get("pr") and phase != "publish" else None
            if job.get("pr") and phase != "publish" and pull is None:
                return False
            if phase == "decision" or (phase in {"triage", "work", "fix"} and not self.has_budget()):
                return False
            job["touched"] = now()
            if phase == "triage":
                self.triage(issue, job)
            elif phase in {"work", "fix"}:
                self.work(issue, job, pull)
            elif phase == "publish":
                self.publish(issue, job)
            elif phase in {"review", "ready"}:
                return self.assess_pull(issue, job, pull)
            else:
                raise ValueError(f"Unknown task phase {phase}")
        except (RoleError, ValueError) as error:
            stop(job, str(error))
            self.save(f"record decision for issue {issue['number']}")
        except GitHubError as error:
            job["touched"] = now()
            if error.status in {401, 403, 404, 422}:
                stop(job, str(error))
                self.save(f"record GitHub decision for issue {issue['number']}")
            else:
                self.save(f"defer GitHub retry for issue {issue['number']}")
                print(error, flush=True)
                return False
        return True

    def operator(self, args, *, request_id=None):
        if not self.claim():
            raise LeaseBusy("Wait for the scheduler lease to clear")
        try:
            job = self.data["jobs"].get(str(args.issue))
            if request_id and job and request_id in job.get("operator_requests", []):
                return
            issue = next((item for item in self.gh.issues() if item["number"] == args.issue), None)
            if issue is None:
                raise OperatorRequestError("Yggdrasil issue does not exist")
            job = self.data["jobs"].setdefault(str(args.issue), new_job())
            if args.command == "published":
                if job["phase"] != "merged":
                    raise OperatorRequestError("Record publication only after a merged PR is observed")
                job["publication"] = {"state": "confirmed by operator", "evidence": args.reason, "at": now()}
            elif args.command == "link-follow-up":
                split = job.get("split")
                if not split or args.follow_up < 1 or args.issue == args.follow_up:
                    raise OperatorRequestError("A split needs a separate Yggdrasil follow-up issue")
                try:
                    follow_up = self.gh.issue(args.follow_up)
                except GitHubError as error:
                    if error.status not in {404, 410}:
                        raise
                    raise OperatorRequestError("Expected an open Yggdrasil follow-up issue") from error
                if follow_up["state"] != "open":
                    raise OperatorRequestError("The split follow-up must be open")
                split["follow_up"] = {
                    "number": args.follow_up, "url": follow_up["html_url"],
                    "reason": args.reason, "at": now(),
                }
                review = job.get("review", {})
                if (job["phase"] == "decision" and job.get("recommendation") == "SPLIT"
                        and review.get("verdict") in MERGE_VERDICTS
                        and review.get("head") != split["original_head"]
                        and review.get("split_evidence")):
                    job["phase"] = "review"
            else:
                if issue["state"] != "OPEN":
                    raise OperatorRequestError("Only open issues can be enrolled or paused")
                if job["phase"] == "merged":
                    raise OperatorRequestError("Start a separate issue for follow-up to a merged factory PR")
                if args.command == "activate":
                    if job["phase"] in {"inactive", "closed", "decision"} or job.get("enroll") is False:
                        review_pending = (
                            job.get("recommendation") == COUNTED_REVIEW
                            and job.get("review", {}).get("verdict") in MERGE_VERDICTS
                        )
                        if job.get("pending"):
                            job["phase"] = "publish"
                        elif review_pending:
                            job["phase"] = "review"
                        elif job.get("pr"):
                            job.update(phase="review", rounds=0, review={})
                        else:
                            job.update(phase="triage", rounds=0, strong_used=False)
                            job.pop("strong_model", None)
                        if not review_pending:
                            job.pop("recommendation", None)
                    job.pop("pr_unavailable", None)
                    job["enroll"] = True
                elif args.command == "pause":
                    job["enroll"] = False
                    job.pop("recommendation", None)
                job.setdefault("operator_notes", []).append(
                    {"action": args.command, "reason": args.reason, "at": now()}
                )
            if request_id:
                receipt = {"action": args.command, "issue": args.issue, "reason": args.reason, "at": now()}
                if args.command == "link-follow-up":
                    receipt["follow_up"] = args.follow_up
                job.setdefault("operator_requests", {})[request_id] = receipt
            self.save(f"operator {args.command} issue {args.issue}")
        finally:
            self.release()


def check_access(gh, *, apply):
    target, factory, push = (gh.repo(repo) for repo in (gh.target, gh.factory, gh.push))
    state_private = factory.get("visibility") == "private"
    if apply and not state_private:
        raise ValueError("Apply mode requires YF_FACTORY_REPO to identify a private state repository")
    if not target["has_issues"]:
        raise ValueError("The target must have issues enabled")
    if gh.push != gh.target and (push.get("parent") or {}).get("full_name") != gh.target:
        raise ValueError("The push repository must be Yggdrasil or a direct fork")
    if apply and (
        not target["permissions"].get("push")
        or not factory["permissions"].get("push")
        or not push["permissions"].get("push")
    ):
        raise ValueError("Apply mode requires target, factory and push-repo write access")
    return {
        "target": target["permissions"], "factory": factory["permissions"], "push": push["permissions"],
        "state_private": state_private,
    }


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", default=TARGET, help=argparse.SUPPRESS)
    parser.add_argument("--factory", default=os.environ.get("YF_FACTORY_REPO", FACTORY))
    parser.add_argument("--push", default=os.environ.get("YF_PUSH_REPO"))
    parser.add_argument("--strong-model", default=os.environ.get("YF_STRONG_MODEL"))
    parser.add_argument("--counted-review-model", default=os.environ.get("YF_COUNTED_REVIEW_MODEL"))
    parser.add_argument("--daily-calls", type=int, default=10)
    parser.add_argument("--label-batch", type=int, default=12)
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--role-timeout", type=int, default=1200)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan_view = plan.add_mutually_exclusive_group()
    plan_view.add_argument("--summary", action="store_true")
    plan_view.add_argument("--issue", type=int)
    commands.add_parser("review-policy")
    commands.add_parser("doctor")
    run = commands.add_parser("run")
    run.add_argument("--once", action="store_true")
    for action in ("activate", "pause", "published"):
        command = commands.add_parser(action)
        command.add_argument("issue", type=int)
        command.add_argument("--reason", type=lambda value: short(value, 800), required=True)
    follow_up = commands.add_parser("link-follow-up")
    follow_up.add_argument("issue", type=int)
    follow_up.add_argument("--follow-up", type=int, required=True)
    follow_up.add_argument("--reason", type=lambda value: short(value, 800), required=True)
    args = parser.parse_args(argv)
    if not (1 <= args.daily_calls <= 100 and 1 <= args.label_batch <= 30
            and 60 <= args.interval <= 86400 and 60 <= args.role_timeout <= 1800):
        parser.error("Call, batch, interval or timeout limit is out of bounds")
    if args.target != TARGET:
        parser.error("This release targets JuliaPackaging/Yggdrasil")
    if args.strong_model and (not re.fullmatch(r"[a-zA-Z0-9_.-]+", args.strong_model)
                              or args.strong_model == MODEL):
        parser.error("Choose a distinct model UID from Devin CLI")
    if args.counted_review_model and (reviewer_level(args.counted_review_model) or 0) < 3:
        parser.error("Choose a registered level 3 or higher UID from review-policy")
    return args


def configured_master(args):
    gh = GitHub(args.target, args.factory, args.push or args.target)
    return Master(gh, State(gh), Devin(args.role_timeout), args)


def main():
    args = arguments()
    if args.command == "review-policy":
        print(json.dumps(REGISTRY, indent=2))
        return
    master = configured_master(args)
    gh, agent = master.gh, master.agent
    if args.command == "plan":
        master.snapshot(summary=args.summary, number=args.issue)
    elif args.command == "doctor":
        print(json.dumps(check_access(gh, apply=False), indent=2), flush=True)
        print(agent.identity(MODEL, Path.cwd())["harness"], flush=True)
        available = agent.available_models()
        for model in dict.fromkeys(filter(None, (MODEL, args.strong_model, args.counted_review_model))):
            if model not in available:
                raise ValueError(f"Model unavailable to the logged-in Devin account: {model}")
            level = reviewer_level(model)
            level_display = f"reviewer level {level}" if level else "unrated reviewer"
            print(f"Available model {model}, {level_display}", flush=True)
    else:
        check_access(gh, apply=True)
        if args.command != "run":
            master.operator(args)
            return
        while True:
            try:
                master.tick()
            except (GitHubError, subprocess.TimeoutExpired) as error:
                if args.once:
                    raise
                print(error, flush=True)
            if args.once:
                return
            time.sleep(args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
