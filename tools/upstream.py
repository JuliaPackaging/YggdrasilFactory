#!/usr/bin/env python3
"""Safe, read-only upstream source verification helpers for YggdrasilFactory."""
import argparse
import hashlib
import html
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit

MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_BUILDKITE_LOG_BYTES = 4 * 1024 * 1024
PENDING_PLACEHOLDER = re.compile(r"\bPENDING_SHA256_[A-Za-z0-9_]+\b")
BUILDKITE_PATH = re.compile(r"^/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/builds/(\d+)$")
BUILDKITE_JOB = re.compile(r"^[A-Za-z0-9-]{8,64}$")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class UpstreamError(ValueError):
    pass


def _check_ip(raw_ip):
    ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified or not ip.is_global):
        raise UpstreamError(f"Refusing non-public upstream address {ip}")


def validate_public_https_url(url, *, resolve=True):
    if not isinstance(url, str) or not url.strip():
        raise UpstreamError("Expected a non-empty HTTPS URL")
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname:
        raise UpstreamError("Upstream URL must use https:// with a valid hostname")
    if parts.username is not None or parts.password is not None:
        raise UpstreamError("Upstream URL must not embed credentials")
    host = parts.hostname.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal")):
        raise UpstreamError(f"Refusing non-public upstream host {host}")
    if resolve:
        port = parts.port or 443
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as error:
            raise UpstreamError(f"Could not resolve upstream host {host}") from error
        if not infos:
            raise UpstreamError(f"No addresses resolved for upstream host {host}")
        for info in infos:
            _check_ip(info[4][0])
    return parts.geturl()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        validate_public_https_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def fetch_sha256(url, *, max_bytes=MAX_ARCHIVE_BYTES, timeout=60, opener=None):
    safe_url = validate_public_https_url(url)
    client = opener or urllib.request.build_opener(_SafeRedirectHandler())
    request = urllib.request.Request(safe_url, headers={"User-Agent": "YggdrasilFactory/1.0"})
    digest = hashlib.sha256()
    total = 0
    try:
        with client.open(request, timeout=timeout) as response:
            final_url = response.geturl()
            validate_public_https_url(final_url, resolve=opener is None)
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise UpstreamError(f"Upstream archive exceeds {max_bytes} byte limit")
                digest.update(chunk)
    except UpstreamError:
        raise
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise UpstreamError(f"Failed to fetch upstream archive: {error}") from error
    return {"url": safe_url, "final_url": final_url, "sha256": digest.hexdigest(), "bytes": total}


def _tag_sort_key(tag):
    parts = [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", tag)]
    return (0, parts)


def parse_ls_remote_tags(output, *, limit=30):
    tags = {}
    for line in output.splitlines():
        if "\t" not in line:
            continue
        sha, ref = line.split("\t", 1)
        sha = sha.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or not ref.startswith("refs/tags/"):
            continue
        name = ref[len("refs/tags/"):]
        if name.endswith("^{}"):
            tags[name[:-3]] = sha
        else:
            tags.setdefault(name, sha)
    ordered = sorted(tags.items(), key=lambda item: item[0], reverse=True)
    try:
        ordered = sorted(tags.items(), key=lambda item: _tag_sort_key(item[0]), reverse=True)
    except TypeError:
        pass
    return [{"tag": tag, "commit": sha} for tag, sha in ordered[:limit]]


def list_git_tags(url, *, limit=30, timeout=30):
    safe_url = validate_public_https_url(url)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            ["git", "ls-remote", "--tags", safe_url],
            capture_output=True, text=True, timeout=timeout, check=True, env=env,
        )
    except (subprocess.SubprocessError, OSError) as error:
        raise UpstreamError(f"Failed to list git tags for {safe_url}") from error
    return parse_ls_remote_tags(proc.stdout, limit=limit)


def check_recipe_syntax(source, *, is_text=False):
    errors = []
    if is_text:
        text = source
    else:
        try:
            text = Path(source).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            return {"ok": False, "errors": [f"Unreadable UTF-8 recipe: {error}"]}
    if not text.strip():
        errors.append("Recipe file is empty")
    if "build_tarballs(" not in text:
        errors.append("Missing build_tarballs(...) call")
    placeholders = sorted(set(PENDING_PLACEHOLDER.findall(text)))
    if placeholders:
        errors.append(f"Unresolved SHA256 placeholder(s): {', '.join(placeholders)}")

    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = {value: key for key, value in pairs.items()}
    stack = []
    i, n = 0, len(text)
    in_string = None
    in_comment = False
    while i < n:
        ch = text[i]
        if in_comment:
            if ch == "\n":
                in_comment = False
            i += 1
            continue
        if in_string is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if in_string == '"""' and text.startswith('"""', i):
                in_string = None
                i += 3
                continue
            if in_string == '"' and ch == '"':
                in_string = None
            i += 1
            continue
        if ch == "#":
            in_comment = True
            i += 1
            continue
        if text.startswith('"""', i):
            in_string = '"""'
            i += 3
            continue
        if ch == '"':
            in_string = '"'
            i += 1
            continue
        if ch in pairs:
            stack.append(ch)
        elif ch in closing:
            if not stack or stack[-1] != closing[ch]:
                errors.append(f"Unmatched closing delimiter '{ch}'")
                break
            stack.pop()
        i += 1
    if in_string is not None:
        errors.append("Unterminated string literal")
    if stack:
        errors.append(f"Unclosed delimiter(s): {' '.join(stack)}")
    return {"ok": not errors, "errors": errors}


