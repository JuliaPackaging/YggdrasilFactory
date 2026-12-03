from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import test_master as fixtures
from console import GOAL, chat_command
from master import FACTORY, TARGET, Master, arguments, new_job
from review_levels import REGISTRY
from roles.runner import (
    ClaudeRunner,
    CodexRunner,
    CustomRunner,
    Devin,
    GeminiRunner,
    OpenCodeRunner,
    RoleError,
    create_runner,
    detect_harness,
)


class RunnerTests(TestCase):
    def test_detect_harness_order_override_and_missing(self):
        with patch("roles.runner.shutil.which", side_effect=lambda name: "/usr/bin/" + name if name == "codex" else None):
            self.assertEqual(detect_harness("auto"), "codex")
            self.assertEqual(detect_harness(), "codex")
        self.assertEqual(detect_harness("gemini"), "gemini")
        self.assertEqual(detect_harness("auto", agent_cmd="my-cli --role {role}"), "custom")
        with patch("roles.runner.shutil.which", return_value=None):
            with self.assertRaisesRegex(RoleError, "No supported agent CLI"):
                detect_harness("auto")
        with self.assertRaisesRegex(RoleError, "Unsupported agent harness"):
            detect_harness("unknown-cli")

    def test_create_runner_returns_expected_adapter(self):
        self.assertIsInstance(create_runner("claude", 60), ClaudeRunner)
        self.assertIsInstance(create_runner("codex", 60), CodexRunner)
        self.assertIsInstance(create_runner("devin", 60), Devin)
        self.assertIsInstance(create_runner("opencode", 60), OpenCodeRunner)
        self.assertIsInstance(create_runner("gemini", 60), GeminiRunner)
        self.assertIsInstance(create_runner("auto", 60, agent_cmd="my-cli"), CustomRunner)

    def test_claude_runner_isolates_tools_and_extracts_session(self):
        runner = ClaudeRunner(60)
        payload = json.dumps({
            "result": 'Done\nYGGDRASIL_RESULT {"route":"WORK","difficulty":"easy","recipe":"L/lwbgt","flags":[],"reason":"Bump"}',
            "session_id": "claude-session-1234",
            "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 10}},
        })
        with TemporaryDirectory() as scratch, patch("roles.runner.subprocess.run") as run:
            run.side_effect = [
                Mock(returncode=0, stdout=payload, stderr=""),
                Mock(returncode=0, stdout="2.1.336 (Claude Code)\n", stderr=""),
            ]
            result, ident = runner.run("triage", None, {"issue": "1"}, Path(scratch))
        cmd = run.call_args_list[0].args[0]
        self.assertIn("--tools", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(result["recipe"], "L/lwbgt")
        self.assertEqual(ident["session"], "claude-session-1234")
        self.assertEqual(ident["model"], "claude-sonnet-5-5")

        with TemporaryDirectory() as scratch, patch("roles.runner.subprocess.run") as run:
            run.return_value = Mock(returncode=0, stdout=payload, stderr="")
            runner.version = "2.1.336 (Claude Code)"
            runner.run("worker", "claude-sonnet-5-5", {"issue": "1"}, Path(scratch), recipe="L/lwbgt")
        wcmd = run.call_args.args[0]
        self.assertEqual(wcmd[wcmd.index("--tools") + 1], "Read,Edit,Write,Glob,Grep,WebFetch")
        self.assertEqual(wcmd[wcmd.index("--permission-mode") + 1], "acceptEdits")
        self.assertNotIn("Bash", wcmd[wcmd.index("--tools") + 1])

    def test_codex_runner_uses_sandbox_and_reads_last_message_and_thread(self):
        runner = CodexRunner(60)
        runner.version = "codex-cli 0.172.0"

        def fake_run(cmd, **_kwargs):
            out_path = Path(cmd[cmd.index("-o") + 1])
            out_path.write_text('YGGDRASIL_RESULT {"status":"READY","reason":"Updated","validation":"Checked"}\n')
            events = "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "0194f000-1111-2222-3333-444455556666"}),
                json.dumps({"type": "turn.completed"}),
            ])
            return Mock(returncode=0, stdout=events, stderr="")

        with TemporaryDirectory() as scratch, patch("roles.runner.subprocess.run", side_effect=fake_run) as run:
            result, ident = runner.run("worker", "gpt-6.2-sol", {"issue": "1"}, Path(scratch), recipe="L/lwbgt")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-6.2-sol")
        self.assertEqual(result["status"], "READY")
        self.assertEqual(ident["session"], "0194f000-1111-2222-3333-444455556666")

        with TemporaryDirectory() as scratch, patch("roles.runner.subprocess.run", side_effect=fake_run) as run:
            runner.run("reviewer", None, {"issue": "1"}, Path(scratch))
        rcmd = run.call_args.args[0]
        self.assertEqual(rcmd[rcmd.index("--sandbox") + 1], "read-only")
        self.assertNotIn("-m", rcmd)

    def test_opencode_gemini_and_custom_runners(self):
        oc = OpenCodeRunner(60)
        oc.version = "opencode v2.0.27"
        oc_out = "\n".join([
            json.dumps({"sessionID": "ses_opencode_12345", "part": {"text": 'YGGDRASIL_RESULT {"route":"WORK","difficulty":"easy","recipe":"L/lwbgt","flags":[],"reason":"Ok"}'}}),
        ])
        with TemporaryDirectory() as scratch, patch("roles.runner.subprocess.run", return_value=Mock(returncode=0, stdout=oc_out)) as run:
            res, ident = oc.run("triage", "opencode/free", {"issue": "1"}, Path(scratch))
        self.assertEqual(res["recipe"], "L/lwbgt")
        self.assertEqual(ident["session"], "ses_opencode_12345")
        self.assertIn("--standalone", run.call_args.args[0])

        gem = GeminiRunner(60)
        gem.version = "0.53.0"
        gem_out = 'YGGDRASIL_RESULT {"status":"READY","reason":"Ok","validation":"Ok"}\n'
        with TemporaryDirectory() as scratch, patch("roles.runner.subprocess.run", return_value=Mock(returncode=0, stdout=gem_out)) as run:
            res, ident = gem.run("worker", None, {"issue": "1"}, Path(scratch), recipe="L/lwbgt")
        self.assertEqual(res["status"], "READY")
        self.assertEqual(run.call_args.args[0][run.call_args.args[0].index("--approval-mode") + 1], "auto_edit")

        custom = CustomRunner(60, "my-agent --role {role} --model {model} --cwd {workspace}")
        with TemporaryDirectory() as scratch, patch("roles.runner.subprocess.run", return_value=Mock(returncode=0, stdout=gem_out)) as run:
            res, ident = custom.run("triage", None, {"issue": "1"}, Path(scratch))
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "my-agent")
        self.assertNotIn("--model", cmd)
        self.assertEqual(ident["harness"], "my-agent")

    def test_chat_command_supports_all_clis(self):
        goal_text = GOAL.read_text()
        self.assertEqual(chat_command("codex", None)[-1], goal_text)
        self.assertEqual(chat_command("codex", "sess-123"), ["codex", "resume", "sess-123"])
        self.assertEqual(chat_command("opencode", None), ["opencode", "--prompt", goal_text])
        self.assertEqual(chat_command("gemini", None), ["gemini", "-i", goal_text])
        self.assertIn("--permission-mode", chat_command("claude", None))
        self.assertIn("--prompt-file", chat_command("devin", None))

    def test_master_counted_model_works_without_static_catalog_and_tick_command(self):
        github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        store = Mock()
        agent = ClaudeRunner(60)
        with patch.dict(REGISTRY["models"], {"fixture-reviewer-three": {"reviewer_level": 3}}):
            args = arguments(["--harness", "claude", "--counted-review-model", "fixture-reviewer-three", "tick"])
            master = Master(github, store, agent, args)
            status = {"author_verified": True, "attempts_by_model": {}, "required_count": 1, "minimum_level": 3}
            self.assertEqual(master.counted_model(status), "fixture-reviewer-three")
        self.assertIsNone(master.default_model())
        master.data = {
            "version": 1, "target": TARGET, "push": TARGET, "cutoff": fixtures.CUTOFF,
            "bootstrapped": True, "labels_ready": True, "day": "", "calls": 0, "jobs": {},
        }
        github.issues.return_value = []
        with patch.object(master, "claim", return_value=True), patch.object(master, "release"):
            summary = master.tick()
        self.assertEqual(summary, {"outstanding_labels": 0, "candidates": 0, "advanced": None})
