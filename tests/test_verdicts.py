from argparse import Namespace
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import test_master as fixtures
from test_review_levels import FIXTURE_MODELS, LOW
from github import GitHubError
from master import FACTORY, TARGET, Master, new_job
from review_levels import REGISTRY, review_receipt
from roles.reviewer import review

GREEN = {
    "buildkite/yggdrasil": ("success", ""),
    "buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu": ("success", ""),
}
EVIDENCE = dict.fromkeys(("provenance", "matrix", "abi_products", "jll_smoke", "audit_license"), "checked")
SPLIT = {
    "keep": "Refresh the upstream version and digest",
    "defer": "Add the new Windows target",
    "invariant": "Preserve every triplet and existing library product",
    "follow_up_title": "Add Windows builds for lwbgt",
    "needs_decision": True,
}
UPSTREAM = {
    "upstream_repo": "https://gitlab.example.com/group/lwbgt",
    "upstream_target": "new",
    "upstream_title": "Fix the configure triplet",
    "root_cause": "Upstream configure selects a tool on the wrong host",
    "isolated_mwe": "Run upstream configure with a cross target",
    "downstream_followup": "Bump the recipe once the fix is released",
}


def response(verdict, **extra):
    return {"verdict": verdict, "flags": [], "reason": "Review result", "evidence": EVIDENCE,
            "findings": ["Review evidence"], **extra}