def buildkite_log_url(target_url):
    if not isinstance(target_url, str) or not target_url.strip():
        return None
    parts = urlsplit(target_url.strip())
    if parts.scheme != "https" or (parts.hostname or "").lower() != "buildkite.com":
        return None
    if not parts.fragment or not BUILDKITE_JOB.fullmatch(parts.fragment):
        return None
    match = BUILDKITE_PATH.fullmatch(parts.path)
    if not match:
        return None
    org, pipeline, build_num = match.groups()
    return (
        f"https://buildkite.com/organizations/{org}/pipelines/{pipeline}"
        f"/builds/{build_num}/jobs/{parts.fragment}/log"
    )


def strip_buildkite_log(raw_output, *, max_lines=120, max_chars=8000):
    if not isinstance(raw_output, str):
        return ""
    cleaned = re.sub(r"<time\b[^>]*>.*?</time>", "", raw_output)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = ANSI.sub("", cleaned).replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in cleaned.splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    tail = "\n".join(lines[-max_lines:])
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def fetch_buildkite_log(
    target_url,
    *,
    timeout=20,
    max_bytes=MAX_BUILDKITE_LOG_BYTES,
    max_lines=120,
    max_chars=8000,
    opener=None,
):
    log_url = buildkite_log_url(target_url)
    if not log_url:
        raise UpstreamError("Expected a Buildkite job URL with #<job-id>")
    safe_url = validate_public_https_url(log_url, resolve=opener is None)
    client = opener or urllib.request.build_opener(_SafeRedirectHandler())
    request = urllib.request.Request(
        safe_url,
        headers={"User-Agent": "YggdrasilFactory/1.0", "Accept": "application/json"},
    )
    chunks = []
    total = 0
    try:
        with client.open(request, timeout=timeout) as response:
            final_url = response.geturl()
            validate_public_https_url(final_url, resolve=opener is None)
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise UpstreamError(f"Buildkite log exceeds {max_bytes} byte limit")
                chunks.append(chunk)
    except UpstreamError:
        raise
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise UpstreamError(f"Failed to fetch Buildkite log: {error}") from error
    try:
        payload = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
    except ValueError as error:
        raise UpstreamError(f"Invalid Buildkite log JSON: {error}") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("output"), str):
        raise UpstreamError("Buildkite log response missing output text")
    return strip_buildkite_log(payload["output"], max_lines=max_lines, max_chars=max_chars)


def collect_failing_buildkite_logs(checks, *, limit=3, fetcher=fetch_buildkite_log):
    if not isinstance(checks, dict) or limit < 1:
        return {}
    bad_states = {"failure", "error", "timed_out"}
    candidates = []
    for context, pair in sorted(checks.items()):
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            continue
        state, url = pair[0], pair[1]
        if state in bad_states and buildkite_log_url(url):
            priority = 0 if context.startswith("buildkite/yggdrasil/build-") else 1
            candidates.append((priority, context, url))
    candidates.sort()
    logs = {}
    for _priority, context, url in candidates[:limit]:
        try:
            text = fetcher(url)
        except UpstreamError:
            continue
        if text:
            logs[context] = text
    return logs


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sha = sub.add_parser("sha256")
    sha.add_argument("url")
    tags = sub.add_parser("tags")
    tags.add_argument("url")
    tags.add_argument("--limit", type=int, default=30)
    chk = sub.add_parser("check")
    chk.add_argument("path")
    args = parser.parse_args(argv)
    if args.command == "sha256":
        print(json.dumps(fetch_sha256(args.url), indent=2))
    elif args.command == "tags":
        print(json.dumps(list_git_tags(args.url, limit=args.limit), indent=2))
    elif args.command == "check":
        result = check_recipe_syntax(args.path)
        print(json.dumps(result, indent=2))
        if not result["ok"]:
            raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except UpstreamError as error:
        raise SystemExit(str(error))
