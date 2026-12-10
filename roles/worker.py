"""Build the worker's bounded workspace and collect recipe files for publication."""
import base64
from difflib import unified_diff
from pathlib import Path
import re
import tempfile

from github import GitHub
from policy import MAINTAINER_ONLY, diff_flags, inside_recipe, source_origins
from roles.guidance import trusted_guidance
from roles.runner import RoleError
from tools.upstream import PENDING_PLACEHOLDER, UpstreamError, fetch_sha256, list_git_tags

MAX_FILES = 80
MAX_BYTES = 800_000


def payload(row):
    if row.get("type") != "file" or row.get("encoding") != "base64" or row.get("size", 0) > MAX_BYTES:
        raise RoleError("Expected a bounded regular file from GitHub")
    return base64.b64decode(row["content"])


def recipe_files(github, repo, ref, recipe):
    files = {}

    def visit(path):
        rows = github.contents(repo, path, ref)
        if rows is None and path == recipe:
            return
        if not isinstance(rows, list):
            raise RoleError("Expected a recipe directory")
        for row in rows:
            name = row["path"]
            if not inside_recipe(name, recipe):
                raise RoleError("Recipe contains an unsupported file path")
            if row["type"] == "dir":
                visit(name)
            elif row["type"] == "file":
                files[name] = payload(github.contents(repo, name, ref))
                if len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_BYTES:
                    raise RoleError("Recipe exceeds worker workspace limits")
            else:
                raise RoleError("Recipe contains a non-regular file")

    visit(recipe)
    return files


def editable(path, recipe):
    local = path[len(recipe) + 1:]
    return inside_recipe(path, recipe) and (
        local == "build_tarballs.jl" or local.startswith("bundled/")
    ) and not any(part in {"AGENTS.md", "CLAUDE.md", "REVIEW.md"} for part in Path(local).parts)


def proposed_files(workspace, recipe):
    result = {}
    recipe_dir = workspace / recipe
    if recipe_dir.is_symlink() or recipe_dir.parent.is_symlink():
        raise RoleError("Worker produced a symlink")
    for path in recipe_dir.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise RoleError("Worker produced a non-regular path")
        if path.is_file():
            name = path.relative_to(workspace).as_posix()
            if not inside_recipe(name, recipe) or path.stat().st_size > MAX_BYTES:
                raise RoleError("Worker produced an unsupported file")
            result[name] = path.read_bytes()
            if len(result) > MAX_FILES or sum(map(len, result.values())) > MAX_BYTES:
                raise RoleError("Worker exceeded recipe workspace limits")
    return result


def publication_factors(recipe, original, additions, deletions):
    diff, paths = [], []
    for path in sorted(set(additions) | set(deletions)):
        if not editable(path, recipe):
            raise RoleError("Publication includes a path outside the allowed recipe files")
        try:
            before = original.get(path, b"").decode()
            after = additions.get(path, b"").decode()
        except UnicodeDecodeError as error:
            raise RoleError("Binary recipe changes require a maintainer decision") from error
        if "\x00" in before or "\x00" in after:
            raise RoleError("Binary recipe changes require a maintainer decision")
        diff.extend(unified_diff(before.splitlines(), after.splitlines(), path, path, lineterm=""))
        paths.append({"filename": path, "status": "modified" if path in original else "added"})
    factors = diff_flags("\n".join(diff), paths, recipe)
    build = f"{recipe}/build_tarballs.jl"
    if build in original and build in additions:
        before = source_origins(original[build].decode().splitlines())
        after = source_origins(additions[build].decode().splitlines())
        if before != after:
            factors.add("provenance")
    if blocked := factors & MAINTAINER_ONLY:
        raise RoleError(f"Recipe changes need a maintainer decision for {', '.join(sorted(blocked))}")
    return factors


