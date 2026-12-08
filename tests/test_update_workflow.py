from argparse import Namespace
import base64
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from github import GitHubError
from master import FACTORY, TARGET, Master, marker, new_job, now, task_branch
from roles.runner import RoleError

BASE = "a" * 40
HEAD = "b" * 40
RECIPE = "Z/Zstd"
BUILD = f"{RECIPE}/build_tarballs.jl"
OLD = b'version = v"1.5.6"\nArchiveSource("https://example.org/zstd-$(version).tar.gz", "' + b"1" * 64 + b'")\n'
NEW = OLD.replace(b"1.5.6", b"1.5.7").replace(b"1" * 64, b"2" * 64)


def issue():
    return {"number": 17, "url": f"https://github.com/{TARGET}/issues/17", "title": "Update Zstd to 1.5.7"}


def blob(data):
    return {"type": "file", "encoding": "base64", "size": len(data), "content": base64.b64encode(data).decode()}


class UpdateWorkflowTests(TestCase):
    def setUp(self):
        self.github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        self.github.repo.return_value = {"default_branch": "master"}
        self.branches = {"master": BASE}
        self.github.branch.side_effect = lambda repo, name: self.branches.get(name)
        self.github.contents.side_effect = self.contents
        self.github.issue_body.return_value = "Please update to 1.5.7"
        self.agent = Mock()
        self.args = Namespace(label_batch=12, daily_calls=10, strong_model=None, update_workflow="update_recipe.yml")
        self.master = Master(self.github, Mock(), self.agent, self.args)
        self.master.data = {"cutoff": now(), "jobs": {}, "day": now()[:10], "calls": 0, "bootstrapped": True}
        self.master.save = Mock()
        self.master.renew_if_needed = Mock()
        self.job = {**new_job(), "phase": "work", "recipe": RECIPE, "flags": [], "risk": "low",
                    "difficulty": "easy", "reason": "Routine update", "version": "1.5.7"}

    def contents(self, repo, path, ref):
        if path == RECIPE:
            return [{"path": BUILD, "type": "file"}]
        if path == BUILD:
            return blob(NEW if ref == HEAD else OLD)
        return None

    def dispatched(self):
        self.assertTrue(self.master.advance(issue(), self.job))
        self.assertEqual(self.job["phase"], "update")
        return self.job["update"]["branch"]

    def finish(self, branch, *, result, conclusion="success", pushed=True, files=None, parents=None):
        self.github.workflow_runs.return_value = [
            {"id": 1, "title": "Update Z/Zstd to 1.5.7 on some/other-branch", "status": "completed",
             "conclusion": "success", "url": "https://github.com/x/actions/runs/1"},
            {"id": 2, "title": f"Update Z/Zstd to 1.5.7 on {branch}", "status": "completed",
             "conclusion": conclusion, "url": f"https://github.com/{TARGET}/actions/runs/2"},
        ]
        self.github.run_artifact.return_value = None if result is None else json.dumps(result).encode()
        if pushed:
            self.branches[branch] = HEAD
        self.github.compare.return_value = {
            "status": "ahead",
            "commits": [{"sha": HEAD, "parents": parents or [BASE]}],
            "files": files or [{"filename": BUILD, "status": "modified"}],
        }

    def test_dispatches_the_workflow_before_any_agent_and_publishes_its_commit(self):
        branch = self.dispatched()
        self.agent.run.assert_not_called()
        self.assertEqual(self.master.data["calls"], 0)
        workflow, ref, inputs = self.github.dispatch_workflow.call_args.args
        self.assertEqual((workflow, ref), ("update_recipe.yml", "master"))
        self.assertEqual(inputs, {
            "name": RECIPE, "version": "1.5.7", "branch": branch, "base": BASE, "open-pr": "false",
            "commit-trailer": marker(17, self.job["update"]["id"]),
        })
        self.assertEqual(branch, task_branch(17, self.job["update"]["id"][:16]))
        # The reservation is saved before the dispatch
        self.master.save.assert_called_once()

        # Nothing yet: wait
        self.github.workflow_runs.return_value = []
        self.assertFalse(self.master.advance(issue(), self.job))
        self.assertEqual(self.job["phase"], "update")

        self.finish(branch, result={"status": "proposed", "recipe": RECIPE, "name": "Zstd"})
        self.assertTrue(self.master.advance(issue(), self.job))
        self.assertEqual(self.job["phase"], "publish")
        self.github.run_artifact.assert_called_once_with(2, "update", "result.json")
        pending = self.job["pending"]
        self.assertEqual((pending["head"], pending["parent"], pending["additions"]), (HEAD, BASE, {}))
        self.assertEqual(self.job["branch"], branch)

        # The usual publication opens the draft from the workflow's commit, and writes none
        draft = {
            "number": 170, "html_url": f"https://github.com/{TARGET}/pull/170",
            "head": {"sha": HEAD, "repo": {"full_name": TARGET}, "ref": branch},
            "base": {"sha": BASE, "ref": "master"}, "draft": True, "state": "open",
            "body": "<!-- yggdrasil-factory issue=17 -->", "merged_at": None,
        }
        self.github.owned_pulls.return_value = []
        self.github.login.return_value = "bot"
        self.github.draft.return_value = draft
        self.assertTrue(self.master.advance(issue(), self.job))
        self.github.commit_files.assert_not_called()
        self.github.create_branch.assert_not_called()
        self.assertEqual(self.github.draft.call_args.args[:2], (branch, "master"))
        self.assertEqual((self.job["phase"], self.job["pr"], self.job["owned_head"]), ("review", 170, HEAD))
        self.agent.run.assert_not_called()

    def test_declined_update_goes_to_the_worker_with_the_reason(self):
        branch = self.dispatched()
        self.finish(branch, result={"status": "declined", "reason": "the version is computed"}, pushed=False)
        self.assertTrue(self.master.advance(issue(), self.job))
        self.assertEqual(self.job["phase"], "work")
        self.assertIn("the version is computed", self.job["update"]["outcome"])
        with patch("master.implement", return_value=({"status": "DECISION", "reason": "x"}, {}, {}, [])) as implement:
            self.assertTrue(self.master.advance(issue(), self.job))
        self.github.dispatch_workflow.assert_called_once()
        self.assertIn("the version is computed", implement.call_args.kwargs["data"]["update_attempt"])

    def test_failed_missing_or_slow_runs_fall_back(self):
        for name, setup in (
            ("failed", lambda branch: self.finish(branch, result=None, conclusion="failure", pushed=False)),
            ("no result", lambda branch: self.finish(branch, result=None, pushed=False)),
            ("unsafe reason", lambda branch: self.finish(
                branch, result={"status": "declined", "reason": "see /home/runner/x"}, pushed=False)),
        ):
            with self.subTest(name):
                self.setUp()
                setup(self.dispatched())
                self.assertTrue(self.master.advance(issue(), self.job))
                self.assertEqual(self.job["phase"], "work")
                self.assertNotIn("/home/", self.job["update"]["outcome"])
        self.setUp()
        self.dispatched()
        self.github.workflow_runs.return_value = []
        self.job["update"]["since"] = "2020-01-01T00:00:00Z"
        self.assertTrue(self.master.advance(issue(), self.job))
        self.assertEqual((self.job["phase"], self.job["update"]["outcome"]),
                         ("work", "The update workflow run did not start"))

    def test_unexpected_branch_contents_need_a_maintainer(self):
        proposed = {"status": "proposed", "recipe": RECIPE}
        for name, kwargs in (
            ("another file", {"result": proposed, "files": [{"filename": ".github/workflows/x.yml", "status": "added"}]}),
            ("two files", {"result": proposed, "files": [
                {"filename": BUILD, "status": "modified"}, {"filename": "L/LibGit/build_tarballs.jl", "status": "modified"}]}),
            ("another parent", {"result": proposed, "parents": ["d" * 40]}),
            ("another recipe", {"result": {"status": "proposed", "recipe": "L/LibGit"}}),
            ("declined but pushed", {"result": {"status": "declined", "reason": "no"}}),
        ):
            with self.subTest(name):
                self.setUp()
                self.finish(self.dispatched(), **kwargs)
                self.assertTrue(self.master.advance(issue(), self.job))
                self.assertEqual(self.job["phase"], "decision")
                self.assertNotIn("pending", self.job)

    def test_a_provenance_change_by_the_workflow_needs_a_maintainer(self):
        global NEW
        original, NEW = NEW, NEW.replace(b"example.org", b"example.net")
        try:
            self.finish(self.dispatched(), result={"status": "proposed", "recipe": RECIPE})
            self.assertTrue(self.master.advance(issue(), self.job))
            self.assertEqual(self.job["phase"], "decision")
            self.assertIn("provenance", self.job["reason"])
        finally:
            NEW = original

    def test_without_permission_or_reason_to_dispatch_the_worker_runs(self):
        worker = ({"status": "DECISION", "reason": "x"}, {}, {}, [])
        self.github.dispatch_workflow.side_effect = GitHubError("no", 403)
        with patch("master.implement", return_value=worker) as implement:
            self.assertTrue(self.master.advance(issue(), self.job))
        implement.assert_called_once()
        self.assertIn("could not be dispatched", self.job["update"]["outcome"])

        for name, change in (
            ("no version", lambda: self.job.pop("version")),
            ("disabled", lambda: setattr(self.args, "update_workflow", "")),
            ("fork", lambda: setattr(self.github, "push", "someone/Yggdrasil")),
            ("operator note", lambda: self.job.update(operator_notes=[{"action": "activate", "reason": "also patch"}])),
            ("new recipe", lambda: setattr(self.github.contents, "side_effect", lambda *a: None)),
        ):
            with self.subTest(name):
                self.setUp()
                change()
                with patch("master.implement", return_value=worker) as implement:
                    self.master.advance(issue(), self.job)
                self.github.dispatch_workflow.assert_not_called()
                self.assertNotIn("update", self.job)

    def test_triage_keeps_only_a_plain_version_of_an_easy_issue(self):
        for version, difficulty, kept in (
            ("1.5.7", "easy", True), ("v2.0", "easy", True), ("1.5.7", "medium", False),
            ("1.0; rm", "easy", False), ("", "easy", False), (None, "easy", False), (157, "easy", False),
        ):
            with self.subTest(version=version, difficulty=difficulty):
                job = new_job()
                self.agent.run.return_value = ({
                    "route": "WORK", "difficulty": difficulty, "recipe": RECIPE, "flags": [],
                    "reason": "Routine", "version": version,
                }, {"harness": "h", "model": "m"})
                self.github.issue_comments.return_value = []
                self.master.triage(issue(), job)
                self.assertEqual(job.get("version"), version if kept else None)


