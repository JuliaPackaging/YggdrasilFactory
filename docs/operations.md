# Operations

Stick to one operator and one master process. Each tick acquires a durable repository lease and uses `factory-state.json`'s blob SHA (compare-and-swap) so competing writes fail closed. Stop the master between ticks for a clean handoff.

## Interactive head and agent CLIs (`auto`, `claude`, `codex`, `devin`, `opencode`, `gemini`, `custom`)

`./goal.sh chat` auto-detects the first installed CLI in `claude`, `codex`, `devin`, `opencode`, `gemini` (or pass one explicitly, e.g. `./goal.sh chat claude`), seeds it with [GOAL.md](../GOAL.md), and exports `YF_HARNESS` for that session. You can also copy-paste `GOAL.md` directly into any existing CLI session.

Choose how to drive the loop:

1. **CLI `/loop` or `/goal` mode**: Run `./goal.sh tick` on a schedule inside your CLI session (for example `/loop 5m Run ./goal.sh tick and report any newly ready PRs or maintainer decisions` in Claude Code, or `/goal` in CLIs with a goal runner). Each `tick` advances one step and prints `status`.
2. **Detached managed cycle**: Run `./goal.sh cycle start` so logs, lock, PID metadata (`cycle.meta.json`), and queued operator requests live in the gitignored `.yggdrasil-runtime/` directory while closing the chat leaves the cycle running.

- `./goal.sh status` — shows cycle running status plus clickable URLs for ready PRs, decisions, and in-progress items.
- `./goal.sh cycle start [flags]` — starts the background scheduler (e.g. `./goal.sh cycle start --interval 120 --merge-mode low-risk`).
- `./goal.sh cycle queue <action> ...` — queues `activate`, `pause`, `published`, or `link-follow-up` to apply safely before the next tick.
- `./goal.sh cycle logs [N]` — prints the last `N` lines (default 30) of `.yggdrasil-runtime/cycle.log`.
- `./goal.sh cycle stop` — requests a clean stop after the in-flight step completes.

To plug in any other agent CLI, set `YF_HARNESS=custom` and `YF_AGENT_CMD='my-agent --role {role} --cwd {workspace} --model {model}'`; the runner sends the prompt on stdin and parses the `YGGDRASIL_RESULT ` JSON line from stdout.

## Repo-backed state (public-safe by default)

By default, state lives in `factory-state.json` on the `factory-state` branch of `YF_FACTORY_REPO` (`JuliaPackaging/YggdrasilFactory`). Before every write to a non-private state repository, `github.assert_public_safe()` rejects GitHub tokens, Bearer credentials, private key headers, and local `/Users/` or `/home/` paths.

To store state in a private repository instead:

```sh
export YF_FACTORY_REPO=owner/private-factory-state
export YF_REQUIRE_PRIVATE_STATE=1
./goal.sh doctor
```

## Safe upstream verification (`tools/upstream.py`)

Workers and reviewers run without shell execution (`exec` denied). To keep `ArchiveSource` and `GitSource` recipes accurate:

- Before launching a worker on an existing recipe, `roles/worker.py` pre-fetches recent release tags and peeled commit SHAs from upstream `GitSource` URLs via `tools/upstream.py`.
- For `ArchiveSource` / `FileSource` updates, the worker may emit a `PENDING_SHA256_*` placeholder alongside `"resolve_sha256": [{"url": "...", "placeholder": "PENDING_SHA256_1"}]`; `roles/worker.py` validates public HTTPS (blocking private/loopback/link-local IPs and unsafe redirects), checks source-origin consistency, streams the archive, and substitutes the verified SHA256 before committing.

## Merging (`manual` and opt-in `low-risk`)

- Default `YF_MERGE_MODE=manual`: never automerges. Use `./goal.sh merge ISSUE --dry-run` to inspect all gates, then `./goal.sh merge ISSUE` to mark ready-for-review and squash-merge at the exact reviewed head SHA.
- Opt-in `YF_MERGE_MODE=low-risk`: requires `YF_COUNTED_REVIEW_MODEL` (level 3–5 in `YF_REVIEW_MODELS_FILE`). Only `low`-risk PRs (`YL1`–`YL3`, non-critical, green Buildkite, satisfied counted review from a distinct native session, no `CHANGES_REQUESTED`) auto-merge during `tick()`.
- After any merge, confirm the JLL release and General registration, then record evidence with `published`.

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
- **Host migration**: Because operational state and labels live on GitHub, another machine with access to the same repositories can resume once the 1-hour lease expires (or immediately after `cycle stop`).

## Local validation

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile console.py master.py github.py policy.py review_levels.py tools/upstream.py roles/*.py
sh -n goal.sh
```
