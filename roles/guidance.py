"""Load bounded, canonical Yggdrasil instructions at the target base commit."""
import base64
from functools import lru_cache
import re

from github import OID
from roles.runner import RoleError

MAX_GUIDES = 48
MAX_GUIDANCE_BYTES = 160_000
GUIDE_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
SKILL_LINK = re.compile(r"\.agents/skills/[A-Za-z0-9][A-Za-z0-9._-]*/SKILL\.md")


def tree(github, oid, *, recursive=False):
    if not isinstance(oid, str) or not OID.fullmatch(oid):
        raise RoleError("Expected a complete Yggdrasil tree or commit SHA")
    suffix = "?recursive=1" if recursive else ""
    payload = github.request(f"repos/{github.target}/git/trees/{oid}{suffix}")
    if payload.get("truncated") or not isinstance(payload.get("tree"), list):
        raise RoleError("Yggdrasil returned an incomplete guidance tree")
    return payload["tree"]


def child_tree(rows, name):
    item = next((row for row in rows if row["path"] == name and row["type"] == "tree"), None)
    if not item:
        raise RoleError(f"Trusted Yggdrasil guidance is missing {name}")
    return item["sha"]


@lru_cache(maxsize=6)
def trusted_guidance(github, base):
    root = tree(github, base)
    agents = tree(github, child_tree(root, ".agents"))
    skills = tree(github, child_tree(agents, "skills"), recursive=True)
    root_docs = {"AGENTS.md", "CONTRIBUTING.md"}
    rows = {row["path"]: row for row in root if row["path"] in root_docs}
    if set(rows) != root_docs:
        raise RoleError("Trusted Yggdrasil guidance is missing a root guide")
    sources = {f".agents/skills/{row['path']}": row for row in skills
               if row["type"] != "tree" and row["path"].endswith(".md")}
    if not any(path.endswith("/SKILL.md") for path in sources):
        raise RoleError("Trusted Yggdrasil guidance contains no skill documents")
    rows.update(sources)
    if len(rows) > MAX_GUIDES:
        raise RoleError("Yggdrasil guidance exceeds the file limit")
    for path, row in rows.items():
        valid_path = all(GUIDE_SEGMENT.fullmatch(part) for part in path.removeprefix(".agents/skills/").split("/"))
        if (row["type"] != "blob" or row["mode"] != "100644" or not valid_path
                or not isinstance(row.get("sha"), str) or not OID.fullmatch(row["sha"])
                or type(row.get("size")) is not int or row["size"] < 0):
            raise RoleError("Yggdrasil guidance contains an unsupported Markdown file")
    if sum(row["size"] for row in rows.values()) > MAX_GUIDANCE_BYTES:
        raise RoleError("Yggdrasil guidance exceeds the byte limit")
    guides = {}
    for path, row in sorted(rows.items()):
        blob = github.request(f"repos/{github.target}/git/blobs/{row['sha']}")
        if blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str):
            raise RoleError("Yggdrasil guidance contains an unreadable Markdown file")
        try:
            value = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
            if len(value) != row["size"]:
                raise RoleError("Yggdrasil guidance has an incomplete Markdown file")
            guides[path] = value.decode("utf-8")
        except ValueError as error:
            raise RoleError("Yggdrasil guidance must be base64-encoded UTF-8 Markdown") from error
    missing = set(SKILL_LINK.findall(guides["AGENTS.md"])) - guides.keys()
    if missing:
        raise RoleError(f"Trusted Yggdrasil guidance is missing {', '.join(sorted(missing))}")
    return guides
