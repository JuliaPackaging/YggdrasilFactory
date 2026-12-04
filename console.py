"""Interactive factory head and local control of the durable cycle."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

from github import GitHubError
from master import OPERATOR_ACTIONS, OperatorRequestError, arguments, check_access, configured_master, now
from roles.runner import HARNESS_ORDER, MODEL, detect_harness

ROOT = Path(__file__).resolve().parent
GOAL = ROOT / "GOAL.md"


def chat_command(harness, resume):
    if harness == "auto":
        harness = detect_harness("auto")
    head_model = os.environ.get("YF_HEAD_MODEL") or os.environ.get("YF_MODEL")
    if harness == "claude":
        command = ["claude", "--permission-mode", "manual"]
        if resume:
            command += ["--resume", resume]
        else:
            command += ["--name", "YggdrasilFactory"]
            if head_model:
                command += ["--model", head_model]
        return command + [GOAL.read_text()]
    if harness == "codex":
        if resume:
            return ["codex", "resume", resume]
        command = ["codex"]
        if head_model:
            command += ["-m", head_model]
        return command + [GOAL.read_text()]
    if harness == "opencode":
        command = ["opencode"]
        if resume:
            command += ["-s", resume]
        return command + ["--prompt", GOAL.read_text()]
    if harness == "gemini":
        command = ["gemini"]
        if resume:
            command += ["--resume", resume]
        elif head_model:
            command += ["-m", head_model]
        return command + ["-i", GOAL.read_text()]
    command = ["devin", "--permission-mode", "normal"]
    if resume:
        command += ["--resume", resume]
    else:
        command += ["--model", head_model or MODEL]
    return command + ["--prompt-file", str(GOAL)]


def operator_arguments(argv):
    if not argv or not isinstance(argv[0], str) or argv[0] not in OPERATOR_ACTIONS:
        raise ValueError("Expected activate, pause, published, or link-follow-up")
    if not all(isinstance(part, str) for part in argv):
        raise ValueError("Invalid operator request arguments")
    try:
        return arguments(argv)
    except SystemExit as error:
        raise ValueError("Invalid operator request arguments") from error


def factory_scope(args):
    return [args.target, args.factory, args.push or args.target]


class Cycle:
    def __init__(self, path):
        self.path = path
        self.lock = path / "cycle.lock"
        self.stop_file = path / "stop"
        self.inbox = path / "requests"
        self.log = path / "cycle.log"
        self.meta = path / "cycle.meta.json"

    @contextmanager
    def claim(self):
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.lock.open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield None
            else:
                yield lock

    def running(self):
        if not self.lock.exists():
            return False
        with self.claim() as lock:
            return lock is None

    def start(self, run_args=()):
        with self.claim() as lock:
            if lock is None:
                raise RuntimeError("The managed cycle is already running")
            self.stop_file.unlink(missing_ok=True)
            args = arguments([*run_args, "run"])
            check_access(configured_master(args, require_agent=False).gh, apply=True, require_private=args.require_private_state)
            if self.stop_file.exists():
                return False
            with self.log.open("ab") as output:
                proc = subprocess.Popen(
                    [sys.executable, "-u", str(Path(__file__).resolve()), "_serve",
                     str(self.path), str(lock.fileno()), *run_args],
                    start_new_session=True, pass_fds=(lock.fileno(),),
                    stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                    cwd=ROOT,
                )
            if isinstance(getattr(proc, "pid", None), int):
                self.meta.write_text(json.dumps({
                    "pid": proc.pid, "started_at": now(), "args": list(run_args),
                }, indent=2))
            return True

    def stop(self):
        if not self.running():
            return False
        self.stop_file.touch()
        return True

    def queue(self, argv):
        args = operator_arguments(argv)
        self.inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
        request_id = uuid.uuid4().hex
        request = {"argv": argv, "scope": factory_scope(args), "id": request_id}
        with tempfile.NamedTemporaryFile(mode="w", dir=self.inbox, delete=False) as pending:
            json.dump(request, pending)
        name = f"{time.time_ns():020d}-{request_id}.json"
        os.replace(pending.name, self.inbox / name)
        return request_id

    def apply_requests(self, master):
        for path in sorted(self.inbox.glob("*.json")):
            if self.stop_file.exists():
                break
            try:
                request = json.loads(path.read_text())
                request_id = request["id"]
                if not isinstance(request_id, str) or path.stem.split("-", 1)[-1] != request_id:
                    raise ValueError("Invalid operator request ID")
                if request["scope"] != factory_scope(master.args):
                    raise ValueError("Operator request belongs to a different factory or push repository")
                args = operator_arguments(request["argv"])
            except (ValueError, KeyError, TypeError) as error:
                self.reject(path, error)
                continue
            try:
                master.operator(args, request_id=request_id)
            except OperatorRequestError as error:
                self.reject(path, error)
            except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as error:
                print(f"{now()} Waiting to apply {path.stem}. {error}", flush=True)
                return False
            else:
                path.unlink()
                print(f"{now()} Applied {args.command} to issue {args.issue} ({request_id})", flush=True)
        return True

    def reject(self, path, error):
        print(f"{now()} Rejected {path.stem}. {error}", flush=True)
        path.rename(path.with_suffix(".failed"))

    def serve(self, master):
        deadline = 0
        print(f"{now()} Managed cycle started", flush=True)
        while not self.stop_file.exists():
            if not self.apply_requests(master):
                time.sleep(10)
                continue
            if self.stop_file.exists():
                break
            if time.monotonic() >= deadline:
                try:
                    master.tick()
                except (GitHubError, subprocess.TimeoutExpired) as error:
                    print(f"{now()} Tick will retry. {error}", flush=True)
                else:
                    print(f"{now()} Tick finished", flush=True)
                deadline = time.monotonic() + master.args.interval
            else:
                time.sleep(min(2, max(0, deadline - time.monotonic())))
        print(f"{now()} Managed cycle stopped", flush=True)

    def status(self):
        running = self.running()
        payload = {
            "running": running, "stopping": running and self.stop_file.exists(),
            "pending_requests": len(list(self.inbox.glob("*.json"))),
            "failed_requests": len(list(self.inbox.glob("*.failed"))),
        }
        if running and self.meta.is_file():
            try:
                meta = json.loads(self.meta.read_text())
                if isinstance(meta, dict):
                    for key in ("pid", "started_at", "args"):
                        if key in meta:
                            payload[key] = meta[key]
            except ValueError:
                pass
        print(json.dumps(payload, indent=2))

    def logs(self, lines=30):
        if not self.log.exists():
            print("No managed cycle log")
            return
        with self.log.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 65536))
            print("\n".join(stream.read().decode(errors="replace").splitlines()[-lines:]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    chat = modes.add_parser("chat")
    chat.add_argument("harness", choices=("auto", *HARNESS_ORDER), nargs="?", default="auto")
    chat.add_argument("--resume")
    cycle = modes.add_parser("cycle")
    cycle.add_argument("action", choices=("start", "status", "stop", "logs", "queue"))
    cycle.add_argument("request", nargs=argparse.REMAINDER)
    serve = modes.add_parser("_serve", help=argparse.SUPPRESS)
    serve.add_argument("path", type=Path)
    serve.add_argument("lockfd", type=int)
    serve.add_argument("run_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.mode == "chat":
        if args.resume and args.resume.startswith("-"):
            parser.error("Provide a native session ID")
        resolved = detect_harness(args.harness) if args.harness == "auto" else args.harness
        command = chat_command(resolved, args.resume)
        os.environ.setdefault("YF_HARNESS", resolved)
        os.chdir(ROOT)
        os.execvp(command[0], command)
    if args.mode == "_serve":
        control = Cycle(args.path)
        with os.fdopen(args.lockfd, "ab"):
            control.serve(configured_master(arguments([*args.run_args, "run"])))
        return
    control = Cycle(ROOT / ".yggdrasil-runtime")
    if args.request and args.action not in {"queue", "start", "logs"}:
        parser.error("Only cycle queue, start, or logs accepts extra arguments")
    if args.action == "start":
        if control.start(args.request):
            print("Managed cycle launched. Use cycle status or cycle logs to check progress.")
        else:
            print("Managed cycle launch canceled.")
    elif args.action == "stop":
        print("Stop requested after the current step." if control.stop() else "The managed cycle is idle.")
    elif args.action == "status":
        control.status()
    elif args.action == "logs":
        count = 30
        if args.request:
            if len(args.request) != 1 or not args.request[0].isdigit() or int(args.request[0]) < 1:
                parser.error("Provide a positive integer line count for cycle logs")
            count = int(args.request[0])
        control.logs(count)
    elif args.action == "queue":
        print(f"Queued request {control.queue(args.request)}")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
