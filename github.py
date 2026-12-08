"""GitHub transport and repository-backed state."""
import base64
import io
import json
import os
import re
import shlex
import subprocess
import time
import zipfile
from urllib.parse import quote

REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
ARTIFACT_LIMIT = 1024 * 1024
OID = re.compile(r"[0-9a-f]{40}")
ACTIVE = "factory: active"
INACTIVE = "factory: inactive"
STATE_BRANCH = "factory-state"
STATE_FILE = "factory-state.json"
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?")
TOKEN = re.compile(r"[A-Za-z0-9_.-]{20,}")
# GitHub App installation tokens last 60 minutes; re-mint well before that.
TOKEN_TTL = 40 * 60
PUBLIC_STATE_FORBIDDEN = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "GitHub token"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*"), "Bearer credential"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "private key"),
    (re.compile(r"(?:^|[\s\"'(=:])/(?:Users|home)/[A-Za-z0-9._-]+(?:/|$|[\s\"',;)])"), "local home path"),
)


def assert_public_safe(data):
    encoded = json.dumps(data, sort_keys=True)
    for pattern, label in PUBLIC_STATE_FORBIDDEN:
        if pattern.search(encoded):
            raise GitHubError(f"Refusing to write {label} into public factory state")


class GitHubError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class GitHub:
    def __init__(self, target, factory, push, *, token_cmd=None):
        for repo in (target, factory, push):
            if not REPO.fullmatch(repo):
                raise ValueError(f"Expected owner/repo, got {repo}")
        self.target, self.factory, self.push = target, factory, push
        self.token_cmd = shlex.split(token_cmd) if token_cmd else None
        self._token, self._token_at = None, 0.0

    def env(self):
        """Environment for `gh`: inherited, or with a fresh token from `token_cmd`."""
        if not self.token_cmd:
            return None
        if self._token is None or time.monotonic() - self._token_at > TOKEN_TTL:
            try:
                result = subprocess.run(
                    self.token_cmd, text=True, capture_output=True, timeout=60, check=False,
                )
            except (OSError, subprocess.SubprocessError) as error:
                raise GitHubError(f"GitHub token command failed: {type(error).__name__}") from None
            token = result.stdout.strip()
            # Never echo the command's output: it may contain the credential.
            if result.returncode or not TOKEN.fullmatch(token):
                raise GitHubError(f"GitHub token command failed (exit {result.returncode})")
            self._token, self._token_at = token, time.monotonic()
        return {**os.environ, "GH_TOKEN": self._token}

    def request(self, path, *, method="GET", body=None, pages=False, accept=None):
        args = ["gh", "api", "--hostname", "github.com", "--method", method, path]
        if pages:
            args += ["--paginate", "--slurp"]
        if accept:
            args += ["-H", f"Accept: {accept}"]
        if body is not None:
            args += ["--input", "-"]
        result = subprocess.run(
            args, input=json.dumps(body) if body is not None else "", text=True,
            capture_output=True, timeout=90, check=False, env=self.env(),
        )
        if result.returncode:
            if path == "graphql" and result.stdout.strip():
                return json.loads(result.stdout)
            status = re.search(r"HTTP (\d{3})", result.stderr)
            code = 429 if "rate limit" in result.stderr.lower() else int(status[1]) if status else None
            # API errors can include arbitrary repo text. Keep the durable log short.
            raise GitHubError(
                f"GitHub {method} {path.split('?')[0]} failed"
                + (f" (HTTP {status[1]})" if status else ""),
                code,
            )
        if accept:
            return result.stdout
        return json.loads(result.stdout) if result.stdout.strip() else None

    def get_optional(self, path):
        try:
            return self.request(path)
        except GitHubError as error:
            if error.status != 404:
                raise
            return None

    def graphql(self, query, variables=None):
        result = self.request(
            "graphql", method="POST",
            body={"query": query, "variables": variables or {}},
        )
        if result.get("errors") or not result.get("data"):
            errors = {item.get("type") for item in result.get("errors", [])}
            status = None
            for kind, code in (
                ("RATE_LIMITED", 429), ("FORBIDDEN", 403), ("NOT_FOUND", 404),
                ("UNPROCESSABLE", 422), ("INSUFFICIENT_SCOPES", 403),
            ):
                if kind in errors:
                    status = code
                    break
            raise GitHubError("GitHub GraphQL request failed", status)
        return result["data"]

    def login(self):
        """Who the factory acts as: YF_OPERATOR, the gh user, or the GitHub App bot."""
        override = os.environ.get("YF_OPERATOR", "").strip().lstrip("@")
        if override:
            if not LOGIN.fullmatch(override):
                raise ValueError("YF_OPERATOR must be a GitHub login")
            return override
        try:
            return self.request("user")["login"]
        except GitHubError as error:
            # App installation tokens cannot read /user; GraphQL reports the bot instead.
            if error.status != 403:
                raise
        return self.graphql("query { viewer { login } }")["viewer"]["login"]

    def repo(self, repo):
        return self.request(f"repos/{repo}")

    def installation_repos(self):
        """Repositories a GitHub App installation token covers; None for a user token."""
        try:
            pages = self.request("installation/repositories?per_page=100", pages=True)
        except GitHubError as error:
            # Only installation tokens may call this endpoint.
            if error.status not in {401, 403, 404}:
                raise
            return None
        return {row["full_name"].lower() for page in pages for row in page["repositories"]}

    def branch(self, repo, branch):
        ref = self.get_optional(f"repos/{repo}/git/ref/heads/{quote(branch, safe='/')}")
        return ref["object"]["sha"] if ref else None

    def create_branch(self, repo, branch, at):
        self.request(f"repos/{repo}/git/refs", method="POST", body={
            "ref": f"refs/heads/{branch}", "sha": at,
        })

    def issues(self, *, states=None):
        owner, repo = self.target.split("/")
        if states is None:
            query = """
                query($owner: String!, $repo: String!, $endCursor: String) {
                  repository(owner: $owner, name: $repo) {
                    issues(first: 100, after: $endCursor,
                           orderBy: {field: CREATED_AT, direction: ASC}) {
                      pageInfo { hasNextPage endCursor }
                      nodes { number url title createdAt state labels(first: 100) { nodes { name } } }
                    }
                  }
                }
            """
            base_vars = {"owner": owner, "repo": repo}
        else:
            state_list = [states] if isinstance(states, str) else list(states)
            query = """
                query($owner: String!, $repo: String!, $states: [IssueState!], $endCursor: String) {
                  repository(owner: $owner, name: $repo) {
                    issues(first: 100, after: $endCursor, states: $states,
                           orderBy: {field: CREATED_AT, direction: ASC}) {
                      pageInfo { hasNextPage endCursor }
                      nodes { number url title createdAt state labels(first: 100) { nodes { name } } }
                    }
                  }
                }
            """
            base_vars = {"owner": owner, "repo": repo, "states": state_list}
        issues, cursor = [], None
        while True:
            data = self.graphql(query, {**base_vars, "endCursor": cursor})
            page = data["repository"]["issues"]
            issues.extend(page["nodes"])
            if not page["pageInfo"]["hasNextPage"]:
                return issues
            cursor = page["pageInfo"]["endCursor"]

    def open_issues(self):
        return self.issues(states="OPEN")

    def issue(self, number):
        row = self.request(f"repos/{self.target}/issues/{number}")
        expected = f"https://api.github.com/repos/{self.target}"
        if ("pull_request" in row or row.get("number") != number
                or row.get("repository_url", "").casefold() != expected.casefold()):
            raise GitHubError("Expected a Yggdrasil issue", 404)
        return row

    def issue_body(self, number):
        return self.issue(number).get("body") or ""

    def issue_comments(self, number, *, limit=15, max_chars=8000):
        rows = self.request(f"repos/{self.target}/issues/{number}/comments?per_page=100") or []
        comments = []
        used = 0
        for row in rows[-limit:]:
            body = (row.get("body") or "").strip()[:1500]
            if not body:
                continue
            if used + len(body) > max_chars and comments:
                break
            comments.append({
                "author": (row.get("user") or {}).get("login") or "unknown",
                "created_at": row.get("created_at") or "",
                "body": body,
            })
            used += len(body)
        return comments

    def pull_review_comments(self, number, *, limit=20, max_chars=8000):
        items = []
        used = 0
        reviews = self.request(f"repos/{self.target}/pulls/{number}/reviews?per_page=100") or []
        for row in reviews[-limit:]:
            body = (row.get("body") or "").strip()[:1500]
            if not body:
                continue
            items.append({
                "kind": "review",
                "author": (row.get("user") or {}).get("login") or "unknown",
                "state": row.get("state") or "",
                "body": body,
            })
        inline = self.request(f"repos/{self.target}/pulls/{number}/comments?per_page=100") or []
        for row in inline[-limit:]:
            body = (row.get("body") or "").strip()[:1500]
            if not body:
                continue
            items.append({
                "kind": "inline",
                "author": (row.get("user") or {}).get("login") or "unknown",
                "path": row.get("path") or "",
                "line": row.get("line") or row.get("original_line"),
                "body": body,
            })
        bounded = []
        for item in items[-limit:]:
            used += len(item["body"])
            if used > max_chars and bounded:
                break
            bounded.append(item)
        return bounded

    def ensure_labels(self):
        for name, color, description in (
            (ACTIVE, "0e8a16", "Enrolled in the YggdrasilFactory cycle"),
            (INACTIVE, "d4c5f9", "Outside the YggdrasilFactory cycle"),
        ):
            if self.get_optional(f"repos/{self.target}/labels/{quote(name, safe='')}"):
                continue
            self.request(f"repos/{self.target}/labels", method="POST", body={
                "name": name, "color": color, "description": description,
            })

    def set_label(self, number, active, labels):
        desired, other = (ACTIVE, INACTIVE) if active else (INACTIVE, ACTIVE)
        path = f"repos/{self.target}/issues/{number}/labels"
        if desired not in labels:
            self.request(path, method="POST", body={"labels": [desired]})
            time.sleep(0.3)
        if other in labels:
            try:
                self.request(f"{path}/{quote(other, safe='')}", method="DELETE")
            except GitHubError as error:
                if error.status != 404:
                    raise
            time.sleep(0.3)

    def contents(self, repo, path, ref):
        return self.get_optional(f"repos/{repo}/contents/{quote(path, safe='/')}?ref={quote(ref, safe='')}")

    def commit_files(self, branch, parent, headline, body, additions, deletions):
        changes = {
            "additions": [
                {"path": path, "contents": base64.b64encode(data).decode()}
                for path, data in sorted(additions.items())
            ],
            "deletions": [{"path": path} for path in sorted(deletions)],
        }
        result = self.graphql("""
            mutation($input: CreateCommitOnBranchInput!) {
              createCommitOnBranch(input: $input) { commit { oid url } }
            }
        """, {"input": {
            "branch": {"repositoryNameWithOwner": self.push, "branchName": branch},
            "expectedHeadOid": parent,
            "message": {"headline": headline, "body": body},
            "fileChanges": changes,
        }})
        return result["createCommitOnBranch"]["commit"]["oid"]

    def dispatch_workflow(self, workflow, ref, inputs):
        """Start a `workflow_dispatch` run of a workflow of the target repository."""
        self.request(
            f"repos/{self.target}/actions/workflows/{quote(workflow, safe='')}/dispatches",
            method="POST", body={"ref": ref, "inputs": inputs},
        )

    def workflow_runs(self, workflow, since):
        """Dispatched runs of a workflow of the target repository created at or after `since`."""
        rows = self.request(
            f"repos/{self.target}/actions/workflows/{quote(workflow, safe='')}/runs"
            f"?event=workflow_dispatch&per_page=50&created={quote('>=' + since, safe='')}"
        ) or {}
        return [
            {
                "id": row["id"], "title": row.get("display_title") or "", "status": row.get("status"),
                "conclusion": row.get("conclusion"), "url": row.get("html_url") or "",
            }
            for row in rows.get("workflow_runs", [])
        ]

    def run_artifact(self, run_id, name, member, *, max_bytes=ARTIFACT_LIMIT):
        """One small file from a workflow run's artifact, as bytes, or None if there is none."""
        rows = self.request(f"repos/{self.target}/actions/runs/{int(run_id)}/artifacts?per_page=100") or {}
        artifact = next((row for row in rows.get("artifacts", []) if row.get("name") == name), None)
        if artifact is None or artifact.get("expired") or artifact.get("size_in_bytes", 0) > max_bytes:
            return None
        result = subprocess.run(
            ["gh", "api", "--hostname", "github.com",
             f"repos/{self.target}/actions/artifacts/{int(artifact['id'])}/zip"],
            capture_output=True, timeout=90, check=False, env=self.env(),
        )
        if result.returncode or len(result.stdout) > max_bytes:
            raise GitHubError("GitHub artifact download failed")
        try:
            with zipfile.ZipFile(io.BytesIO(result.stdout)) as archive:
                info = archive.getinfo(member)
                if info.file_size > max_bytes:
                    return None
                return archive.read(info)
        except (KeyError, zipfile.BadZipFile):
            return None

    def compare(self, repo, base, head):
        """How `head` differs from `base`: the commits between them and the files they change."""
        row = self.request(f"repos/{repo}/compare/{quote(base, safe='')}...{quote(head, safe='')}")
        return {
            "status": row.get("status"),
            "commits": [
                {"sha": item["sha"], "parents": [parent["sha"] for parent in item.get("parents", [])]}
                for item in row.get("commits", [])
            ],
            "files": [{"filename": item["filename"], "status": item["status"]} for item in row.get("files", [])],
        }

    def commit_info(self, repo, oid):
        return self.request(f"repos/{repo}/git/commits/{oid}")

    def pull(self, number):
        return self.request(f"repos/{self.target}/pulls/{number}")

    def owned_pulls(self, branch):
        owner = self.push.split("/")[0]
        path = f"repos/{self.target}/pulls?state=all&head={quote(owner + ':' + branch, safe='')}&per_page=100"
        return [row for page in self.request(path, pages=True) for row in page]

    def draft(self, branch, base, title, body):
        head = branch if self.push == self.target else f"{self.push.split('/')[0]}:{branch}"
        payload = {"head": head, "base": base, "title": title, "body": body, "draft": True}
        if self.push != self.target:
            payload["head_repo"] = self.push.split("/")[1]
        return self.request(f"repos/{self.target}/pulls", method="POST", body=payload)

    def update_pull_body(self, number, body):
        return self.request(f"repos/{self.target}/pulls/{number}", method="PATCH", body={"body": body})

    def mark_ready_for_review(self, node_id):
        return self.graphql("""
            mutation($id: ID!) {
              markPullRequestReadyForReview(input: {pullRequestId: $id}) {
                pullRequest { id isDraft }
              }
            }
        """, {"id": node_id})

    def squash_merge(self, number, head_sha, commit_title, commit_message):
        return self.request(
            f"repos/{self.target}/pulls/{number}/merge",
            method="PUT",
            body={
                "merge_method": "squash",
                "sha": head_sha,
                "commit_title": commit_title,
                "commit_message": commit_message,
            },
        )

    def pull_files(self, number):
        path = f"repos/{self.target}/pulls/{number}/files?per_page=100"
        return [row for page in self.request(path, pages=True) for row in page]

    def pull_diff(self, number):
        return self.request(f"repos/{self.target}/pulls/{number}", accept="application/vnd.github.diff")

    def checks(self, head):
        status = {}
        root = f"repos/{self.target}/commits/{head}"
        for page in self.request(f"{root}/statuses?per_page=100", pages=True):
            for row in page:
                status.setdefault(row["context"], (row["state"], row.get("target_url") or ""))
        for page in self.request(f"{root}/check-runs?per_page=100&filter=latest", pages=True):
            for row in page["check_runs"]:
                name = f"{(row.get('app') or {}).get('slug', 'check')}/{row['name']}"
                status.setdefault(name, (row["conclusion"] or "pending", row.get("html_url") or ""))
        return status


