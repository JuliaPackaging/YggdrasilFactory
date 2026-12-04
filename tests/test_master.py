from argparse import Namespace
import base64
from copy import deepcopy
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from github import ACTIVE, INACTIVE, GitHub, GitHubError, State
from master import FACTORY, TARGET, Master, active_issue, marker, new_job, now, pr_title, task_branch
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
                state = State(github, require_private=True)
                with self.assertRaisesRegex(GitHubError, "private"):
                    state.init_branch()
                with self.assertRaisesRegex(GitHubError, "private"):
                    state.save({"stage": "review"}, "test")
                github.create_branch.assert_not_called()
                github.request.assert_not_called()

    def test_public_state_allows_safe_data_and_blocks_secrets_or_local_paths(self):
        github = Mock(factory=FACTORY)
        github.repo.return_value = {"visibility": "public", "default_branch": "main"}
        github.request.return_value = {"content": {"sha": HEAD}}
        state = State(github)
        state.save({"stage": "review", "jobs": {}}, "safe update")
        github.request.assert_called_once()
        for bad in (
            {"token": "ghp_" + "a" * 30},
            {"auth": "Bearer " + "x" * 24},
            {"key": "-----BEGIN OPENSSH PRIVATE KEY-----"},
            {"path": "/Users/viral/secret"},
            {"path": "/home/runner/work"},
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(GitHubError, "Refusing to write"):
                state.save(bad, "unsafe")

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

    def test_reconcile_tracks_closed_issue_outside_open_list(self):
        self.master.data["bootstrapped"] = True
        self.master.data["jobs"]["17"] = {**new_job(), "phase": "review"}
        self.github.issue.return_value = {
            "number": 17, "html_url": f"https://github.com/{TARGET}/issues/17",
            "title": "Bump lwbgt", "created_at": CUTOFF, "state": "closed", "labels": [],
        }
        self.master.reconcile_labels([])
        self.assertEqual(self.master.data["jobs"]["17"]["phase"], "closed")
        self.github.set_label.assert_called_once_with(17, False, set())

    def test_escalation_uses_free_xhigh_before_maintainer_decision(self):
        self.agent.available_models.return_value = {"swe-2-1-high", "swe-2-1-xhigh"}
        job = new_job()
        self.master.escalation(job, "Needs deeper analysis")
        self.assertEqual(job["strong_model"], "swe-2-1-xhigh")
        self.assertEqual(self.master.model(job), "swe-2-1-xhigh")
        self.master.escalation(job, "Still stuck")
        self.assertEqual(job["phase"], "decision")

    def test_pr_body_includes_risk_assessment_and_syncs_in_place(self):
        job = self.pending()
        self.github.branch.side_effect = [None, HEAD]
        self.github.owned_pulls.return_value = []
        self.github.commit_files.return_value = HEAD
        self.github.request.return_value = {"login": "factory-operator"}
        self.github.draft.return_value = pull()
        self.master.publish(issue(), job)
        draft_body = self.github.draft.call_args.args[3]
        self.assertEqual(self.github.draft.call_args.args[2], "[lwbgt] Bump lwbgt")
        self.assertIn("## Risk assessment", draft_body)
        self.assertIn("`YL1`", draft_body)
        job.update(risk="low", flags=[], writer_sessions=["writer-session"])
        live_pull = {**pull(), "body": draft_body, "node_id": "PR_node_1"}
        self.github.pull.return_value = live_pull
        self.github.issue_body.return_value = "Release bump"
        self.github.request.side_effect = None
        self.github.request.return_value = [[]]
        self.github.checks.return_value = {
            "buildkite/yggdrasil": ("success", ""),
            "buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu": ("success", ""),
        }
        evidence = {"provenance": "v1.1.0", "matrix": "1/1", "abi_products": "ok",
                    "jll_smoke": None, "audit_license": "MIT"}
        answer = {"head": HEAD, "base": BASE, "verdict": "MERGE", "criterion": "YL1",
                  "flags": [], "reason": "Clean release bump", "evidence": evidence,
                  "followups": [], "agent": {"harness": "devin", "model": "swe-2-1-high", "session": "rev123"}}
        with patch("master.review_input", return_value=({"head": HEAD}, set())), \
                patch("master.review", return_value=answer):
            self.master.assess_pull(issue(), job, live_pull)
        self.github.update_pull_body.assert_called_once()
        updated_body = self.github.update_pull_body.call_args.args[1]
        self.assertIn("ready for maintainer review and merge", updated_body)
        self.assertIn("Clean release bump", updated_body)

    def test_merge_preflight_and_execute_merge(self):
        evidence = {"provenance": "v1.1.0", "matrix": "1/1", "abi_products": "ok",
                    "jll_smoke": None, "audit_license": "MIT"}
        job = {
            **new_job(), "phase": "ready", "pr": 170, "recipe": "L/lwbgt", "risk": "low", "flags": [],
            "owned_head": HEAD, "branch": BRANCH, "base_branch": "master", "review_tier": "advisory",
            "writer_sessions": ["writer-session"],
            "review": {"head": HEAD, "base": BASE, "verdict": "MERGE", "criterion": "YL1", "evidence": evidence},
        }
        live_pull = {**pull(), "node_id": "PR_node_1", "title": "Update L/lwbgt recipe"}
        self.github.request.return_value = [[]]
        self.github.checks.return_value = {
            "buildkite/yggdrasil": ("success", ""),
            "buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu": ("success", ""),
        }
        auto_check = self.master.merge_preflight(issue(), job, live_pull, automerge=True)
        self.assertFalse(auto_check["eligible"])
        self.assertIn("counted review", "; ".join(auto_check["reasons"]))
        manual_check = self.master.merge_preflight(issue(), job, live_pull, automerge=False)
        self.assertTrue(manual_check["eligible"])
        self.github.pull.return_value = pull(merged=True)
        result = self.master.execute_merge(issue(), job, live_pull, automerge=False)
        self.assertTrue(result["eligible"])
        self.github.mark_ready_for_review.assert_called_once_with("PR_node_1")
        self.github.squash_merge.assert_called_once()
        self.assertEqual(job["phase"], "merged")
        self.assertEqual(job["publication"], {"state": "unverified"})

    def test_status_report_includes_full_urls_and_criteria(self):
        self.store.load.return_value = {
            "version": 1, "target": TARGET, "push": TARGET, "cutoff": CUTOFF,
            "bootstrapped": True, "calls": 2, "jobs": {
                "17": {
                    "phase": "ready", "recipe": "L/lwbgt", "risk": "low", "flags": [],
                    "pr_url": f"https://github.com/{TARGET}/pull/170",
                    "review": {"head": HEAD, "base": BASE, "verdict": "MERGE", "criterion": "YL1"},
                    "review_tier": "advisory", "recommendation": "MERGE", "reason": "Clean bump",
                },
            },
        }
        self.github.issues.return_value = [issue()]
        with patch("builtins.print") as output:
            self.master.status_report()
        text = output.call_args.args[0]
        self.assertIn(f"https://github.com/{TARGET}/issues/17", text)
        self.assertIn(f"https://github.com/{TARGET}/pull/170", text)
        self.assertIn("YL1", text)

    def test_pr_title_uses_yggdrasil_package_prefix(self):
        self.assertEqual(pr_title("L/lwbgt", "Bump lwbgt"), "[lwbgt] Bump lwbgt")
        self.assertEqual(pr_title("L/lwbgt", "[lwbgt] Update to v1.3.0"), "[lwbgt] Update to v1.3.0")
        self.assertEqual(pr_title("0_RootFS/gcc", ""), "[gcc] Update recipe")

    def test_github_comments_bound_output(self):
        gh = GitHub(TARGET, FACTORY, TARGET)
        with patch.object(gh, "request", return_value=[
            {"user": {"login": "alice"}, "created_at": CUTOFF, "body": "  First note  "},
            {"user": {"login": "bob"}, "created_at": CUTOFF, "body": "x" * 2000},
        ]):
            rows = gh.issue_comments(17)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["author"], "alice")
        self.assertEqual(len(rows[1]["body"]), 1500)

        with patch.object(gh, "request", side_effect=[
            [{"user": {"login": "rev"}, "state": "COMMENTED", "body": "Looks ok"}],
            [{"user": {"login": "rev"}, "path": "L/lwbgt/build_tarballs.jl", "line": 10, "body": "Add tag="}],
        ]):
            review_rows = gh.pull_review_comments(170)
        self.assertEqual(len(review_rows), 2)
        self.assertEqual(review_rows[1]["path"], "L/lwbgt/build_tarballs.jl")

    def test_durable_request_receipt_prevents_replaying_after_restart(self):
        github, store = Mock(), Mock()
        master = Master(github, store, Mock(), Namespace())
        master.data = {"jobs": {}}
        github.issues.return_value = [issue()]
        args = Namespace(command="pause", issue=17, reason="Hold pending evidence")
        with patch.object(master, "claim", return_value=True), patch.object(master, "release"):
            master.operator(args, request_id="fixture-request")
            master.operator(args, request_id="fixture-request")
        job = master.data["jobs"]["17"]
        self.assertFalse(job["enroll"])
        self.assertEqual(job["operator_requests"]["fixture-request"]["action"], "pause")
        self.assertEqual(job["operator_requests"]["fixture-request"]["reason"], args.reason)
        self.assertEqual(len(job["operator_notes"]), 1)
        store.save.assert_called_once()

    def test_chat_views_bound_report_and_omit_staged_recipe_contents(self):
        github, store = Mock(target=TARGET, factory=FACTORY, push=TARGET), Mock()
        master = Master(github, store, Mock(), Namespace())
        job = {"phase": "decision", "reason": "Needs audit", "pending": {
            "id": "reserved", "additions": {"build_tarballs.jl": "large contents"}, "deletions": [],
        }}
        store.load.return_value = {
            "version": 1, "target": TARGET, "push": TARGET, "cutoff": CUTOFF,
            "bootstrapped": True, "jobs": {str(n): job for n in range(1, 21)},
        }
        github.issues.return_value = [issue()]
        github.issue.return_value = {
            "html_url": f"https://github.com/{TARGET}/issues/17", "title": "Bump lwbgt",
            "state": "open", "labels": [],
        }
        with patch("builtins.print") as output:
            master.snapshot(summary=True)
            summary = json.loads(output.call_args.args[0])
            self.assertEqual(summary["phases"], {"decision": 20})
            self.assertEqual(len(summary["decision"]), 12)
            self.assertNotIn("jobs", summary)
            master.snapshot(number=17)
            detail = json.loads(output.call_args.args[0])
            self.assertEqual(detail["job"]["pending"], {"id": "reserved"})
