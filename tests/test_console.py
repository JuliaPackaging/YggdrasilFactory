from argparse import Namespace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch

import test_master as fixtures
from console import Cycle, GOAL, ROOT, chat_command
from github import GitHub, GitHubError
from master import FACTORY, TARGET, LeaseBusy, Master


class ConsoleTests(TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.cycle = Cycle(self.root / "control")
        self.master = Mock(args=Namespace(target=TARGET, factory=FACTORY, push=None, interval=300))

    def test_goal_launches_foreground_devin_and_claude(self):
        for harness, marker in (("devin", "--prompt-file"), ("claude", "--permission-mode")):
            with self.subTest(harness=harness):
                script = self.root / harness
                script.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
                script.chmod(0o700)
                env = {**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}"}
                result = subprocess.run(
                    [str(ROOT / "goal.sh"), "chat", harness], cwd=self.root, env=env,
                    capture_output=True, text=True, check=True, timeout=5,
                ).stdout
                self.assertIn(marker, result)
                self.assertNotIn("--print", result.splitlines())
                if harness == "claude":
                    self.assertIn("YggdrasilFactory operator goal", result)
                else:
                    self.assertIn(str(GOAL), result)

    def test_resume_uses_the_native_session_id(self):
        for harness in ("devin", "claude"):
            command = chat_command(harness, "session-fixture-123")
            self.assertEqual(command[command.index("--resume") + 1], "session-fixture-123")
        self.assertNotIn("--model", chat_command("devin", "session-fixture-123"))

    def test_opening_status_does_not_create_runtime_state(self):
        self.assertFalse(self.cycle.running())
        self.assertFalse(self.cycle.stop())
        self.assertFalse(self.cycle.path.exists())

    def test_stop_during_access_preflight_cancels_the_launch(self):
        def preflight(*_args, **_kwargs):
            self.assertTrue(self.cycle.stop())

        with patch("console.check_access", side_effect=preflight), patch("console.subprocess.Popen") as launch:
            self.assertFalse(self.cycle.start())
        launch.assert_not_called()
        self.assertFalse(self.cycle.running())

    def test_worker_inherits_lock_after_launcher_exits(self):
        code = "import sys; print('started', flush=True); sys.stdin.read()"
        with self.cycle.claim() as lock:
            with subprocess.Popen(
                [sys.executable, "-c", code], pass_fds=(lock.fileno(),),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            ) as child:
                self.assertEqual(child.stdout.readline(), b"started\n")
                # Close the launcher descriptor while the child retains its copy.
                lock.close()
                self.assertTrue(self.cycle.running())
                self.assertTrue(self.cycle.stop())
                self.assertTrue(self.cycle.stop_file.exists())
                child.communicate(timeout=5)
        self.assertFalse(self.cycle.running())

    def test_control_request_waits_for_lease_and_preserves_reason(self):
        reason = "Wait for the upstream JLL's release"
        identifier = self.cycle.queue(["pause", "17", "--reason", reason])
        self.master.operator.side_effect = LeaseBusy("busy")
        with patch("builtins.print"):
            self.assertFalse(self.cycle.apply_requests(self.master))
        self.assertEqual(len(list(self.cycle.inbox.glob("*.json"))), 1)
        self.master.operator.side_effect = None
        with patch("builtins.print"):
            self.assertTrue(self.cycle.apply_requests(self.master))
        args = self.master.operator.call_args.args[0]
        self.assertEqual((args.command, args.issue, args.reason), ("pause", 17, reason))
        self.assertEqual(self.master.operator.call_args.kwargs["request_id"], identifier)
        self.assertEqual(list(self.cycle.inbox.glob("*.json")), [])

    def test_rejects_operator_requests_for_another_factory_or_a_pr(self):
        self.cycle.queue(["link-follow-up", "17", "--follow-up", "18", "--reason", "deferred"])
        self.master.args.factory = "another-owner/YggdrasilFactory"
        with patch("builtins.print"):
            self.assertTrue(self.cycle.apply_requests(self.master))
        self.master.operator.assert_not_called()
        self.assertEqual(len(list(self.cycle.inbox.glob("*.failed"))), 1)
        self.master.args.factory = FACTORY
        github = GitHub(TARGET, FACTORY, TARGET)
        master = Master(github, Mock(), Mock(), self.master.args)
        master.data = {"jobs": {"17": {"phase": "decision", "split": {"original_head": fixtures.HEAD}}}}
        self.cycle.queue(["link-follow-up", "17", "--follow-up", "170", "--reason", "deferred"])
        with patch("builtins.print"), patch.object(master, "claim", return_value=True), patch.object(
            master, "release",
        ), patch.object(github, "issues", return_value=[fixtures.issue()]), patch.object(
            github, "request", return_value={
                "number": 170, "repository_url": f"https://api.github.com/repos/{TARGET}", "pull_request": {},
            },
        ):
            self.assertTrue(self.cycle.apply_requests(master))
        self.assertEqual(len(list(self.cycle.inbox.glob("*.failed"))), 2)

    def test_in_flight_step_finishes_before_queued_decision(self):
        events = []

        def tick():
            events.append("tick")
            self.cycle.queue(["activate", "17", "--reason", "Matched the shipped revision"])

        def operator(args, **_kwargs):
            events.append((args.command, args.reason))
            self.cycle.stop_file.touch()

        self.master.tick.side_effect = tick
        self.master.operator.side_effect = operator
        with patch("builtins.print"):
            self.cycle.serve(self.master)
        self.assertEqual(events, ["tick", ("activate", "Matched the shipped revision")])

    def test_durable_request_receipt_prevents_replaying_after_restart(self):
        github, store = Mock(), Mock()
        master = Master(github, store, Mock(), Namespace())
        master.data = {"jobs": {}}
        github.issues.return_value = [fixtures.issue()]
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

    def test_release_failure_does_not_report_an_applied_request_as_rejected(self):
        github, store = Mock(), Mock()
        master = Master(github, store, Mock(), self.master.args)
        master.data = {"jobs": {}}
        github.issues.return_value = [fixtures.issue()]
        identifier = self.cycle.queue(["pause", "17", "--reason", "Needs audit"])
        with patch.object(master, "claim", return_value=True), patch.object(
            master, "release", side_effect=[GitHubError("Cleanup denied", 403), None],
        ), patch("builtins.print"):
            self.assertFalse(self.cycle.apply_requests(master))
            self.assertEqual(len(list(self.cycle.inbox.glob("*.json"))), 1)
            self.assertTrue(self.cycle.apply_requests(master))
        job = master.data["jobs"]["17"]
        self.assertIn(identifier, job["operator_requests"])
        self.assertEqual(len(job["operator_notes"]), 1)
        self.assertEqual(list(self.cycle.inbox.glob("*.failed")), [])

    def test_chat_views_bound_report_and_omit_staged_recipe_contents(self):
        github, store = Mock(target=TARGET, factory=FACTORY, push=TARGET), Mock()
        master = Master(github, store, Mock(), Namespace())
        job = {"phase": "decision", "reason": "Needs audit", "pending": {
            "id": "reserved", "additions": {"build_tarballs.jl": "large contents"}, "deletions": [],
        }}
        store.load.return_value = {
            "version": 1, "target": TARGET, "push": TARGET, "cutoff": fixtures.CUTOFF,
            "bootstrapped": True, "jobs": {str(n): job for n in range(1, 21)},
        }
        github.issues.return_value = [fixtures.issue()]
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

    def test_cycle_start_records_metadata_and_forwards_run_args(self):
        with patch("console.check_access"), patch("console.subprocess.Popen", return_value=Mock(pid=4242)) as launch:
            self.assertTrue(self.cycle.start(["--interval", "120", "--merge-mode", "low-risk"]))
        cmd = launch.call_args.args[0]
        self.assertEqual(cmd[-4:], ["--interval", "120", "--merge-mode", "low-risk"])
        meta = json.loads(self.cycle.meta.read_text())
        self.assertEqual(meta["pid"], 4242)
        self.assertEqual(meta["args"], ["--interval", "120", "--merge-mode", "low-risk"])
        self.cycle.log.write_text("line1\nline2\nline3\n")
        with patch("builtins.print") as output:
            self.cycle.logs(2)
        self.assertEqual(output.call_args.args[0], "line2\nline3")
