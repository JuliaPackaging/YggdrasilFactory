# Operations

Stick to one operator and one active scheduler loop. Each tick acquires a durable repository lease and uses `factory-state.json`'s blob SHA (compare-and-swap) so competing writes fail closed.

## Running with any agent CLI (`auto`, `claude`, `codex`, `devin`, `opencode`, `gemini`, `custom`)

Paste [GOAL.md](../GOAL.md) into your agent CLI session inside a `YggdrasilFactory` checkout. `master.py` auto-detects the first installed CLI in `claude`, `codex`, `devin`, `opencode`, `gemini` (or override with `YF_HARNESS` / `--harness`).

Drive the loop in one of two ways:

1. **CLI `/loop` or `/goal` mode**: Have the chat agent run `python3 master.py tick` on each interval (for example `/loop 5m Run python3 master.py tick and report any newly ready PRs or maintainer decisions` in Claude Code). Each `tick` advances one step and prints `status`.
2. **Continuous runner**: Run `python3 master.py run` in a terminal or service (loops every `YF_INTERVAL` seconds, default `300`).

To plug in any other agent CLI, set `YF_HARNESS=custom` and `YF_AGENT_CMD='my-agent --role {role} --cwd {workspace} --model {model}'`; the runner sends the prompt on stdin and parses the `YGGDRASIL_RESULT ` JSON line from stdout.

## Repo-backed state (public-safe by default)

By default, state lives in `factory-state.json` on the `factory-state` branch of `YF_FACTORY_REPO` (`JuliaPackaging/YggdrasilFactory`) with zero local state files required. Before every write to a non-private state repository, `github.assert_public_safe()` rejects GitHub tokens, Bearer credentials, private key headers, and local `/Users/` or `/home/` paths.

To store state in a private repository instead:

```sh
export YF_FACTORY_REPO=owner/private-factory-state
export YF_REQUIRE_PRIVATE_STATE=1
python3 master.py doctor
```

## Running as a GitHub App

The factory can act as a GitHub App installation instead of a personal `gh` login:

1. Give the app repository permissions Contents, Issues, and Pull requests (read/write), plus Checks and Commit statuses (read), and install it on the target, factory, and push repositories.
2. Keep the app's private key in a file only you can read (`chmod 600`).
3. Point the factory at the token helper, which needs only Python and the `openssl` CLI:

```sh
export YF_APP_ID=123456                                   # App ID or client ID
export YF_APP_PRIVATE_KEY_FILE=~/.config/yggy-ai/private-key.pem
export YF_GH_TOKEN_CMD='python3 tools/gh_app_token.py'
export YF_OPERATOR=your-github-login                      # optional; default is the app's bot login
python3 master.py doctor
```

`master.py` runs `YF_GH_TOKEN_CMD` (without a shell) and passes the result to `gh` as `GH_TOKEN`, re-minting every 40 minutes because installation tokens expire after an hour. The token never reaches agent sessions. For one-off `gh` use: `export GH_TOKEN="$(python3 tools/gh_app_token.py)"`.

GitHub reports every repository permission as `false` to an installation token, so `doctor` adds `app_installed` per repository and apply mode accepts a repository the installation covers. The token cannot read its own grants: a missing permission from step 1 surfaces as a failed write.

The helper finds the installation from `--repo` (default `JuliaPackaging/Yggdrasil`) or takes `YF_APP_INSTALLATION_ID`. One token covers one installation, so the target, factory, and push repositories must belong to the same account.

## Safe upstream verification & Buildkite log tails (`tools/upstream.py`)

Workers and reviewers run without shell execution (`exec` denied on supported CLIs). To keep `ArchiveSource`, `GitSource`, and CI-fix loops deterministic:

- Before launching a worker on an existing recipe, `roles/worker.py` pre-fetches recent release tags and peeled commit SHAs from upstream `GitSource` URLs via `tools/upstream.py`.
- For `ArchiveSource` / `FileSource` updates, the worker may emit a `PENDING_SHA256_*` placeholder alongside `"resolve_sha256": [{"url": "...", "placeholder": "PENDING_SHA256_1"}]`; `roles/worker.py` validates public HTTPS (blocking private/loopback/link-local IPs and unsafe redirects), checks source-origin consistency, streams the archive, and substitutes the verified SHA256 before committing.
- When Buildkite jobs fail, `tools/upstream.py` fetches bounded plain-text log tails from Buildkite's public JSON log endpoint for both the reviewer and worker `fix` passes.

## Merging (`manual` and opt-in `low-risk`)

- Default `YF_MERGE_MODE=manual`: never automerges. Use `python3 master.py merge ISSUE --dry-run` to inspect all gates, then `python3 master.py merge ISSUE` to mark ready-for-review and squash-merge at the exact reviewed head SHA.
- Opt-in `YF_MERGE_MODE=low-risk`: requires `YF_COUNTED_REVIEW_MODEL` (level 3–5 in `YF_REVIEW_MODELS_FILE`). Only `low`-risk PRs (`YL1`–`YL3`, non-critical, green Buildkite, satisfied counted review from a distinct native session, no `CHANGES_REQUESTED`) auto-merge during `tick()` / `run`.
- After any merge, confirm the JLL release and General registration, then record evidence with `python3 master.py published ISSUE --reason '...'`.

## Local reviewer registry (`YF_REVIEW_MODELS_FILE`)

To enable counted reviews, point `YF_REVIEW_MODELS_FILE` to a local JSON file with `reviewer_level` (3–5) per model UID and set `YF_COUNTED_REVIEW_MODEL`:

```json
{
  "models": {
    "your-qualified-model-uid": {
      "reviewer_level": 4,
      "evaluation": null
    }
  }
}
```

## Recovery

- **GitHub connectivity or rate limit**: Retry the tick. Pending writes and state SHAs recover cleanly on restart.
- **Interrupted publication**: `publish()` records the branch, parent, operation marker, and reserved commit SHA before opening the draft PR, recovering idempotently without duplicate commits or PRs.
- **Buildkite timeout**: Missing or pending builds wait up to 18 hours before requesting a maintainer decision.
- **Host migration**: Because operational state and labels live on GitHub, another machine with access to the same repositories can resume once the 1-hour lease expires.

## Local validation

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile master.py github.py policy.py review_levels.py tools/*.py roles/*.py
```

## Questions in the issue

A triage or worker stop that a short answer would resolve (for example, which upstream release to package when the request names none) can carry a `question`. Before a PR exists, the master posts it once as a comment on the Yggdrasil issue and the job waits in `decision`; `status` shows `(asked in the issue)`.

- On each tick the master reads the comments made after the question. A reply counts as an answer only if its author has write access to Yggdrasil (`GET repos/{repo}/collaborators/{login}/permission`); the job then returns to `triage`. Other replies stay what all issue text is: untrusted evidence that the roles may read but that decides nothing.
- Answers reach the roles as maintainer decisions, like the reason of `master.py activate`. The state records only which comments they are, so the text is read from the issue each time: an edited answer is read as it stands, a deleted one is dropped.
- The question is a model's wording of untrusted issue text and is posted in public, so it is limited to one paragraph of 500 characters, cannot mention anyone, and is dropped if it trips the public-state safety patterns. At most three questions are asked per issue.
- `master.py activate ISSUE --reason ...` still answers a decision without the issue, and withdraws the open question.
