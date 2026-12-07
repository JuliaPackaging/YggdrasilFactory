#!/usr/bin/env python3
"""Mint a short-lived GitHub App installation token and print it on stdout.

Use it as the factory's token source so `master.py` re-mints before expiry:

    export YF_APP_ID=123456                      # App ID or client ID
    export YF_APP_PRIVATE_KEY_FILE=~/.config/yggy-ai/private-key.pem
    export YF_GH_TOKEN_CMD='python3 tools/gh_app_token.py'
    python3 master.py doctor

or for a one-off shell: `export GH_TOKEN="$(python3 tools/gh_app_token.py)"`.

Only the standard library and the `openssl` CLI are needed. The token is valid
for 60 minutes and covers one installation (one account's repositories).
"""
import argparse
import base64
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request

API = "https://api.github.com"
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
APP_ID = re.compile(r"[A-Za-z0-9._-]+")


class TokenError(RuntimeError):
    pass


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id, key_file, *, now=None):
    """RS256 JWT identifying the app itself; GitHub caps its lifetime at 10 minutes."""
    now = int(time.time() if now is None else now)
    # Backdate `iat` to tolerate clock drift between this host and GitHub.
    claims = {"iat": now - 60, "exp": now + 540, "iss": str(app_id)}
    signing_input = ".".join(
        b64url(json.dumps(part, separators=(",", ":")).encode())
        for part in ({"alg": "RS256", "typ": "JWT"}, claims)
    )
    try:
        signed = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(key_file), "-binary"],
            input=signing_input.encode(), capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise TokenError(f"Could not run openssl: {type(error).__name__}") from None
    if signed.returncode or not signed.stdout:
        raise TokenError("openssl could not sign with the private key")
    return f"{signing_input}.{b64url(signed.stdout)}"


def call(path, jwt, *, method="GET", body=None):
    request = urllib.request.Request(
        f"{API}/{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "yggdrasil-factory-token-helper",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise TokenError(f"GitHub {method} {path} failed (HTTP {error.code})") from None
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise TokenError(f"GitHub {method} {path} failed: {type(error).__name__}") from None


def check_key(key_file):
    path = Path(key_file).expanduser()
    try:
        mode = path.stat().st_mode
    except OSError:
        raise TokenError("The private key file does not exist or is unreadable") from None
    if not stat.S_ISREG(mode):
        raise TokenError("The private key path is not a regular file")
    if mode & 0o077:
        raise TokenError("The private key file is readable by other users; run chmod 600 on it")
    return path


def installation_token(app_id, key_file, *, installation=None, repo=None, repositories=None):
    jwt = app_jwt(app_id, check_key(key_file))
    if not installation:
        installation = call(f"repos/{repo}/installation", jwt)["id"]
    body = {"repositories": repositories} if repositories else None
    return call(f"app/installations/{int(installation)}/access_tokens", jwt, method="POST", body=body)["token"]


def main(argv=None):
    env = os.environ.get
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--app-id", default=env("YF_APP_ID"), help="App ID or client ID (YF_APP_ID)")
    parser.add_argument("--key", default=env("YF_APP_PRIVATE_KEY_FILE"),
                        help="App private key PEM file (YF_APP_PRIVATE_KEY_FILE)")
    parser.add_argument("--installation-id", default=env("YF_APP_INSTALLATION_ID"),
                        help="Installation ID (YF_APP_INSTALLATION_ID); default: look it up from --repo")
    parser.add_argument("--repo", default=env("YF_APP_REPO", "JuliaPackaging/Yggdrasil"),
                        help="owner/repo whose installation to use when no installation ID is given")
    parser.add_argument("--repositories", nargs="+", metavar="NAME",
                        help="Restrict the token to these repository names within the installation")
    args = parser.parse_args(argv)
    if not args.app_id or not APP_ID.fullmatch(args.app_id):
        parser.error("Set --app-id or YF_APP_ID")
    if not args.key:
        parser.error("Set --key or YF_APP_PRIVATE_KEY_FILE")
    if args.installation_id and not args.installation_id.isdigit():
        parser.error("The installation ID must be numeric")
    if not args.installation_id and not REPO.fullmatch(args.repo):
        parser.error("Expected --repo owner/repo")
    try:
        token = installation_token(
            args.app_id, args.key, installation=args.installation_id,
            repo=args.repo, repositories=args.repositories,
        )
    except (TokenError, KeyError, TypeError) as error:
        print(f"gh_app_token: {error if isinstance(error, TokenError) else 'unexpected GitHub response'}",
              file=sys.stderr)
        return 1
    print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
