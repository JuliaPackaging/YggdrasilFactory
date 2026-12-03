# YggdrasilFactory

YggdrasilFactory is an issue-driven build recipe cycler for [JuliaPackaging/Yggdrasil](https://github.com/JuliaPackaging/Yggdrasil), inspired by [SciMLFactory](https://github.com/ChrisRackauckas/SciMLFactory) and simplified to run inside **any** agent CLI (`claude`, `codex`, `devin`, `opencode`, `gemini`, or a custom CLI via `YF_AGENT_CMD`).

One Python master (`master.py`) owns scheduling, risk classification, safe upstream digest/tag verification, and GitHub state/writes. Separate fresh agent CLI sessions handle triage, recipe edits, and independent review, while Buildkite runs Yggdrasil's PR builds.

## Quick start (turn on and go)

Requires `gh` (authenticated with Yggdrasil + YggdrasilFactory write access), any supported agent CLI on `PATH` (e.g., `claude`, `codex`, `devin`, `opencode`, or `gemini`), Python 3.9+, and `git`. No extra private state repository is required — durable state lives on the `factory-state` branch of `JuliaPackaging/YggdrasilFactory` (with strict secret/path sanitization before every commit).

### Option A: Copy-paste `GOAL.md` into your agent CLI (with `/loop` or `/goal`)

Paste the contents of [GOAL.md](GOAL.md) directly into your agent CLI (`claude`, `codex`, `devin`, `opencode`, `gemini`). The head opens read-only, runs `./goal.sh status` and `./goal.sh plan --summary`, and waits for your instruction.

- **With `/loop` or `/goal` in your CLI**:
  - Claude Code: `/loop 5m Run ./goal.sh tick and report any newly ready PRs or maintainer decisions`
  - Any `/goal`-capable CLI: `/goal Run ./goal.sh doctor, then run ./goal.sh tick periodically until stopped`
- **Or with the built-in background cycle**: tell the head **Start the YggdrasilFactory cycle and show its status** (runs `./goal.sh cycle start`).

### Option B: Launch directly from the repo

```sh
gh repo clone JuliaPackaging/YggdrasilFactory
cd YggdrasilFactory
./goal.sh chat            # Auto-detects claude, codex, devin, opencode, or gemini
./goal.sh chat claude     # Or pick a specific CLI explicitly
./goal.sh chat devin      # Or run on a single Devin $20 Pro plan (swe-2-1-high)
```

## Shell commands

```sh
./goal.sh doctor              # Check GitHub permissions, state repo, and detected CLI/models
./goal.sh tick                # Run one bounded scheduler step + print readable status (great for /loop)
./goal.sh status              # Human-readable queue + clickable issue/PR URLs
./goal.sh plan --summary      # Bounded JSON summary
./goal.sh plan --issue 12345  # Detailed JSON state for one issue
./goal.sh cycle start         # Launch background scheduler (respects YF_* env vars)
./goal.sh cycle status        # Running state, PID, and pending operator requests
./goal.sh cycle logs [N]      # Tail managed cycle log
./goal.sh cycle stop          # Stop cleanly after the current step
./goal.sh start --once        # Run a single foreground tick without status output
./goal.sh merge 12345 --dry-run  # Check all merge gates on a ready PR
./goal.sh merge 12345         # Mark ready + squash-merge an eligible PR
```

## How the cycle works

1. **Label-gated enrollment (`factory: active` / `factory: inactive`)**: On initialization, the master records a UTC cutoff timestamp. All open issues created at or before the cutoff are backfilled as `factory: inactive` in batches of 25 (pass `--include-closed-backfill` if you also want closed historical issues labeled). New issues opened after the cutoff enroll automatically as `factory: active`. Maintainers can enroll or pause any issue at any time with labels or `./goal.sh cycle queue activate|pause`.
2. **Triage (`roles/triage.md`)**: Maps the issue to one recipe `A/Name`–`Z/Name`, estimates difficulty (`easy`, `medium`, `hard`), and checks maintainer-only flags (`security`, `provenance`, `license`, `shared`, `multi-recipe`, `registration`) and critical recipes (`OpenSSL`, `LLVM`, `CUDA`, `0_RootFS/`, etc.).
3. **Worker (`roles/worker.md`) + safe upstream helper (`tools/upstream.py`)**: Edits only `build_tarballs.jl` and `bundled/` in an isolated workspace (read/write only, no shell execution on Devin/Claude/Codex/Gemini). Git tag/commit pairs from upstream `GitSource` URLs are pre-fetched safely, and `ArchiveSource`/`FileSource` `PENDING_SHA256_*` placeholders are resolved deterministically over public HTTPS (with SSRF checks) before committing and opening a draft PR.
4. **Buildkite + Review (`roles/reviewer.md`)**: Waits for `buildkite/yggdrasil` and all per-triplet `buildkite/yggdrasil/build-*` statuses on the exact PR head. Runs an independent fresh-session review, classifies the Yggdrasil risk criterion (`YL1`–`YH8`), syncs a `## Risk assessment` block onto the draft PR body, and loops `CHANGES` back to the worker (escalating to `YF_STRONG_MODEL`, or `swe-2-1-xhigh` on Devin, after repeated rounds or `ESCALATE`).
5. **Decision & Merge**:
   - **Manual mode (default)**: Low- and medium-risk PRs with green Buildkite and a clean advisory review enter `READY TO MERGE` (`review_tier: "advisory"`) for maintainer review and `./goal.sh merge N`. High-risk PRs always hold in `NEEDS MAINTAINER DECISION`.
   - **Opt-in low-risk automerge (`YF_MERGE_MODE=low-risk`)**: Requires a qualifying counted reviewer (`YF_COUNTED_REVIEW_MODEL` at reviewer level ≥ 3 from a separate native session). Only `low`-risk PRs (`YL1`–`YL3`, non-critical, green Buildkite, satisfied counted review, no `CHANGES_REQUESTED`) auto-merge via exact-SHA squash merge. Never automerges medium or high risk or advisory-only reviews.

## Operator queue actions

During a running cycle, queue decisions safely without stopping the loop (or run `python3 master.py <action> ...` directly between `/loop` ticks):

```sh
./goal.sh cycle queue activate 12345 --reason 'Confirmed target version v1.2.3'
./goal.sh cycle queue pause 12345 --reason 'Waiting for upstream JLL registration'
./goal.sh cycle queue link-follow-up 12345 --follow-up 12346 --reason 'Tracks deferred Windows target'
./goal.sh cycle queue published 12345 --reason 'Verified JLL tag and General registration'
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `YF_HARNESS` | `auto` | Agent CLI (`auto`, `claude`, `codex`, `devin`, `opencode`, `gemini`, `custom`) |
| `YF_MODEL` | CLI default (`swe-2-1-high` on Devin) | Default model passed to worker/triage/advisory reviewer |
| `YF_AGENT_CMD` | unset | Custom headless CLI template when `YF_HARNESS=custom` (supports `{role}`, `{model}`, `{workspace}`, `{recipe}`) |
| `YF_FACTORY_REPO` | `JuliaPackaging/YggdrasilFactory` | Repository holding the `factory-state` branch |
| `YF_REQUIRE_PRIVATE_STATE` | `0` | Set `1` to enforce a private state repository |
| `YF_PUSH_REPO` | `JuliaPackaging/Yggdrasil` | Target or fork (`owner/Yggdrasil`) for factory branches |
| `YF_MERGE_MODE` | `manual` | `manual` (default) or `low-risk` (requires `YF_COUNTED_REVIEW_MODEL`) |
| `YF_HEAD_MODEL` | `YF_MODEL` / CLI default | Model override for interactive `./goal.sh chat` |
| `YF_STRONG_MODEL` | unset | Optional escalation model (Devin falls back to `swe-2-1-xhigh` if available) |
| `YF_COUNTED_REVIEW_MODEL` | unset | Level 3–5 UID from `YF_REVIEW_MODELS_FILE` for counted reviews / automerge |
| `YF_REVIEW_MODELS_FILE` | unset | Local JSON registry scoring external counted-review models |
| `YF_DAILY_CALLS` | `10` | Daily agent CLI invocation cap (UTC) |
| `YF_INTERVAL` | `300` | Seconds between scheduler ticks |

[Policy and historical calibration](docs/policy.md) · [Operations and recovery](docs/operations.md)
