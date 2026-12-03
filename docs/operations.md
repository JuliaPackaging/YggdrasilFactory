# Operations

Stick to one operator and one master process. Each tick acquires a repository lease and uses the state file's content SHA for updates. A competing write fails closed. Stop the master between ticks for a clean handoff. On restart use the same factory and push repositories. The initial issue cutoff is durable.

## Interactive head

`./goal.sh chat devin` and `./goal.sh chat claude` load [the operator goal](../GOAL.md) into a normal interactive session using the signed-in CLI. Devin uses `swe-2-1-high` for the head unless `YF_HEAD_MODEL` selects another Devin model. Claude uses its configured model and account. Use the same harness with `--resume SESSION_ID` to return to the conversation. Native workspace trust and permission prompts apply.

The chat can start one local managed cycle with `./goal.sh cycle start`. This detaches the scheduler, so a busy agent or closed terminal does not consume the chat. The managed cycle stores its log, local lock and unapplied requests in the ignored `.yggdrasil-runtime/` directory. Applied operator decisions and receipts are recorded in the factory repository. If the host is replaced, reconcile any remaining local requests before resubmitting them.

`./goal.sh cycle queue` accepts the same four operator actions as `master.py`. Use `cycle status` for the local process and pending counts, `cycle logs` for recent receipts and failures, and `plan` for the durable task state. Queued actions take effect after the current model or scheduler step returns. `cycle stop` lets the current step finish and keeps outstanding requests for the next launch. Run the chat and cycle controls from the same checkout.

Use `./goal.sh review-policy` to inspect the registered reviewer levels and score provenance. To request counted reviews, stop the cycle, configure a qualified reviewer in a local model registry, and set `YF_COUNTED_REVIEW_MODEL` to select it. Run `./goal.sh doctor`, then start the cycle. Record an `activate` action if a task is held for counted review. `YF_STRONG_MODEL` applies to technical escalation. The operator controls the account's spending settings and performs all merges.

In a harness with a native `/goal` command, use a finite goal such as `/goal Start the requested YggdrasilFactory cycle, confirm its status, and return the result.` The Python scheduler controls recurring ticks. Claude's session-scoped `/loop` can optionally check status for the operator at intervals.

Branches named `yggdrasil-factory/issue-N-<operation>` are reserved for the factory in the push repository. The master records the unique branch, expected parent and operation ID before publishing. Its first commit is based on the current Yggdrasil default branch. GitHub checks the expected head when applying files. The master saves the new commit before opening a draft and verifies the draft's head on return or recovery. A merged draft can be recovered after GitHub deletes its branch. Foreign branch changes, non-draft PRs that need fixes and closed drafts go to a maintainer.

A role gets a bounded prompt and a fresh workspace. Triagers and reviewers have no filesystem or shell tools. Workers edit one recipe with direct file tools. The master checks changes for maintainer-owned risk before reserving publication. Workers get no inherited GitHub-token environment variable. Keep the Devin installation dedicated, with no personal MCP servers or project secrets. Recipe builds run on Yggdrasil's unprivileged PR Buildkite pipeline. The registration pipeline and its credentials belong to Yggdrasil.

Apply mode requires target issue and PR writes, contents write access to the private state repository, and permission to commit to the chosen push branch. Doctor reads what GitHub reports for the login and checks the account's model catalog. A protected branch, app permission or restriction can still deny an operation.

## Private operational state

Use an initialized private GitHub repository accessible to the operator. Set it before launching the head or scheduler.

```sh
export YF_FACTORY_REPO=owner/private-factory-state
./goal.sh doctor
./goal.sh chat
```

Apply mode checks visibility before writing operational state. Keep local logs and unapplied requests in the ignored runtime directory.

## Local reviewer registry

Set `YF_REVIEW_MODELS_FILE` to a local JSON file containing a `models` object keyed by exact Devin model UID. Each entry has a `reviewer_level` from 3 to 5 and can include its assessment and source. For example, the following illustrates the file structure.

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

Set reviewer levels from evidence the maintainer has assessed. Use `review-models.local.json` in the checkout or keep the file outside the checkout. The default advisory route and risk requirements come from the public policy. The local registry's fingerprint is recorded with each counted review in the private state repository.

## Recovery

- **GitHub connectivity or rate limit**. Retry the regular tick. A failed operation retains its place. GitHub write failures are visible in the master output.
- **Models or permissions**. Run `./goal.sh doctor` after authenticating the dedicated CLI. Inspect the decision record or logs before reactivating.
- **Buildkite**. A missing or pending matrix waits for the current head. After 18 hours the issue requests a decision. A maintainer can inspect or rerun CI through standard Yggdrasil channels.
- **Host failure**. The state SHA and lease are remote. Once the lease expires, a new master can recover work. Interrupted model starts count toward the budget. A pending publication keeps the proposed files until the corresponding GitHub commit and draft are recorded.
- **Issue paused**. Existing draft and evidence stay available. Use `activate` with a reason when the item should re-enter the cycle. Apply-mode GitHub label changes reconcile on the next tick.
- **Merged draft**. Confirm the wrapper release and General registration, then record evidence with `published`. File or link any follow-up issues separately as the maintainer.

## Local validation

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile console.py master.py github.py policy.py review_levels.py roles/*.py
sh -n goal.sh
```

Tests use synthetic GitHub and Devin inputs. The read-only plan can be checked against Yggdrasil before creating the factory repository. A live apply test needs the operator's GitHub and Devin accounts and starts with explicit authorization.

## Links

- [Devin CLI commands](https://docs.devin.ai/cli/reference/commands)
- [Claude Code CLI reference](https://code.claude.com/docs/en/cli-reference)
- [Claude Code goals and scheduling](https://code.claude.com/docs/en/goal)
