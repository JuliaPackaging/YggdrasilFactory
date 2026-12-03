from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import test_master as fixtures
from master import COUNTED_REVIEW, FACTORY, TARGET, Master, new_job
from review_levels import DEFAULT_MODEL, REGISTRY, load_registry, review_receipt, review_status

LOW = "fixture-reviewer-three"
MEDIUM = "fixture-reviewer-four"
HIGH = "fixture-reviewer-five"
FIXTURE_MODELS = {uid: {"reviewer_level": level} for uid, level in ((LOW, 3), (MEDIUM, 4), (HIGH, 5))}
HEAD, BASE, NEW = fixtures.HEAD, fixtures.BASE, fixtures.NEW
EVIDENCE = dict.fromkeys(("provenance", "matrix", "abi_products", "jll_smoke", "audit_license"), "checked")


def answer(model, session, verdict="MERGE", *, followups=(), head=HEAD, base=BASE):
    return {
        "verdict": verdict, "flags": [], "reason": "Verified source and builds", "evidence": EVIDENCE,
        "head": head, "base": base, "agent": {"model": model, "session": session},
        "followups": list(followups),
    }


class ReviewLevelTests(TestCase):
    def setUp(self):
        patcher = patch.dict(REGISTRY["models"], FIXTURE_MODELS)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        self.store = Mock()
        self.agent = Mock()
        self.agent.available_models.return_value = {LOW, MEDIUM, HIGH}
        self.args = Namespace(daily_calls=10, strong_model=None, counted_review_model=None, merge_mode="manual")
        self.master = Master(self.github, self.store, self.agent, self.args)
        self.master.data = {"jobs": {}, "day": "", "calls": 0}
        self.job = {
            **new_job(), "phase": "review", "pr": 170, "recipe": "L/lwbgt",
            "risk": "low", "flags": [], "owned_head": HEAD,
            "branch": fixtures.BRANCH, "base_branch": "master", "writer_sessions": ["writer-session"],
        }
        self.github.request.return_value = [[]]
        self.github.checks.return_value = {
            "buildkite/yggdrasil": ("success", ""),
            "buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu": ("success", ""),
        }
        self.github.issue_body.return_value = "Routine release"
        self.github.pull.return_value = fixtures.pull()

    def assess(self, reply, expected_model):
        payload = {"head": HEAD, "base": BASE}
        with patch("master.review_input", return_value=(payload, set())), \
                patch("master.review", return_value=reply) as reviewer:
            self.master.assess_pull(fixtures.issue(), self.job, self.github.pull.return_value)
        self.assertEqual(reviewer.call_args.args[1], expected_model)
        return reviewer.call_args.args[2]["review_purpose"]

    def test_public_registry_defaults_to_an_unscored_advisory_model(self):
        models = load_registry()["models"]
        self.assertEqual(DEFAULT_MODEL, "swe-2-1-high")
        self.assertEqual(set(models), {DEFAULT_MODEL, "swe-2-1-xhigh"})
        self.assertEqual(models[DEFAULT_MODEL]["reviewer_level"], 2)
        self.assertIsNone(models[DEFAULT_MODEL]["evaluation"])

    def test_local_registry_adds_qualifying_models_with_separate_provenance(self):
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / "models.json"
            models = {MEDIUM: {"reviewer_level": 4, "evaluation": {"row": "synthetic example"}}}
            path.write_text(json.dumps({"models": models}))
            local = load_registry(path)
            self.assertEqual(local["models"][MEDIUM], models[MEDIUM])
            self.assertNotEqual(local["source_revision"], load_registry()["source_revision"])
            path.write_text(json.dumps({"models": {DEFAULT_MODEL: {"reviewer_level": 5}}}))
            with self.assertRaisesRegex(ValueError, "distinct model UID"):
                load_registry(path)

    def test_default_advisory_pass_does_not_count_or_schedule_paid_review(self):
        self.assertEqual(self.assess(answer(DEFAULT_MODEL, "finding-session"), DEFAULT_MODEL), "findings")
        self.assertEqual(self.job["phase"], "ready")
        self.assertEqual(self.job["review_tier"], "advisory")
        self.assertFalse(self.job["automerge_eligible"])
        self.assertEqual(self.job["recommendation"], "MERGE")
        self.assertEqual(self.job["review_history"][0]["reviewer_level"], 2)
        self.assertFalse(self.job["review_requirements"]["satisfied"])
        self.assertEqual(self.job["review_requirements"]["counted"], [])
        self.agent.available_models.assert_not_called()

        self.args.merge_mode = "low-risk"
        self.job.update(phase="review", review={}, review_history=[], rounds=0)
        self.assess(answer(DEFAULT_MODEL, "finding-session-2"), DEFAULT_MODEL)
        self.assertEqual(self.job["phase"], "decision")
        self.assertEqual(self.job["recommendation"], COUNTED_REVIEW)

    def test_low_risk_queues_one_opted_in_counted_review(self):
        self.args.counted_review_model = LOW
        self.assess(answer(DEFAULT_MODEL, "finding-session"), DEFAULT_MODEL)
        self.assertEqual(self.job["phase"], "review")
        self.assertEqual(self.job["recommendation"], COUNTED_REVIEW)
        self.assertEqual(self.assess(answer(LOW, "reviewer-session"), LOW), "counted")
        self.assertEqual(self.job["phase"], "ready")
        self.assertEqual(self.job["recommendation"], "MERGE")
        self.assertTrue(self.job["review_requirements"]["satisfied"])
        self.assertEqual(self.job["rounds"], 1)

    def test_medium_needs_two_level_four_reviews_and_retains_followups(self):
        self.args.counted_review_model = MEDIUM
        self.job.update(risk="medium", flags=["patch"])
        self.assess(answer(DEFAULT_MODEL, "finding-session", "MERGE WITH ISSUES",
                           followups=["Test a downstream consumer"]), DEFAULT_MODEL)
        self.assess(answer(MEDIUM, "reviewer-first"), MEDIUM)
        self.assertEqual(self.job["recommendation"], COUNTED_REVIEW)
        self.assertEqual(len(self.job["review_requirements"]["counted"]), 1)
        self.assess(answer(MEDIUM, "reviewer-second"), MEDIUM)
        self.assertEqual(self.job["recommendation"], "MERGE WITH ISSUES")
        self.assertEqual(self.job["review_requirements"]["followups"], ["Test a downstream consumer"])
        self.assertEqual(len(self.job["review_requirements"]["counted"]), 2)

    def test_high_risk_level_five_supports_maintainer_decision(self):
        self.args.counted_review_model = HIGH
        self.job.update(risk="high", flags=["abi"])
        self.assess(answer(DEFAULT_MODEL, "finding-session"), DEFAULT_MODEL)
        self.assess(answer(HIGH, "reviewer-session"), HIGH)
        self.assertTrue(self.job["review_requirements"]["satisfied"])
        self.assertEqual(self.job["phase"], "decision")
        self.assertEqual(self.job["recommendation"], "DECISION")

    def test_existing_technical_escalation_does_not_opt_in_to_counted_review(self):
        self.args.strong_model = LOW
        self.assess(answer(DEFAULT_MODEL, "finding-session"), DEFAULT_MODEL)
        self.assertEqual(self.job["phase"], "ready")
        self.assertEqual(self.job["review_tier"], "advisory")
        self.assertFalse(self.job["automerge_eligible"])
        self.agent.available_models.assert_not_called()

    def test_lower_tier_attempt_does_not_reduce_new_risk_level_budget(self):
        self.args.counted_review_model = LOW
        self.assess(answer(DEFAULT_MODEL, "finding-session"), DEFAULT_MODEL)
        higher_risk = answer(LOW, "reviewer-low")
        higher_risk["flags"] = ["patch"]
        self.assess(higher_risk, LOW)
        self.assertEqual(self.job["risk"], "medium")
        self.assertEqual(self.job["phase"], "decision")

        self.args.counted_review_model = MEDIUM
        self.job["phase"] = "review"
        self.assess(answer(MEDIUM, "reviewer-medium-one"), MEDIUM)
        self.assertEqual(self.job["phase"], "review")
        self.assess(answer(MEDIUM, "reviewer-medium-two"), MEDIUM)
        self.assertEqual(self.job["phase"], "ready")

    def test_counted_review_must_be_fresh_after_the_findings_pass(self):
        self.job["review_history"] = [
            review_receipt(answer(LOW, "same-review-session"), "findings"),
            review_receipt(answer(LOW, "same-review-session"), "counted"),
        ]
        self.assertFalse(review_status(self.job, HEAD, BASE)["satisfied"])

    def test_unavailable_or_insufficient_model_leaves_requirement_held(self):
        for selected, available in ((MEDIUM, set()), (LOW, {LOW})):
            with self.subTest(model=selected):
                self.args.counted_review_model = selected
                self.agent.available_models.return_value = available
                self.job.update(risk="medium", flags=["patch"], phase="review", review_history=[], review={})
                self.job.pop("recommendation", None)
                self.assess(answer(DEFAULT_MODEL, "finding-session"), DEFAULT_MODEL)
                self.assertEqual(self.job["phase"], "decision")
                self.assertEqual(self.job["recommendation"], COUNTED_REVIEW)

    def test_missing_writer_session_blocks_counted_dispatch(self):
        self.args.counted_review_model = LOW
        self.job["writer_sessions"].append(None)
        self.assess(answer(DEFAULT_MODEL, "finding-session"), DEFAULT_MODEL)
        self.assertFalse(self.job["review_requirements"]["author_verified"])
        self.assertEqual(self.job["phase"], "decision")
        self.agent.available_models.assert_not_called()

    def test_repeated_paid_session_hits_attempt_cap_without_a_second_rating(self):
        self.args.counted_review_model = MEDIUM
        self.job.update(risk="medium", flags=["patch"])
        self.assess(answer(DEFAULT_MODEL, "finding-session"), DEFAULT_MODEL)
        for _ in range(2):
            self.assess(answer(MEDIUM, "reviewer-session"), MEDIUM)
        status = self.job["review_requirements"]
        self.assertEqual(status["attempts"], 2)
        self.assertEqual(len(status["counted"]), 1)
        self.assertEqual(self.job["phase"], "decision")

    def test_recheck_uses_only_exact_head_base_and_independent_native_sessions(self):
        self.job.update(risk="medium", review_history=[
            review_receipt(answer(MEDIUM, "writer-session"), "counted"),
            review_receipt(answer(MEDIUM, None), "counted"),
            review_receipt(answer(MEDIUM, "wrong-head", head=NEW), "counted"),
            review_receipt(answer(MEDIUM, "wrong-base", base=NEW), "counted"),
            review_receipt(answer(MEDIUM, "advisory-session"), "findings"),
            review_receipt(answer(LOW, "level-three"), "counted"),
            review_receipt(answer(MEDIUM, "fresh-one"), "counted"),
            review_receipt(answer(MEDIUM, "fresh-one"), "counted"),
        ])
        self.assertEqual([row["session"] for row in review_status(self.job, HEAD, BASE)["counted"]], ["fresh-one"])
        self.job["review_history"].append(review_receipt(answer(MEDIUM, "fresh-two"), "counted"))
        self.assertTrue(review_status(self.job, HEAD, BASE)["satisfied"])
        self.job["review_history"].append(review_receipt(answer(DEFAULT_MODEL, "reject", "REJECT"), "findings"))
        self.assertFalse(review_status(self.job, HEAD, BASE)["satisfied"])

    def test_activation_preserves_an_exact_head_advisory_review_for_recheck(self):
        self.assess(answer(DEFAULT_MODEL, "finding-session"), DEFAULT_MODEL)
        self.master.data["jobs"]["17"] = self.job
        self.github.issues.return_value = [fixtures.issue()]
        args = Namespace(command="activate", issue=17, reason="Use the configured counted reviewer")
        with patch.object(self.master, "claim", return_value=True), patch.object(self.master, "release"):
            self.master.operator(args)
        self.assertEqual(self.job["phase"], "review")
        self.assertEqual(self.job["review"]["head"], HEAD)
        self.assertEqual(self.job["recommendation"], COUNTED_REVIEW)

    def test_plan_rechecks_legacy_ready_records_before_displaying_them(self):
        self.job.update(phase="ready", recommendation="MERGE", review=answer(DEFAULT_MODEL, "legacy"))
        self.store.load.return_value = {
            "version": 1, "target": TARGET, "push": TARGET, "cutoff": fixtures.CUTOFF,
            "bootstrapped": True, "jobs": {"17": self.job},
        }
        self.github.issues.return_value = [fixtures.issue()]
        with patch("builtins.print") as output:
            self.master.snapshot(summary=True)
        summary = json.loads(output.call_args.args[0])
        self.assertEqual(summary["ready"], [])
        self.assertEqual(summary["review"][0]["recommendation"], COUNTED_REVIEW)
        self.assertEqual(self.job["phase"], "ready")
        self.store.save.assert_not_called()