def _prefetch_upstream_tags(original, recipe, tag_fetcher, upstream=None):
    build = f"{recipe}/build_tarballs.jl"
    if tag_fetcher is None:
        return {}
    if build in original:
        try:
            text = original[build].decode("utf-8")
        except UnicodeDecodeError:
            return {}
        urls = list(dict.fromkeys(re.findall(r'\bGitSource\s*\(\s*"(https://[^"]+)"', text)))[:3]
    elif upstream:
        # A new recipe has no sources to read: use the repository triage identified.
        urls = [upstream]
    else:
        return {}
    tags_by_url = {}
    for url in urls:
        try:
            tags_by_url[url] = tag_fetcher(url, limit=15)
        except UpstreamError:
            continue
    return {url: rows for url, rows in tags_by_url.items() if rows}


def _resolve_sha256_placeholders(proposed, original, recipe, requests, sha256_fetcher):
    build = f"{recipe}/build_tarballs.jl"
    try:
        text = proposed[build].decode("utf-8")
    except UnicodeDecodeError as error:
        raise RoleError("The candidate recipe must be UTF-8") from error
    if requests is not None:
        if not isinstance(requests, list) or len(requests) > 4:
            raise RoleError("Invalid resolve_sha256 request list")
        allowed_origins = None
        if build in original:
            try:
                allowed_origins = source_origins(original[build].decode("utf-8").splitlines())
            except UnicodeDecodeError:
                allowed_origins = None
        for entry in requests:
            if not isinstance(entry, dict):
                raise RoleError("Invalid resolve_sha256 entry")
            url = entry.get("url")
            placeholder = entry.get("placeholder")
            if not isinstance(placeholder, str) or not PENDING_PLACEHOLDER.fullmatch(placeholder):
                raise RoleError("Invalid SHA256 placeholder name")
            if placeholder not in text:
                raise RoleError(f"Placeholder {placeholder} not found in build_tarballs.jl")
            if allowed_origins:
                requested_origins = source_origins([f'"{url}"'])
                if not requested_origins or (requested_origins - allowed_origins):
                    raise RoleError("Recipe changes need a maintainer decision for provenance")
            try:
                info = sha256_fetcher(url)
            except UpstreamError as error:
                raise RoleError(f"Failed to verify upstream archive SHA256: {error}") from error
            text = text.replace(placeholder, info["sha256"])
        proposed[build] = text.encode("utf-8")
    if PENDING_PLACEHOLDER.search(text):
        raise RoleError("Worker left an unresolved SHA256 placeholder")


def implement(github, agent, model, *, recipe, base, parent, data, tag_fetcher=None,
              sha256_fetcher=fetch_sha256, upstream=None):
    repo = github.target if base == parent else github.push
    original = recipe_files(github, repo, parent, recipe)
    payload_data = dict(data)
    if tag_fetcher is None and isinstance(github, GitHub):
        tag_fetcher = list_git_tags
    if not payload_data.get("upstream_tags"):
        tags = _prefetch_upstream_tags(original, recipe, tag_fetcher, upstream)
        if tags:
            payload_data["upstream_tags"] = tags
    with tempfile.TemporaryDirectory(prefix="yggdrasil-worker-") as scratch:
        workspace = Path(scratch)
        (workspace / recipe).mkdir(parents=True)
        for path, content in original.items():
            dest = workspace / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        for guide, text in trusted_guidance(github, base).items():
            dest = workspace / guide
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
        result, identity = agent.run("worker", model, payload_data, workspace, recipe=recipe)
        if result.get("status") != "READY":
            return result, identity, {}, []
        proposed = proposed_files(workspace, recipe)
    if f"{recipe}/build_tarballs.jl" not in proposed:
        raise RoleError("Worker must retain build_tarballs.jl")
    _resolve_sha256_placeholders(proposed, original, recipe, result.get("resolve_sha256"), sha256_fetcher)
    additions = {path: value for path, value in proposed.items() if original.get(path) != value}
    deletions = sorted(set(original) - set(proposed))
    if not (additions or deletions) or not all(editable(path, recipe) for path in [*additions, *deletions]):
        raise RoleError("Worker produced no publishable recipe changes")
    result["publication_factors"] = sorted(publication_factors(recipe, original, additions, deletions))
    return result, identity, additions, deletions
