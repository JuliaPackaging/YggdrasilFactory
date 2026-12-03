# YggdrasilFactory

YggdrasilFactory turns issues in [JuliaPackaging/Yggdrasil](https://github.com/JuliaPackaging/Yggdrasil) into reviewed draft recipe PRs. One Python master owns scheduling and GitHub writes. It runs separate Devin CLI sessions for triage, writing and review on the operator's signed-in account. Buildkite runs the recipe builds through Yggdrasil's PR workflow.

## Open the live head chat

Use a dedicated factory checkout and a Devin CLI installation signed into the intended account. GitHub CLI, Devin CLI, Python 3.9+ and a POSIX shell are the runtime requirements.

```sh
gh repo clone JuliaPackaging/YggdrasilFactory
cd YggdrasilFactory
./goal.sh chat
```

`./goal.sh chat` opens an interactive Devin CLI conversation on SWE-2.1 using [the operator goal](GOAL.md). For Claude Code, run `./goal.sh chat claude`. Use `--resume SESSION_ID` with the same harness to reopen a conversation. You can also paste the goal into an existing chat from the repository directory. Devin is still the worker and reviewer when Claude hosts the chat.

The head opens read-only. Say **Start the YggdrasilFactory cycle and show its status** when ready to apply changes. The cycle runs independently of the conversation, so you can ask for status, pause an issue or send a maintainer decision while a worker is busy. Operator commands take effect between scheduler steps. Ask the head to stop the cycle when needed. Closing the chat leaves the managed cycle running.

The head uses `./goal.sh plan --summary` for the queue and `./goal.sh plan --issue ISSUE` for individual tasks.

## Run from the shell

`./goal.sh doctor` reads GitHub permissions and the Devin model catalog. `./goal.sh plan` reads the backlog and durable state. `./goal.sh cycle start` starts the managed scheduler. Use `./goal.sh cycle status`, `cycle logs` and `cycle stop` to manage it. Use `./goal.sh start` for the foreground scheduler, or `./goal.sh start --once` for one tick. Run one scheduler at a time. A lease left by a killed process expires within one hour. The factory can resume from another machine with access to the same repositories.

Default intake records a cutoff on the first write. It labels all existing open and closed issues `factory: inactive` in batches of 12, preserving unrelated labels and excluding PRs. Issues opened after the cutoff are enrolled by default. Allow roughly four hours for the initial 598-issue backlog at the default five-minute interval. Lower the interval for bootstrap with `python3 master.py --interval 120 run` if desired. Subsequent ticks process one model call or publication step at a time. Reviewable PRs wait for the Buildkite rollout while other work can proceed.

Before starting the cycle, set `YF_FACTORY_REPO` to a private GitHub repository where the operator has write access. The master stores its queue, model budget, pending publication, review history and decision reasons in `factory-state.json` on that repository's `factory-state` branch. GitHub labels mark membership in the cycle. The operator also needs write access to Yggdrasil and the chosen push repository.

## Review and decisions

- **MERGE** records a recommendation for the current PR head when CI, review evidence and the risk-based counted review requirement are complete. **MERGE WITH ISSUES** records actionable nonblocking follow-ups on the same task.
- **CHANGES** sends a scoped repair back through the worker role. The next review starts in a fresh session. The factory requires a maintainer decision after repeated failed rounds or when safety, policy or evidence requires one.
- **SPLIT** permits one recipe-scoped revision to keep a standalone change. A fresh review of the revised head and an open Yggdrasil follow-up for the deferred work are required for a merge recommendation.
- **DECISION** holds the issue for an operator. The reason and related PR are visible in `./goal.sh plan`. Decision items stay enrolled while awaiting an operator.
- **UPSTREAM** holds a downstream workaround and records the upstream root cause, target and isolated reproduction for a maintainer. **REJECT** recommends closing a draft that requires a different approach.
- **NEEDS VERIFICATION** holds a CHANGES review for missing evidence. **NEEDS COUNTED REVIEW** shows the missing independent ratings. **ESCALATE** requests a stronger model. **WAIT FOR CI** waits for the current head's checks.
- The maintainer performs any approval, follow-up issue filing and squash merge. The factory observes a human merge and marks its issue inactive. Registration starts as unverified. Check the release and General before recording publication.

```sh
python3 master.py activate 12345 --reason 'Maintainer confirmed the recipe and target version'
python3 master.py pause 12345 --reason 'Waiting for a prerequisite JLL registration'
python3 master.py link-follow-up 12345 --follow-up 12346 --reason 'Tracks the deferred Windows target'
python3 master.py published 12345 --reason 'Verified the wrapper release and General registration'
```

Run direct operator commands between ticks. During a managed cycle, use `./goal.sh cycle queue` followed by the same action and arguments. For example, `./goal.sh cycle queue pause 12345 --reason 'Waiting for a prerequisite JLL registration'`. `activate` resumes paused work or requests fresh triage or review for a held issue, with the supplied reason available to the roles. `pause` withdraws the merge recommendation. Maintainer-owned scope and review evidence still apply. Issue closure is handled in Yggdrasil by its maintainers.

## One Devin plan

The first pass uses `swe-2-1-high` for triage, writing and advisory review. The default route is level 2. Use `./goal.sh review-policy` for model levels, score provenance and risk requirements. Set `YF_STRONG_MODEL` for technical escalation. To opt into counted reviews, configure a qualified reviewer in a local registry with `YF_REVIEW_MODELS_FILE` and select its UID with `YF_COUNTED_REVIEW_MODEL`. Run `doctor` before restarting the cycle. Low or medium risk with insufficient counted evidence stays with the maintainer. High risk always requires a maintainer decision.

Defaults allow ten model starts per UTC day and twelve per issue, with a 20-minute timeout per session and at most three findings review rounds. Counted review attempts have a separate limit per head and base, within the same call budget. To enforce a monetary ceiling, use the account's extra-usage controls and confirm its meter. [Devin CLI](https://docs.devin.ai/cli) · [Devin models](https://docs.devin.ai/desktop/models) · [Self-serve billing](https://docs.devin.ai/admin/billing/self-serve)

For a fork, set `YF_PUSH_REPO=owner/Yggdrasil` and keep its `master` synchronized. PRs still target Yggdrasil. Use `python3 master.py --help` for the runtime controls.

[Policy and historical calibration](docs/policy.md) · [Operations and recovery](docs/operations.md)

---

Produced by an AI agent using Codex desktop (version unavailable), GPT-6 (exact model ID unavailable). The commit trailers record the agent session.
