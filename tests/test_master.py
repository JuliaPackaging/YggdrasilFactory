from argparse import Namespace
import base64
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

from github import ACTIVE, INACTIVE, GitHub, GitHubError, State
from master import FACTORY, TARGET, Master, active_issue, marker, new_job, now, task_branch
from roles.reviewer import review_input
from roles.runner import RoleError

BASE = "a" * 40
HEAD = "b" * 40
NEW = "c" * 40
CUTOFF = "2026-12-03T20:00:00Z"
BRANCH = task_branch(17, "0123456789abcdef")


def issue(number=17, *, date="2026-12-03T20:00:01Z", state="OPEN", labels=()):
    return {
        "number": number, "url": f"https://github.com/{TARGET}/issues/{number}",
        "title": "Bump lwbgt", "createdAt": date, "state": state,
        "labels": {"nodes": [{"name": name} for name in labels]},
    }


def pull(sha=HEAD, *, merged=False):
    return {
        "number": 170, "html_url": f"https://github.com/{TARGET}/pull/170",
        "head": {"sha": sha, "repo": {"full_name": TARGET}, "ref": BRANCH},
        "base": {"sha": BASE, "ref": "master"}, "draft": True, "state": "open",
        "body": "<!-- yggdrasil-factory issue=17 -->", "mergeable": True,
        "changed_files": 1, "merged": merged, "merge_commit_sha": NEW,
        "merged_at": CUTOFF if merged else None,
    }


class ReadTests(TestCase):
    def test_graphql_issue_cursor(self):
        github = GitHub(TARGET, FACTORY, TARGET)
        pages = [
            {"repository": {"issues": {"nodes": [issue(1)], "pageInfo": {
                "endCursor": "next", "hasNextPage": True,
            }}}},
            {"repository": {"issues": {"nodes": [issue(2)], "pageInfo": {"hasNextPage": False}}}},
        ]
        with patch.object(github, "graphql", side_effect=pages) as query:
            self.assertEqual([row["number"] for row in github.issues()], [1, 2])
            self.assertEqual(query.call_args_list[-1].args[1]["endCursor"], "next")

    def test_store_uses_expected_blob(self):
        github = Mock(factory=FACTORY)
        github.repo.return_value = {"visibility": "private"}
        github.contents.return_value = {"sha": BASE, "encoding": "base64", "content": "e30="}
        github.request.return_value = {"content": {"sha": HEAD}}
        state = State(github)
        self.assertEqual(state.load(), {})
        state.save({"stage": "review"}, "test")
        self.assertEqual(github.request.call_args.kwargs["body"]["sha"], BASE)
        self.assertEqual(state.sha, HEAD)

    def test_only_a_private_repo_can_receive_operational_state(self):
        for visibility in ("public", "internal", None):
            with self.subTest(visibility=visibility):
                github = Mock(factory=FACTORY)
                github.repo.return_value = {"visibility": visibility, "default_branch": "main"}
                github.branch.return_value = None
                state = State(github)
                with self.assertRaisesRegex(GitHubError, "private"):
                    state.init_branch()
                with self.assertRaisesRegex(GitHubError, "private"):
                    state.save({"stage": "review"}, "test")
                github.create_branch.assert_not_called()
                github.request.assert_not_called()

    def test_reviewer_drops_incomplete_or_stale_diff(self):
        github = Mock()
        github.pull_files.return_value = [{"filename": "L/lwbgt/build_tarballs.jl"}]
        github.pull_diff.return_value = '+version = v"1.1.0"'
        github.pull.return_value = pull(NEW)
        self.assertEqual(review_input(github, pull(), {}, "L/lwbgt", issue()), (None, set()))
        github.pull.return_value = {**pull(), "changed_files": 2}
        with self.assertRaises(RoleError):
            review_input(github, pull(), {}, "L/lwbgt", issue())


