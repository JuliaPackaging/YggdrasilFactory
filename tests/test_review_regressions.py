from argparse import Namespace
from base64 import b64encode
from unittest import TestCase
from unittest.mock import Mock, patch

import test_master as fixtures
from github import ACTIVE, GitHubError
from master import FACTORY, TARGET, Master, marker, new_job
from roles.runner import RoleError
from roles.reviewer import review
from roles.worker import implement, publication_factors

BASE, HEAD, NEW = fixtures.BASE, fixtures.HEAD, fixtures.NEW
RECIPE = "L/lwbgt"
BUILD = f"{RECIPE}/build_tarballs.jl"


class ReviewRegressionTests(TestCase):
    def setUp(self):
        self.github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        self.store = Mock()
        self.agent = Mock()
        self.args = Namespace(label_batch=12, daily_calls=10, strong_model=None)
        self.master = Master(self.github, self.store, self.agent, self.args)
        self.master.data = {"jobs": {}, "day": "", "calls": 0}
        self.job = {
            **new_job(), "phase": "publish", "recipe": RECIPE, "base_branch": "master",
            "branch_base": BASE, "branch": fixtures.BRANCH, "pending": {
                "id": "reserved", "parent": BASE, "validation": "Checked source release",
                "agent": {"harness": "devin fixture", "model": "swe-2-1-high", "session": "local123"},
                "additions": {BUILD: b64encode(b'version = v"1.2.0"\n').decode()},
                "deletions": [],
            },
        }
        self.github.commit_info.return_value = {
            "parents": [{"sha": BASE}], "message": marker(17, "reserved"),
        }

    def test_recovery_rejects_a_pull_at_a_different_head(self):
        self.github.branch.return_value = HEAD
        self.github.owned_pulls.return_value = [fixtures.pull(NEW)]
        with self.assertRaises(RoleError):
            self.master.publish(fixtures.issue(), self.job)
        self.assertIn("pending", self.job)
        self.github.draft.assert_not_called()

    def test_first_draft_is_blocked_if_branch_moves(self):
        self.github.branch.side_effect = [HEAD, NEW]
        self.github.owned_pulls.return_value = []
        self.github.login.return_value = "factory-operator"
        self.github.draft.return_value = fixtures.pull(NEW)
        with self.assertRaises(RoleError):
            self.master.publish(fixtures.issue(), self.job)
        self.github.draft.assert_not_called()

    def test_review_rejects_wrong_verdict_type(self):
        self.agent.run.return_value = {"verdict": ["MERGE"]}, {}
        with self.assertRaises(ValueError):
            review(self.agent, "swe-2-1-high", {"head": HEAD})

    def test_triage_rejects_wrong_route_type(self):
        self.github.issue_body.return_value = "Routine release"
        self.agent.run.return_value = {
            "route": ["WORK"], "difficulty": "easy", "recipe": RECIPE, "flags": [], "reason": "Bump",
        }, {}
        with self.assertRaises(ValueError):
            self.master.triage(fixtures.issue(), new_job())

    def test_activation_reason_reaches_triage(self):
        self.github.issue_body.return_value = "Please bump"
        self.agent.run.return_value = {
            "route": "DECISION", "difficulty": "easy", "recipe": "", "flags": [], "reason": "Needs scope",
        }, {}
        job = new_job()
        reason = "The recipe is L/lwbgt and the requested release is 1.2.0"
        job["operator_notes"] = [{"action": "activate", "reason": reason}]
        self.master.triage(fixtures.issue(), job)
        self.assertEqual(self.agent.run.call_args.args[2].get("operator_note"), reason)

    def triage_upstream(self, job, upstream, note="Confirmed: package https://github.com/boa-dev/temporal.git, tag v1."):
        if note:
            job["operator_notes"] = [{"action": "activate", "reason": note}]
        self.github.issue_body.return_value = "Please package this library"
        self.master.data["calls"] = 0
        result = {
            "route": "WORK", "difficulty": "medium", "recipe": "T/temporal_rs",
            "flags": ["new-recipe"], "reason": "New recipe",
        }
        if upstream is not None:
            result["upstream"] = upstream
        self.agent.run.return_value = result, {}
        self.master.triage(fixtures.issue(), job)
        return job

    def test_triage_records_a_new_recipe_upstream(self):
        job = self.triage_upstream(new_job(), "https://github.com/boa-dev/temporal")
        self.assertEqual(job["phase"], "work")
        self.assertEqual(job["upstream"], "https://github.com/boa-dev/temporal")

    def test_triage_keeps_only_an_upstream_the_operator_named(self):
        for note in (None, "Go ahead", "Use https://github.com/boa-dev/temporal-fork",
                     "Use https://github.com/other/temporal", "Use github.com/boa-dev/temporal",
                     "Use https://github.com/boa-dev/temporal/releases/tag/v0.2.6"):
            with self.subTest(note=note):
                job = self.triage_upstream(new_job(), "https://github.com/boa-dev/temporal", note)
                self.assertNotIn("upstream", job)
                self.assertEqual(job["phase"], "decision")
                self.assertEqual(job["flags"], ["new-recipe", "provenance"])
                self.assertIn("contains the https:// URL", job["reason"])
        for note in ("Maintainer decision: use (https://github.com/boa-dev/temporal).",
                     "Use `https://github.com/boa-dev/temporal`", "**https://github.com/boa-dev/temporal**",
                     "See https://github.com/boa-dev/temporal#readme!"):
            with self.subTest(note=note):
                job = self.triage_upstream(new_job(), "https://github.com/Boa-Dev/temporal/", note)
                self.assertEqual(job["upstream"], "https://github.com/Boa-Dev/temporal/")
                self.assertEqual(job["phase"], "work")

    def test_a_later_note_without_a_url_keeps_the_confirmed_upstream(self):
        upstream = "https://github.com/boa-dev/temporal"
        job = self.triage_upstream(new_job(), upstream)
        job["operator_notes"].append({"action": "activate", "reason": "Pin v0.2.6"})
        for reported in ("", "https://github.com/issue/named"):
            with self.subTest(reported=reported):
                self.triage_upstream(job, reported, note=None)
                self.assertEqual(self.agent.run.call_args.args[2]["confirmed_upstream"], upstream)
                self.assertEqual((job["upstream"], job["phase"], job["flags"]), (upstream, "work", ["new-recipe"]))
        job["operator_notes"].append({"action": "activate", "reason": "Use https://github.com/other/repo instead"})
        self.triage_upstream(job, upstream, note=None)
        self.assertNotIn("confirmed_upstream", self.agent.run.call_args.args[2])
        self.assertNotIn("upstream", job)
        self.assertEqual(job["phase"], "decision")

    def test_an_inactive_new_recipe_request_stays_inactive(self):
        self.github.issue_body.return_value = "Please package this library"
        self.agent.run.return_value = {
            "route": "INACTIVE", "difficulty": "easy", "recipe": "", "flags": ["new-recipe"], "reason": "Duplicate",
        }, {}
        job = new_job()
        self.master.triage(fixtures.issue(), job)
        self.assertEqual((job["phase"], job["flags"]), ("inactive", ["new-recipe"]))

    def test_triage_drops_unsafe_or_stale_upstreams(self):
        for upstream in (
            None, "", ["https://github.com/org/repo"], "http://github.com/org/repo",
            "https://user:secret@github.com/org/repo", "https://github.com/org/repo?ref=x",
            "https://github.com", "--upload-pack=touch /tmp/x", "https://github.com/" + "a" * 200,
            "https://github.com/org/repo/../../evil/repo", "https://github.com/org/./repo",
        ):
            with self.subTest(upstream=upstream):
                job = {**new_job(), "upstream": "https://github.com/old/repo"}
                note = f"Use {upstream}" if isinstance(upstream, str) else "Use it"
                self.assertNotIn("upstream", self.triage_upstream(job, upstream, note))

    def test_work_passes_the_upstream_to_the_worker(self):
        self.github.repo.return_value = {"default_branch": "master"}
        self.github.branch.return_value = BASE
        self.github.issue_body.return_value = "Please package this library"
        job = {
            **new_job(), "phase": "work", "recipe": "T/temporal_rs", "flags": ["new-recipe"],
            "reason": "New recipe", "upstream": "https://github.com/boa-dev/temporal",
        }
        decision = ({"status": "DECISION", "reason": "Needs a maintainer"}, {}, {}, [])
        with patch("master.implement", return_value=decision) as implement_role:
            self.master.work(fixtures.issue(), job)
        self.assertEqual(implement_role.call_args.kwargs["upstream"], "https://github.com/boa-dev/temporal")
        self.assertEqual(job["phase"], "decision")

    def test_pause_withdraws_recommendation_and_activation_reopens_review(self):
        self.github.issues.return_value = [fixtures.issue()]
        job = {
            **new_job(), "pr": 170, "phase": "ready", "rounds": 2, "recommendation": "MERGE",
            "review": {"head": HEAD, "base": BASE},
        }
        self.master.data["jobs"]["17"] = job
        with patch.object(self.master, "claim", return_value=True), patch.object(self.master, "release"):
            self.master.operator(Namespace(command="pause", issue=17, reason="Hold pending validation"))
            self.assertNotIn("recommendation", job)
            self.master.operator(Namespace(command="activate", issue=17, reason="Validation available"))
        self.assertEqual(job["phase"], "review")
        self.assertEqual(job["review"], {})

    def test_retriage_keeps_call_count_and_clears_previous_escalation(self):
        self.github.issues.return_value = [fixtures.issue()]
        job = {
            **new_job(), "phase": "decision", "calls": 5, "strong_used": True,
            "strong_model": "stronger-fixture",
        }
        self.master.data["jobs"]["17"] = job
        with patch.object(self.master, "claim", return_value=True), patch.object(self.master, "release"):
            self.master.operator(Namespace(command="activate", issue=17, reason="Narrowed the issue"))
        self.assertEqual(job["calls"], 5)
        self.assertIsNone(job.get("strong_model"))
        self.assertEqual(job["phase"], "triage")

    def test_missing_paused_pr_does_not_block_other_issue_labels(self):
        self.master.data.update(cutoff=fixtures.CUTOFF, bootstrapped=True)
        self.master.data["jobs"]["17"] = {**new_job(), "pr": 170, "phase": "review", "enroll": False}
        self.github.pull.side_effect = GitHubError("PR missing", 404)
        self.master.reconcile_labels([fixtures.issue(), fixtures.issue(18)])
        self.github.set_label.assert_any_call(18, True, set())
        self.assertTrue(self.master.data["jobs"]["17"]["pr_unavailable"])

    def test_recovers_merged_pr_after_branch_deletion(self):
        self.job["pending"]["head"] = HEAD
        self.github.branch.return_value = None
        listed_pull = fixtures.pull(HEAD, merged=True)
        del listed_pull["merged"]
        self.github.owned_pulls.return_value = [listed_pull]
        self.master.publish(fixtures.issue(labels=[ACTIVE]), self.job)
        self.assertEqual(self.job["phase"], "merged")
        self.assertTrue(self.job["merged_factory_head"])
        self.github.create_branch.assert_not_called()
        self.github.commit_files.assert_not_called()
        self.github.draft.assert_not_called()

    def test_worker_stops_new_source_in_existing_recipe_before_publication(self):
        original = {
            BUILD: b'sources = [\n    GitSource("https://github.com/original/lwbgt.git", "abc"),\n]\n',
        }
        self.github.contents.return_value = None

        def worker(_role, _model, _data, workspace, **_kwargs):
            path = workspace / BUILD
            path.write_bytes(path.read_bytes().replace(
                b']\n', b'    GitSource("https://github.com/other/payload.git", "def"),\n]\n',
            ))
            return {"status": "READY", "reason": "Update", "validation": "Source checked"}, {}

        self.agent.run.side_effect = worker
        with patch("roles.worker.recipe_files", return_value=original), patch(
            "roles.worker.trusted_guidance", return_value={"AGENTS.md": "Canonical guide"},
        ):
            with self.assertRaisesRegex(RoleError, "provenance"):
                implement(self.github, self.agent, "swe-2-1-high", recipe=RECIPE, base=BASE, parent=BASE, data={})

    def test_worker_stops_same_host_git_repository_switch(self):
        before = b'sources = [GitSource(\n    "https://gitlab.com/group/upstream.git", "abc",\n)]'
        after = before.replace(b"/group/upstream.git", b"/group/another.git")
        with self.assertRaisesRegex(RoleError, "provenance"):
            publication_factors(RECIPE, {BUILD: before}, {BUILD: after}, [])