class WorkflowApiTests(TestCase):
    def setUp(self):
        from github import GitHub
        self.github = GitHub(TARGET, FACTORY, TARGET)

    def archive(self, files):
        import io
        import zipfile
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        return data.getvalue()

    def test_dispatch_and_runs(self):
        with patch.object(self.github, "request", return_value=None) as request:
            self.github.dispatch_workflow("update_recipe.yml", "master", {"name": "Z/Zstd"})
        self.assertEqual(request.call_args.args[0], f"repos/{TARGET}/actions/workflows/update_recipe.yml/dispatches")
        self.assertEqual(request.call_args.kwargs["body"], {"ref": "master", "inputs": {"name": "Z/Zstd"}})
        rows = {"workflow_runs": [{"id": 5, "display_title": "Update x on b", "status": "queued",
                                   "conclusion": None, "html_url": "u", "actor": {"login": "x"}}]}
        with patch.object(self.github, "request", return_value=rows) as request:
            runs = self.github.workflow_runs("update_recipe.yml", "2026-12-07T00:00:00Z")
        self.assertIn("event=workflow_dispatch", request.call_args.args[0])
        self.assertEqual(runs, [{"id": 5, "title": "Update x on b", "status": "queued", "conclusion": None, "url": "u"}])

    def test_run_artifact_reads_one_bounded_member(self):
        listing = {"artifacts": [{"id": 9, "name": "update", "size_in_bytes": 300, "expired": False}]}
        body = self.archive({"result.json": '{"status":"declined"}', "update.patch": "x"})
        with patch.object(self.github, "request", return_value=listing), \
                patch("github.subprocess.run", return_value=Mock(returncode=0, stdout=body)) as run:
            self.assertEqual(self.github.run_artifact(3, "update", "result.json"), b'{"status":"declined"}')
            self.assertIn(f"repos/{TARGET}/actions/artifacts/9/zip", run.call_args.args[0])
            self.assertIsNone(self.github.run_artifact(3, "update", "missing.json"))
            self.assertIsNone(self.github.run_artifact(3, "other", "result.json"))
            self.assertIsNone(self.github.run_artifact(3, "update", "result.json", max_bytes=5))
        with patch.object(self.github, "request", return_value=listing), \
                patch("github.subprocess.run", return_value=Mock(returncode=0, stdout=b"not a zip")):
            self.assertIsNone(self.github.run_artifact(3, "update", "result.json"))
        with patch.object(self.github, "request", return_value=listing), \
                patch("github.subprocess.run", return_value=Mock(returncode=1, stdout=b"")):
            with self.assertRaises(GitHubError):
                self.github.run_artifact(3, "update", "result.json")