class State:
    """Compare-and-swap a single versioned JSON document on the runtime branch."""

    def __init__(self, github, *, require_private=False):
        self.github = github
        self.require_private = require_private
        self.sha = None

    def load(self):
        item = self.github.contents(self.github.factory, STATE_FILE, STATE_BRANCH)
        self.sha = item["sha"] if item else None
        if item and item.get("encoding") != "base64":
            item = self.github.request(f"repos/{self.github.factory}/git/blobs/{self.sha}")
        return json.loads(base64.b64decode(item["content"])) if item else None

    def init_branch(self):
        github = self.github
        repo = self.writable_repo()
        if not github.branch(github.factory, STATE_BRANCH):
            base = repo["default_branch"]
            github.create_branch(github.factory, STATE_BRANCH, github.branch(github.factory, base))

    def writable_repo(self):
        repo = self.github.repo(self.github.factory)
        if self.require_private and repo.get("visibility") != "private":
            raise GitHubError("Operational state requires a private GitHub repository")
        return repo

    def save(self, data, message):
        repo = self.writable_repo()
        if repo.get("visibility") != "private":
            assert_public_safe(data)
        body = {
            "branch": STATE_BRANCH,
            "message": f"Factory state: {message}\n\nGenerated by YggdrasilFactory master.",
            "content": base64.b64encode(
                (json.dumps(data, indent=2, sort_keys=True) + "\n").encode()
            ).decode(),
        }
        if self.sha:
            body["sha"] = self.sha
        result = self.github.request(
            f"repos/{self.github.factory}/contents/{STATE_FILE}", method="PUT", body=body,
        )
        self.sha = result["content"]["sha"]
