from argparse import Namespace
from contextlib import closing
import hashlib
import io
import json
import socket
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import urllib.request

import test_master as fixtures
from master import FACTORY, TARGET, Master, new_job
from roles.runner import Devin, RoleError
from roles.worker import implement
from tools.upstream import (
    UpstreamError,
    _SafeRedirectHandler,
    buildkite_log_url,
    check_recipe_syntax,
    collect_failing_buildkite_logs,
    fetch_buildkite_log,
    fetch_sha256,
    parse_ls_remote_tags,
    strip_buildkite_log,
    validate_public_https_url,
)

BUILD = "L/lwbgt/build_tarballs.jl"


class _MockResponse:
    def __init__(self, payload, url):
        self._stream = io.BytesIO(payload)
        self._url = url

    def read(self, size=-1):
        return self._stream.read(size)

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class UpstreamTests(TestCase):
    def test_validate_public_https_url_blocks_ssrf_and_non_https(self):
        for bad in (
            "",
            "http://github.com/foo/bar.tar.gz",
            "https://user:pass@github.com/foo/bar.tar.gz",
            "https://localhost/payload.tar.gz",
            "https://service.internal/payload.tar.gz",
        ):
            with self.subTest(url=bad), self.assertRaises(UpstreamError):
                validate_public_https_url(bad, resolve=False)

        for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "172.16.0.5", "192.168.1.1", "::1"):
            fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]
            with self.subTest(ip=ip), patch("tools.upstream.socket.getaddrinfo", return_value=fake):
                with self.assertRaisesRegex(UpstreamError, "non-public"):
                    validate_public_https_url("https://example.com/archive.tar.gz")

        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with patch("tools.upstream.socket.getaddrinfo", return_value=public):
            self.assertEqual(
                validate_public_https_url("https://example.com/archive.tar.gz"),
                "https://example.com/archive.tar.gz",
            )

    def test_redirect_handler_blocks_non_public_targets(self):
        handler = _SafeRedirectHandler()
        req = urllib.request.Request("https://example.com/release.tar.gz")
        with self.assertRaises(UpstreamError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://example.com/insecure.tar.gz")
        fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]
        with patch("tools.upstream.socket.getaddrinfo", return_value=fake):
            with self.assertRaisesRegex(UpstreamError, "non-public"):
                handler.redirect_request(req, None, 302, "Found", {}, "https://metadata.example/latest")

    def test_fetch_sha256_computes_digest_and_enforces_size_limit(self):
        payload = b"hello-yggdrasil-tarball"
        expected = hashlib.sha256(payload).hexdigest()
        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        opener = Mock()
        opener.open.return_value = _MockResponse(payload, "https://cdn.example.com/v1.0.0.tar.gz")
        with patch("tools.upstream.socket.getaddrinfo", return_value=public):
            info = fetch_sha256("https://example.com/v1.0.0.tar.gz", opener=opener)
        self.assertEqual(info["sha256"], expected)
        self.assertEqual(info["bytes"], len(payload))

        opener.open.return_value = _MockResponse(payload, "https://cdn.example.com/v1.0.0.tar.gz")
        with patch("tools.upstream.socket.getaddrinfo", return_value=public):
            with self.assertRaisesRegex(UpstreamError, "byte limit"):
                fetch_sha256("https://example.com/v1.0.0.tar.gz", max_bytes=8, opener=opener)

    def run_worker_for_tags(self, original, **kwargs):
        github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        agent = Mock()
        agent.run.return_value = {"status": "DECISION", "reason": "Stop"}, {}
        fetched = []

        def tag_fetcher(url, *, limit):
            fetched.append(url)
            return [{"tag": "v0.2.6", "commit": "6a5d18375acd62ba778726df68cdc9dd3d09f285"}]

        with patch("roles.worker.recipe_files", return_value=original), patch(
            "roles.worker.trusted_guidance", return_value={},
        ):
            implement(
                github, agent, "swe-2-1-high", recipe="T/temporal_rs", base=fixtures.BASE,
                parent=fixtures.BASE, data={}, tag_fetcher=tag_fetcher, **kwargs,
            )
        return fetched, agent.run.call_args.args[2].get("upstream_tags")

    def test_new_recipe_prefetches_tags_from_the_triaged_upstream(self):
        upstream = "https://github.com/boa-dev/temporal"
        fetched, tags = self.run_worker_for_tags({}, upstream=upstream)
        self.assertEqual(fetched, [upstream])
        self.assertEqual(tags[upstream][0]["tag"], "v0.2.6")
        self.assertEqual(self.run_worker_for_tags({}), ([], None))

    def test_existing_recipe_sources_take_precedence_over_the_triaged_upstream(self):
        recipe = b'sources = [GitSource("https://github.com/org/real.git", "' + b"0" * 40 + b'")]\n'
        fetched, tags = self.run_worker_for_tags(
            {"T/temporal_rs/build_tarballs.jl": recipe}, upstream="https://github.com/other/repo",
        )
        self.assertEqual(fetched, ["https://github.com/org/real.git"])
        self.assertEqual(list(tags), ["https://github.com/org/real.git"])

    def test_parse_ls_remote_tags_prefers_peeled_commits(self):
        sha_tag_obj = "1" * 40
        sha_peeled = "2" * 40
        sha_light = "3" * 40
        output = (
            f"{sha_tag_obj}\trefs/tags/v1.2.0\n"
            f"{sha_peeled}\trefs/tags/v1.2.0^{{}}\n"
            f"{sha_light}\trefs/tags/v1.1.0\n"
        )
        rows = parse_ls_remote_tags(output)
        self.assertEqual(rows[0], {"tag": "v1.2.0", "commit": sha_peeled})
        self.assertEqual(rows[1], {"tag": "v1.1.0", "commit": sha_light})

    def test_check_recipe_syntax(self):
        ok_recipe = (
            'using BinaryBuilder\n'
            'name = "lwbgt"\n'
            'version = v"1.3.0"\n'
            'script = raw"echo (ignored"\n'
            '# comment [ignored\n'
            'build_tarballs(ARGS, name, version, sources, script, platforms, products, dependencies)\n'
        )
        self.assertEqual(check_recipe_syntax(ok_recipe, is_text=True), {"ok": True, "errors": []})
        bad_recipe = 'version = v"1.3.0"\nsha = "PENDING_SHA256_TARBALL"\nbuild_tarballs(ARGS\n'
        result = check_recipe_syntax(bad_recipe, is_text=True)
        self.assertFalse(result["ok"])
        self.assertTrue(any("PENDING_SHA256_TARBALL" in err for err in result["errors"]))
        self.assertTrue(any("Unclosed" in err for err in result["errors"]))

    def test_worker_resolves_sha256_placeholders_and_blocks_unresolved(self):
        github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        agent = Mock()
        original = {
            BUILD: (
                b'version = v"1.0.0"\n'
                b'sources = [\n'
                b'    ArchiveSource("https://github.com/org/lwbgt/releases/download/v$(version)/lwbgt.tar.gz", "'
                + b"0" * 64
                + b'"),\n]\n'
            )
        }

        def worker(_role, _model, _data, workspace, **_kwargs):
            path = workspace / BUILD
            text = path.read_text().replace('v"1.0.0"', 'v"1.1.0"').replace("0" * 64, "PENDING_SHA256_1")
            path.write_text(text)
            return {
                "status": "READY",
                "reason": "Updated archive version",
                "validation": "Master resolves SHA256",
                "resolve_sha256": [{
                    "url": "https://github.com/org/lwbgt/releases/download/v1.1.0/lwbgt.tar.gz",
                    "placeholder": "PENDING_SHA256_1",
                }],
            }, {"harness": "devin", "model": "swe-2-1-high", "session": "w1"}

        agent.run.side_effect = worker
        resolved_sha = "a" * 64
        with patch("roles.worker.recipe_files", return_value=original), patch(
            "roles.worker.trusted_guidance", return_value={"AGENTS.md": "Guide"},
        ):
            res, _id, additions, _del = implement(
                github, agent, "swe-2-1-high", recipe="L/lwbgt",
                base=fixtures.BASE, parent=fixtures.BASE, data={},
                sha256_fetcher=lambda _u: {"sha256": resolved_sha, "bytes": 100},
            )
        self.assertEqual(res["status"], "READY")
        self.assertIn(resolved_sha.encode(), additions[BUILD])
        self.assertNotIn(b"PENDING_SHA256_1", additions[BUILD])

        def worker_unreplaced(_role, _model, _data, workspace, **_kwargs):
            path = workspace / BUILD
            path.write_text(path.read_text().replace("0" * 64, "PENDING_SHA256_LEFTOVER"))
            return {"status": "READY", "reason": "Forgot", "validation": "None"}, {}

        agent.run.side_effect = worker_unreplaced
        with patch("roles.worker.recipe_files", return_value=original), patch(
            "roles.worker.trusted_guidance", return_value={"AGENTS.md": "Guide"},
        ):
            with self.assertRaisesRegex(RoleError, "unresolved SHA256 placeholder"):
                implement(
                    github, agent, "swe-2-1-high", recipe="L/lwbgt",
                    base=fixtures.BASE, parent=fixtures.BASE, data={},
                )

    def test_devin_identity_falls_back_to_sqlite_sessions_db(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            ws = root / "ws"
            ws.mkdir()
            db_dir = root / "xdg" / "devin" / "cli"
            db_dir.mkdir(parents=True)
            db_path = db_dir / "sessions.db"
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("CREATE TABLE sessions (id TEXT, working_directory TEXT, model TEXT, last_activity_at INTEGER)")
                conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", ("sess_older_1234", str(ws), "swe-2-1-high", 10))
                conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", ("sess_newer_5678", str(ws), "swe-2-1-high", 20))
                conn.commit()
            runtime = Devin(60)
            runtime.version = "devin 3000.16.11"
            runtime.env = {"XDG_DATA_HOME": str(root / "xdg"), "HOME": str(root)}
            with patch("roles.runner.subprocess.run", side_effect=OSError("no devin list")):
                ident = runtime.identity("swe-2-1-high", ws)
            self.assertEqual(ident["session"], "sess_newer_5678")

    def test_low_risk_automerge_executes_in_tick_only_with_counted_review(self):
        github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        store = Mock()
        agent = Mock()
        agent.available_models.return_value = {"fixture-reviewer-three"}
        args = Namespace(
            label_batch=25, daily_calls=10, strong_model=None,
            counted_review_model="fixture-reviewer-three", merge_mode="low-risk",
            include_closed_backfill=False,
        )
        master = Master(github, store, agent, args)
        evidence = {"provenance": "v1.1.0", "matrix": "1/1", "abi_products": "ok",
                    "jll_smoke": None, "audit_license": "MIT"}
        from review_levels import REGISTRY
        with patch.dict(REGISTRY["models"], {"fixture-reviewer-three": {"reviewer_level": 3}}):
            job = {
                **new_job(), "phase": "review", "pr": 170, "recipe": "L/lwbgt", "risk": "low", "flags": [],
                "owned_head": fixtures.HEAD, "branch": fixtures.BRANCH, "base_branch": "master",
                "writer_sessions": ["writer-session"],
            }
            master.data = {
                "version": 1, "target": TARGET, "push": TARGET, "cutoff": fixtures.CUTOFF,
                "bootstrapped": True, "labels_ready": True, "day": "", "calls": 0,
                "jobs": {"17": job},
            }
            live_pull = {**fixtures.pull(), "node_id": "PR_node_1", "title": "Update L/lwbgt recipe"}
            merged_pull = fixtures.pull(merged=True)
            github.issues.return_value = [fixtures.issue(labels=["factory: active"])]
            github.pull.side_effect = [live_pull, live_pull, live_pull, merged_pull]
            github.checks.return_value = {
                "buildkite/yggdrasil": ("success", ""),
                "buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu": ("success", ""),
            }
            github.request.return_value = [[]]
            github.issue_body.return_value = "Bump lwbgt"
            counted_ans = {
                "verdict": "MERGE", "criterion": "YL1", "flags": [], "reason": "Clean",
                "evidence": evidence, "followups": [], "head": fixtures.HEAD, "base": fixtures.BASE,
                "agent": {"harness": "devin", "model": "fixture-reviewer-three", "session": "counted-sess-1"},
            }
            job["review_history"] = [{
                "head": fixtures.HEAD, "base": fixtures.BASE, "verdict": "MERGE",
                "agent": {"model": "swe-2-1-high", "session": "advisory-sess-1"},
                "purpose": "findings", "reviewer_level": 2, "registry": REGISTRY["source_revision"],
                "followups": [],
            }]
            job["review"] = {
                "head": fixtures.HEAD, "base": fixtures.BASE, "verdict": "MERGE",
                "evidence": evidence, "criterion": "YL1",
            }
            job["recommendation"] = "NEEDS COUNTED REVIEW"
            with patch.object(master, "claim", return_value=True), \
                    patch.object(master, "release"), \
                    patch("master.review_input", return_value=({"head": fixtures.HEAD}, set())), \
                    patch("master.review", return_value=counted_ans):
                master.tick()
            github.mark_ready_for_review.assert_called_once_with("PR_node_1")
            github.squash_merge.assert_called_once()
            self.assertEqual(job["phase"], "merged")
            self.assertTrue(job["merged_by_factory"]["automerge"])
            self.assertEqual(job["publication"], {"state": "unverified"})

    def test_buildkite_log_url_strip_and_collect(self):
        good = "https://buildkite.com/julialang/yggdrasil/builds/36233#01a23cc9-ce0c-4496-a4fa-9cd4ed087cb3"
        self.assertEqual(
            buildkite_log_url(good),
            "https://buildkite.com/organizations/julialang/pipelines/yggdrasil/builds/36233/jobs/01a23cc9-ce0c-4496-a4fa-9cd4ed087cb3/log",
        )
        for bad in (
            "https://evil.example/julialang/yggdrasil/builds/36233#01a23cc9-ce0c-4496-a4fa-9cd4ed087cb3",
            "https://buildkite.com/julialang/yggdrasil/builds/36233",
            "http://buildkite.com/julialang/yggdrasil/builds/36233#01a23cc9-ce0c-4496-a4fa-9cd4ed087cb3",
        ):
            self.assertIsNone(buildkite_log_url(bad))

        raw = (
            '<time datetime="2026-12-03T16:43:45.32Z">2026-12-03T16:43:45.32Z</time>'
            '<span class="term-fg31">\x1b[31merror: undefined symbol &amp; foo\x1b[0m</span>\n\n'
        )
        self.assertEqual(strip_buildkite_log(raw), "error: undefined symbol & foo")

        opener = Mock()
        opener.open.return_value = _MockResponse(json.dumps({"output": raw}).encode(), buildkite_log_url(good))
        self.assertEqual(fetch_buildkite_log(good, opener=opener), "error: undefined symbol & foo")

        checks = {
            "buildkite/yggdrasil": ("failure", "https://buildkite.com/julialang/yggdrasil/builds/36233"),
            "buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu": ("failure", good),
            "buildkite/yggdrasil/build-lwbgt-aarch64-linux-gnu": ("success", good),
            "buildkite/yggdrasil/build-lwbgt-broken": ("error", "https://buildkite.com/julialang/yggdrasil/builds/999#aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
        }

        def fake_fetch(url):
            if "999" in url:
                raise UpstreamError("network down")
            return "compile failed"

        self.assertEqual(
            collect_failing_buildkite_logs(checks, fetcher=fake_fetch),
            {"buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu": "compile failed"},
        )