class VerdictTests(TestCase):
    def setUp(self):
        patcher = patch.dict(REGISTRY["models"], FIXTURE_MODELS)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        self.store = Mock()
        self.agent = Mock()
        args = Namespace(daily_calls=10, strong_model=None)
        self.master = Master(self.github, self.store, self.agent, args)
        self.master.data = {"jobs": {}, "day": "", "calls": 0}
        self.job = {
            **new_job(), "phase": "review", "pr": 170, "recipe": "L/lwbgt",
            "risk": "low", "flags": [], "owned_head": fixtures.HEAD,
            "branch": fixtures.BRANCH, "base_branch": "master",
        }
        self.github.request.return_value = [[]]
        self.github.checks.return_value = GREEN
        self.github.issue_body.return_value = "Routine release"
        self.github.pull.return_value = fixtures.pull()

    def run_review(self, verdict, *, diff_flags=(), **extra):
        pull = self.github.pull.return_value
        data = {"head": pull["head"]["sha"], "base": pull["base"]["sha"]}
        self.agent.run.return_value = response(verdict, **extra), {"model": "swe-2-1-high"}
        with patch("master.review_input", return_value=(data, set(diff_flags))):
            self.master.assess_pull(fixtures.issue(), self.job, pull)

    def seed_counted_review(self, head):
        self.job["writer_sessions"] = ["author-session"]
        row = review_receipt({
            **response("MERGE"), "head": head, "base": fixtures.BASE,
            "agent": {"model": LOW, "session": "reviewer-session"},
            "split_evidence": "Kept recipe passes its invariant",
        }, "counted")
        self.job.setdefault("review_history", []).append(row)

    def test_merge_with_issues_accepts_hyphenated_spelling(self):
        self.agent.run.return_value = response("MERGE-WITH-ISSUES", followups=["Add smoke coverage"]), {}
        parsed = review(self.agent, "swe-2-1-high", {"head": fixtures.HEAD, "base": fixtures.BASE})
        self.assertEqual(parsed["verdict"], "MERGE WITH ISSUES")

    def test_rejected_review_text_names_the_field(self):
        data = {"head": fixtures.HEAD, "base": fixtures.BASE}
        base = response("CHANGES", findings=["Fix the darwin build"])
        cases = {
            "Review reason: ": {"reason": "x" * 501},
            "Review finding 2: ": {"findings": ["Fix the darwin build", "x" * 501]},
            "Review follow-up 1: ": {"followups": [""]},
            "Review evidence.matrix: ": {"evidence": {**base["evidence"], "matrix": "x" * 701}},
        }
        for message, change in cases.items():
            self.agent.run.return_value = {**base, **change}, {}
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                review(self.agent, "swe-2-1-high", data)
        self.agent.run.return_value = {**base, "reason": "x" * 500}, {}
        self.assertEqual(len(review(self.agent, "swe-2-1-high", data)["reason"]), 500)

    def test_role_prompts_state_the_enforced_text_limits(self):
        roles = Path(__file__).resolve().parent.parent / "roles"
        reviewer = (roles / "reviewer.md").read_text()
        for limit in ("at most 500 characters", "at most 700", "at most 8 findings"):
            self.assertIn(limit, reviewer)
        for name in ("worker.md", "triage.md"):
            self.assertIn("at most 500 characters", (roles / name).read_text())

    def test_role_prompts_tell_unpublished_security_issues_from_violations(self):
        roles = Path(__file__).resolve().parent.parent / "roles"
        for name in ("triage.md", "reviewer.md"):
            text = (roles / name).read_text()
            for phrase in ("`reviewing-prs` skill", "addressed to AI agents", "reaches beyond the build",
                           "obfuscated", "agent, editor or CI configuration", "`security-violation`", "`YH9`",
                           "`YH8`", "formally published", "published advisories"):
                self.assertIn(phrase, text)

    def test_split_requires_full_proposal(self):
        for proposal in (None, {**SPLIT, "needs_decision": "yes"}, {**SPLIT, "invariant": ""}):
            self.agent.run.return_value = response("SPLIT", split_proposal=proposal), {}
            with self.subTest(proposal=proposal), self.assertRaisesRegex(ValueError, "split"):
                review(self.agent, "swe-2-1-high", {"head": fixtures.HEAD, "base": fixtures.BASE})

    def test_split_is_recipe_scoped_and_limited_to_one_attempt(self):
        self.run_review("SPLIT", split_proposal=SPLIT)
        self.assertEqual(self.job["phase"], "fix")
        self.assertEqual(self.job["split"]["proposal"], SPLIT)
        self.github.pull.return_value = fixtures.pull(fixtures.NEW)
        self.run_review("SPLIT", split_proposal=SPLIT)
        self.assertEqual(self.job["phase"], "decision")
        self.assertEqual(self.job["recommendation"], "SPLIT")
        self.assertEqual(self.job["split"]["original_head"], fixtures.HEAD)

    def test_split_crossing_recipe_boundary_goes_to_maintainer(self):
        self.run_review("SPLIT", split_proposal=SPLIT, diff_flags={"shared"})
        self.assertEqual(self.job["phase"], "decision")
        self.assertEqual(self.job["recommendation"], "SPLIT")
        self.assertNotIn("split", self.job)

    def test_split_requires_a_new_head_and_linked_follow_up(self):
        self.job["split"] = {"original_head": fixtures.HEAD, "proposal": SPLIT}
        self.run_review("MERGE")
        self.assertEqual(self.job["recommendation"], "SPLIT")
        self.assertEqual(self.job["phase"], "decision")
        self.assertIn("new head", self.job["reason"])

        self.job["phase"] = "review"
        self.github.pull.return_value = fixtures.pull(fixtures.NEW)
        self.run_review("MERGE", split_evidence="The diff only refreshes the source and the expected triplets pass")
        self.assertEqual(self.job["phase"], "decision")
        self.assertIn("follow-up", self.job["reason"])

        self.master.data["jobs"]["17"] = self.job
        self.github.issues.return_value = [fixtures.issue()]
        self.github.issue.return_value = {"state": "open", "html_url": f"https://github.com/{TARGET}/issues/18"}
        args = Namespace(command="link-follow-up", issue=17, follow_up=18, reason="Tracks the new Windows target")
        with patch.object(self.master, "claim", return_value=True), patch.object(self.master, "release"):
            self.master.operator(args)
        self.assertEqual(self.job["phase"], "review")
        self.assertEqual(self.job["recommendation"], "SPLIT")
        self.seed_counted_review(fixtures.NEW)
        self.master.assess_pull(fixtures.issue(), self.job, self.github.pull.return_value)
        self.assertEqual(self.job["recommendation"], "MERGE WITH ISSUES")
        self.assertEqual(self.agent.run.call_count, 2)

        self.github.issue.return_value["state"] = "closed"
        self.master.assess_pull(fixtures.issue(), self.job, self.github.pull.return_value)
        self.assertEqual(self.job["phase"], "decision")
        self.assertEqual(self.job["recommendation"], "SPLIT")

    def test_split_requires_specific_evidence_even_with_an_open_follow_up(self):
        self.github.pull.return_value = fixtures.pull(fixtures.NEW)
        self.job["split"] = {
            "original_head": fixtures.HEAD, "proposal": SPLIT, "follow_up": {"number": 18},
        }
        self.github.issue.return_value = {"state": "open"}
        self.run_review("MERGE")
        self.assertEqual(self.job["phase"], "decision")
        self.assertIn("split invariant", self.job["reason"])

    def test_follow_up_read_failure_cannot_leave_a_merge_recommendation(self):
        data = {"head": fixtures.HEAD, "base": fixtures.BASE}
        self.job["split"] = {
            "original_head": fixtures.NEW, "proposal": SPLIT, "follow_up": {"number": 18},
        }
        self.agent.run.return_value = response("MERGE", split_evidence="The deferred patch is absent"), {}
        self.github.issue.side_effect = GitHubError("Temporary follow-up read failure", 503)
        with patch("master.review_input", return_value=(data, set())), patch("builtins.print"):
            self.master.advance(fixtures.issue(), self.job)
        self.assertEqual(self.job["recommendation"], "SPLIT")
        self.assertEqual(self.job["phase"], "review")

        self.github.issue.side_effect = None
        self.github.issue.return_value = {"state": "open"}
        self.seed_counted_review(fixtures.HEAD)
        self.master.advance(fixtures.issue(), self.job)
        self.assertEqual(self.job["recommendation"], "MERGE WITH ISSUES")
        self.agent.run.assert_called_once()

    def test_retarget_during_review_cannot_produce_a_merge_recommendation(self):
        pull = fixtures.pull()
        retargeted = fixtures.pull()
        retargeted["base"]["ref"] = "different-base"
        data = {"head": fixtures.HEAD, "base": fixtures.BASE}
        self.github.pull.return_value = retargeted
        self.agent.run.return_value = response("MERGE"), {}
        with patch("master.review_input", return_value=(data, set())):
            self.master.assess_pull(fixtures.issue(), self.job, pull)
        self.assertEqual(self.job["phase"], "decision")
        self.assertNotIn("MERGE", self.job["recommendation"])

    def test_subsequent_fixer_still_receives_split_scope(self):
        split = {"original_head": fixtures.NEW, "proposal": SPLIT}
        self.job.update(phase="fix", branch_base=fixtures.BASE, split=split,
                        review={"verdict": "CHANGES"}, reason="Correct the version")
        with patch("master.implement", return_value=(
            {"status": "DECISION", "reason": "Needs a release decision"}, {}, {}, [],
        )) as worker:
            self.master.work(fixtures.issue(), self.job, fixtures.pull())
        self.assertEqual(worker.call_args.kwargs["data"].get("split"), split)

    def test_fixer_reads_guidance_from_current_target_base(self):
        candidate = fixtures.pull()
        candidate["base"]["sha"] = fixtures.NEW
        self.job.update(phase="fix", branch_base=fixtures.BASE, reason="Refresh the source pin")
        with patch("master.implement", return_value=(
            {"status": "DECISION", "reason": "Needs a release decision"}, {}, {}, [],
        )) as worker:
            self.master.work(fixtures.issue(), self.job, candidate)
        self.assertEqual(worker.call_args.kwargs["base"], fixtures.NEW)
        self.assertEqual(worker.call_args.kwargs["parent"], fixtures.HEAD)

    def test_redirect_holds_pr_with_upstream_evidence(self):
        self.run_review("UPSTREAM", upstream_redirect=UPSTREAM)
        self.assertEqual(self.job["phase"], "decision")
        self.assertEqual(self.job["recommendation"], "UPSTREAM")
        self.assertEqual(self.job["review"]["upstream_redirect"], UPSTREAM)
        self.github.draft.assert_not_called()

    def test_reject_is_a_maintainer_handoff(self):
        self.run_review("REJECT")
        self.assertEqual(self.job["phase"], "decision")
        self.assertEqual(self.job["recommendation"], "REJECT")

    def test_changes_waiting_on_verification_holds_worker(self):
        self.run_review("CHANGES", needs_verification=True)
        self.assertEqual(self.job["phase"], "decision")
        self.assertEqual(self.job["recommendation"], "NEEDS VERIFICATION")
