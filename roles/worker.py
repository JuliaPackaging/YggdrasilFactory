"""Build the worker's bounded workspace and collect recipe files for publication."""
import base64
from difflib import unified_diff
from pathlib import Path
import tempfile

from policy import MAINTAINER_ONLY, diff_flags, inside_recipe, source_origins
from roles.guidance import trusted_guidance
from roles.runner import RoleError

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


def implement(github, agent, model, *, recipe, base, parent, data):
    repo = github.target if base == parent else github.push
    original = recipe_files(github, repo, parent, recipe)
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
        result, identity = agent.run("worker", model, data, workspace, recipe=recipe)
        if result.get("status") != "READY":
            return result, identity, {}, []
        proposed = proposed_files(workspace, recipe)
    if f"{recipe}/build_tarballs.jl" not in proposed:
        raise RoleError("Worker must retain build_tarballs.jl")
    additions = {path: value for path, value in proposed.items() if original.get(path) != value}
    deletions = sorted(set(original) - set(proposed))
    if not (additions or deletions) or not all(editable(path, recipe) for path in [*additions, *deletions]):
        raise RoleError("Worker produced no publishable recipe changes")
    result["publication_factors"] = sorted(publication_factors(recipe, original, additions, deletions))
    return result, identity, additions, deletions