class MasterTests(TestCase):
    def setUp(self):
        self.github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        self.store = Mock()
        self.agent = Mock()
        self.args = Namespace(label_batch=12, daily_calls=10, strong_model=None)
        self.master = Master(self.github, self.store, self.agent, self.args)
        self.master.data = {
            "cutoff": CUTOFF, "jobs": {}, "day": now()[:10], "calls": 0, "bootstrapped": False,
        }

    def test_old_closed_and_preexisting_active_are_backfilled(self):
        rows = [
            issue(1, date=CUTOFF, labels=[ACTIVE, "bug"]),
            issue(2, date=CUTOFF, state="CLOSED"),
            issue(3),
        ]
        self.assertEqual(self.master.reconcile_labels(rows), 3)
        self.github.set_label.assert_any_call(1, False, {ACTIVE, "bug"})
        self.github.set_label.assert_any_call(2, False, set())
        self.github.set_label.assert_any_call(3, True, set())
        self.assertFalse(active_issue(rows[0], CUTOFF, None))
        self.assertTrue(active_issue(rows[2], CUTOFF, None))
        self.assertTrue(self.master.data["bootstrapped"])

    def test_explicit_inactive_or_closed_never_enrolls(self):
        self.assertFalse(active_issue(issue(labels=[ACTIVE, INACTIVE]), CUTOFF, None))
        self.assertFalse(active_issue(issue(state="CLOSED"), CUTOFF, {"phase": "work", "enroll": True}))
        self.assertTrue(active_issue(issue(date=CUTOFF, labels=[INACTIVE]), CUTOFF,
                                    {"phase": "work", "enroll": True}))

    def test_second_scheduler_does_not_replace_lease(self):
        self.store.load.return_value = {
            "version": 1, "target": TARGET, "push": TARGET,
            "lease": {"token": "another", "until": "2999-12-03T20:00:00Z"},
        }
        self.assertFalse(self.master.claim())
        self.store.save.assert_not_called()

    def test_daily_budget_claims_before_spawning(self):
        self.master.data["calls"] = 9
        job = new_job()
        self.assertTrue(self.master.spend(job))
        self.assertFalse(self.master.spend(job))
        self.assertEqual(job["calls"], 1)
        self.assertEqual(self.master.data["calls"], 10)
        self.store.save.assert_called_once()

    def pending(self):
        return {
            **new_job(), "phase": "publish", "recipe": "L/lwbgt", "base_branch": "master",
            "branch_base": BASE, "branch": BRANCH, "pending": {
                "id": "reserved", "parent": BASE, "validation": "Visually checked the source tag",
                "agent": {"harness": "devin fixture", "model": "swe-2-1-high", "session": "local123"},
                "additions": {"L/lwbgt/build_tarballs.jl": base64.b64encode(b"version = v\"1.1.0\"").decode()},
                "deletions": [],
            },
        }

    def test_publish_creates_draft_on_exact_branch(self):
        job = self.pending()
        self.github.branch.side_effect = [None, HEAD]
        self.github.owned_pulls.return_value = []
        self.github.commit_files.return_value = HEAD
        self.github.request.return_value = {"login": "factory-operator"}
        self.github.draft.return_value = pull()
        self.master.publish(issue(), job)
        self.github.create_branch.assert_called_once_with(TARGET, BRANCH, BASE)
        self.assertEqual(self.github.commit_files.call_args.args[1], BASE)
        self.assertIn(marker(17, "reserved"), self.github.commit_files.call_args.args[3])
        self.assertIn("UNREVIEWED", self.github.draft.call_args.args[3])
        self.assertEqual((job["phase"], job["owned_head"]), ("review", HEAD))
        self.assertNotIn("pending", job)

    def test_restart_recovers_commit_and_draft_without_a_second_write(self):
        job = self.pending()
        self.github.branch.return_value = HEAD
        self.github.commit_info.return_value = {
            "parents": [{"sha": BASE}], "message": marker(17, "reserved"),
        }
        self.github.owned_pulls.return_value = [pull()]
        self.master.publish(issue(), job)
        self.github.commit_files.assert_not_called()
        self.github.draft.assert_not_called()
        self.assertEqual(job["pr"], 170)

    def test_foreign_commit_blocks_publication(self):
        job = self.pending()
        self.github.branch.return_value = NEW
        self.github.commit_info.return_value = {"parents": [{"sha": BASE}], "message": "Someone else's commit"}
        with self.assertRaises(RoleError):
            self.master.publish(issue(), job)
        self.github.commit_files.assert_not_called()
        self.github.draft.assert_not_called()

    def test_changed_head_invalidates_ready_even_when_ci_waits(self):
        job = {
            **new_job(), "phase": "ready", "recipe": "L/lwbgt", "risk": "low",
            "observed_head": HEAD, "first_seen": now(), "recommendation": "MERGE",
            "review": {"head": HEAD, "base": BASE},
        }
        self.github.checks.return_value = {}
        self.github.request.return_value = [[]]
        self.assertFalse(self.master.assess_pull(issue(), job, pull(NEW)))
        self.assertEqual(job["phase"], "review")
        self.assertNotIn("recommendation", job)
        self.agent.run.assert_not_called()

    def test_review_sends_repeated_changes_to_optional_stronger_model(self):
        job = self.pending()
        job.update(phase="review", rounds=1, flags=[], owned_head=HEAD, first_seen=now())
        self.args.strong_model = "stronger-fixture"
        self.github.pull.return_value = pull()
        self.github.issue_body.return_value = "Release bump"
        self.github.request.return_value = [[]]
        self.github.checks.return_value = {
            "buildkite/yggdrasil": ("success", ""),
            "buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu": ("success", ""),
        }
        answer = {"head": HEAD, "base": BASE, "verdict": "CHANGES", "flags": [], "reason": "Fix patch",
                  "agent": {"model": "swe-2-1-high"}}
        with patch("master.review_input", return_value=({"head": HEAD}, set())), \
                patch("master.review", return_value=deepcopy(answer)):
            self.assertTrue(self.master.assess_pull(issue(), job, pull()))
        self.assertEqual(job["phase"], "fix")
        self.assertTrue(job["strong_used"])
        self.assertEqual(self.master.model(job), "stronger-fixture")

    def test_manual_merge_leaves_publication_unverified(self):
        job = {**new_job(), "phase": "ready", "pr": 170}
        self.github.pull.return_value = pull(merged=True)
        self.assertIsNone(self.master.poll_pull(issue(), job))
        self.assertEqual(job["phase"], "merged")
        self.assertEqual(job["publication"], {"state": "unverified"})

    def test_merge_is_observed_even_when_paused(self):
        job = {**new_job(), "phase": "ready", "pr": 170, "enroll": False}
        self.master.data["jobs"]["17"] = job
        self.github.pull.return_value = pull(merged=True)
        self.master.reconcile_labels([issue(labels=[INACTIVE])])
        self.assertEqual(job["phase"], "merged")

    def test_resumed_escalation_requires_operator_opt_in(self):
        job = {**new_job(), "strong_used": True, "strong_model": "stronger-fixture"}
        with self.assertRaisesRegex(RoleError, "assigned escalation model"):
            self.master.model(job)

    def test_permanent_github_error_isolated_to_issue(self):
        job = self.pending()
        self.github.branch.side_effect = GitHubError("Forbidden", 403)
        self.assertTrue(self.master.advance(issue(), job))
        self.assertEqual(job["phase"], "decision")
        self.assertIn("pending", job)

    def test_formal_review_arriving_during_session_blocks_recommendation(self):
        job = {**self.pending(), "phase": "ready", "flags": [], "risk": "low",
               "first_seen": now(), "recommendation": "MERGE"}
        self.github.pull.return_value = pull()
        self.github.issue_body.return_value = "Release bump"
        self.github.request.side_effect = [
            [[]], [[{"user": {"login": "maintainer"}, "state": "CHANGES_REQUESTED"}]],
        ]
        self.github.checks.return_value = {
            "buildkite/yggdrasil": ("success", ""),
            "buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu": ("success", ""),
        }
        answer = {"head": HEAD, "base": BASE, "verdict": "MERGE", "flags": [], "reason": "Verified",
                  "agent": {"model": "swe-2-1-high"}, "evidence": {}}
        with patch("master.review_input", return_value=({"head": HEAD}, set())), \
                patch("master.review", return_value=deepcopy(answer)):
            self.assertTrue(self.master.assess_pull(issue(), job, pull()))
        self.assertEqual(job["recommendation"], "DECISION")
        self.assertEqual(job["phase"], "decision")
