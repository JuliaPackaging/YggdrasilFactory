import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest import TestCase, skipUnless
from unittest.mock import patch

from github import GitHub, GitHubError
from master import FACTORY, TARGET, check_access
from tools import gh_app_token

TOKEN = "ghs_" + "a" * 36


def decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class LoginTests(TestCase):
    def setUp(self):
        self.gh = GitHub(TARGET, FACTORY, TARGET)

    def test_user_login(self):
        with patch.dict(os.environ, {"YF_OPERATOR": ""}), \
                patch.object(self.gh, "request", return_value={"login": "maintainer"}):
            self.assertEqual(self.gh.login(), "maintainer")

    def test_app_token_falls_back_to_bot_login(self):
        with patch.dict(os.environ, {"YF_OPERATOR": ""}), \
                patch.object(self.gh, "request", side_effect=GitHubError("no", 403)), \
                patch.object(self.gh, "graphql", return_value={"viewer": {"login": "yggy-ai[bot]"}}):
            self.assertEqual(self.gh.login(), "yggy-ai[bot]")

    def test_other_failures_propagate(self):
        with patch.dict(os.environ, {"YF_OPERATOR": ""}), \
                patch.object(self.gh, "request", side_effect=GitHubError("no", 401)):
            with self.assertRaises(GitHubError):
                self.gh.login()

    def test_operator_override(self):
        with patch.object(self.gh, "request") as request:
            with patch.dict(os.environ, {"YF_OPERATOR": "@maintainer"}):
                self.assertEqual(self.gh.login(), "maintainer")
            with patch.dict(os.environ, {"YF_OPERATOR": "not a login"}):
                with self.assertRaises(ValueError):
                    self.gh.login()
        request.assert_not_called()


class TokenCommandTests(TestCase):
    def command(self, body):
        return f"{sys.executable} -c {json.dumps(body)}"

    def test_no_command_inherits_environment(self):
        self.assertIsNone(GitHub(TARGET, FACTORY, TARGET).env())

    def test_token_is_cached_then_refreshed(self):
        gh = GitHub(TARGET, FACTORY, TARGET, token_cmd=self.command(f"print('{TOKEN}')"))
        with patch("github.subprocess.run", wraps=subprocess.run) as run:
            self.assertEqual(gh.env()["GH_TOKEN"], TOKEN)
            self.assertEqual(gh.env()["GH_TOKEN"], TOKEN)
            self.assertEqual(run.call_count, 1)
            gh._token_at -= 3600
            gh.env()
            self.assertEqual(run.call_count, 2)

    def test_failure_does_not_leak_output(self):
        for body in (f"import sys; print('{TOKEN}'); sys.exit(3)", "print('not a token')"):
            gh = GitHub(TARGET, FACTORY, TARGET, token_cmd=self.command(body))
            with self.assertRaises(GitHubError) as caught:
                gh.env()
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertNotIn("not a token", str(caught.exception))


@skipUnless(shutil.which("openssl"), "openssl CLI not installed")
class AppTokenTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.key = Path(cls.dir.name) / "key.pem"
        cls.pub = Path(cls.dir.name) / "pub.pem"
        subprocess.run(["openssl", "genrsa", "-out", str(cls.key), "2048"], check=True, capture_output=True)
        subprocess.run(
            ["openssl", "rsa", "-in", str(cls.key), "-pubout", "-out", str(cls.pub)],
            check=True, capture_output=True,
        )
        cls.key.chmod(0o600)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def test_jwt_claims_and_signature(self):
        jwt = gh_app_token.app_jwt("12345", self.key, now=1_000_000)
        header, claims, signature = jwt.split(".")
        self.assertEqual(json.loads(decode(header)), {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(json.loads(decode(claims)), {"iat": 999_940, "exp": 1_000_540, "iss": "12345"})
        sig = Path(self.dir.name) / "sig"
        sig.write_bytes(decode(signature))
        verified = subprocess.run(
            ["openssl", "dgst", "-sha256", "-verify", str(self.pub), "-signature", str(sig)],
            input=f"{header}.{claims}".encode(), capture_output=True, check=False,
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)

    def test_installation_lookup_and_token(self):
        calls = []

        def fake(path, jwt, *, method="GET", body=None):
            calls.append((path, method, body))
            return {"id": 77} if method == "GET" else {"token": TOKEN}

        with patch.object(gh_app_token, "call", side_effect=fake):
            token = gh_app_token.installation_token(
                "12345", self.key, repo=TARGET, repositories=["Yggdrasil"],
            )
        self.assertEqual(token, TOKEN)
        self.assertEqual(calls, [
            (f"repos/{TARGET}/installation", "GET", None),
            ("app/installations/77/access_tokens", "POST", {"repositories": ["Yggdrasil"]}),
        ])

    def test_rejects_shared_or_missing_key(self):
        loose = Path(self.dir.name) / "loose.pem"
        loose.write_bytes(self.key.read_bytes())
        loose.chmod(0o644)
        for path in (loose, Path(self.dir.name) / "missing.pem"):
            with self.assertRaises(gh_app_token.TokenError):
                gh_app_token.installation_token("12345", path, installation="1")


class AccessTests(TestCase):
    NONE = {"admin": False, "maintain": False, "push": False, "triage": False, "pull": False}

    def setUp(self):
        self.gh = GitHub(TARGET, FACTORY, TARGET)

    def access(self, permissions, installed, *, apply=True):
        repo = {"has_issues": True, "visibility": "public", "permissions": permissions}
        with patch.object(self.gh, "repo", return_value=repo), \
                patch.object(self.gh, "installation_repos", return_value=installed) as lookup:
            return check_access(self.gh, apply=apply), lookup

    def test_user_write_access_skips_installation_lookup(self):
        access, lookup = self.access({**self.NONE, "push": True}, None)
        lookup.assert_not_called()
        self.assertNotIn("app_installed", access["target"])

    def test_user_without_write_access_is_refused(self):
        with self.assertRaises(ValueError):
            self.access(self.NONE, None)

    def test_app_installed_on_every_repo_may_apply(self):
        access, _ = self.access(self.NONE, {TARGET.lower(), FACTORY.lower()})
        self.assertTrue(access["target"]["app_installed"])
        self.assertTrue(access["factory"]["app_installed"])

    def test_app_missing_a_repo_is_refused(self):
        with self.assertRaises(ValueError):
            self.access(self.NONE, {TARGET.lower()})
        access, _ = self.access(self.NONE, {TARGET.lower()}, apply=False)
        self.assertFalse(access["factory"]["app_installed"])

    def test_installation_repos(self):
        pages = [{"repositories": [{"full_name": "JuliaPackaging/Yggdrasil"}]}]
        with patch.object(self.gh, "request", return_value=pages):
            self.assertEqual(self.gh.installation_repos(), {"juliapackaging/yggdrasil"})
        with patch.object(self.gh, "request", side_effect=GitHubError("no", 403)):
            self.assertIsNone(self.gh.installation_repos())
        with patch.object(self.gh, "request", side_effect=GitHubError("no", 500)):
            with self.assertRaises(GitHubError):
                self.gh.installation_repos()
