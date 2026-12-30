# Workers

bb_mini starts a worker CLI in its own worktree, monitors its output, and records its result.

## Launch a worker

The easy method is the Board: open a ticket and [select **Run**](board.md#run-a-ticket). It uses the same commands.

To use the terminal, put one of these commands after `--` in `bb run`:

| CLI | Command |
| --- | --- |
| Codex | `codex exec --json --dangerously-bypass-approvals-and-sandbox "PROMPT"` |
| Claude Code | `claude -p --verbose --output-format stream-json --include-partial-messages --include-hook-events --forward-subagent-text --dangerously-skip-permissions "PROMPT"` |
| Antigravity | `agy -p "PROMPT" --output-format stream-json --dangerously-skip-permissions` |

```sh
./.bb/bb run T-1 codex -- codex exec --json --dangerously-bypass-approvals-and-sandbox \
  'Read the guide, ticket, and handoff at BB_GUIDE_PATH, BB_TICKET_PATH, and BB_HANDOFF_PATH. Work in BB_WORKTREE_PATH, run every check with BB_CLI_PATH check, commit, and submit the verdict with BB_CLI_PATH report.'
```

- Set the model and effort with the `--model` and `--effort` flags of the CLI.
- Put the bb_mini options before the ticket ID, as in `bb run --branch my-branch T-1 WORKER -- COMMAND`.
- Give the worker the name of its model and effort, such as `claude-opus-5-6-low`. The Board does this for you.
- To give the worker more instructions for this run, add `--note "Text"`.
- If the attempt is already assigned, use `bb monitor T-1 1 -- COMMAND`. `1` is the number of the attempt.
- Give the prompt as an argument. The monitor closes the standard input of the worker.
- The three extra output flags of Claude Code only add data for the audit. They do not use more tokens.

The worker gets these variables:

| Variable | Contents |
| --- | --- |
| `BB_GUIDE_PATH`, `BB_TICKET_PATH`, `BB_HANDOFF_PATH` | Files to read |
| `BB_WORKTREE_PATH`, `BB_WORKER_BRANCH` | Where to work |
| `BB_EVIDENCE_DIR` | Where to save evidence |
| `BB_CLI_PATH` | The `bb` command, for `check`, `report`, and `ask` |

The worker submits its verdict with `bb report` before it exits. The monitor verifies the worktree and applies the verdict after the process ends. If there is no verdict, examine the output and [record the result](tickets.md#record-a-result).

## Worker worktrees

Each attempt has a checkout at `.bb/.worktrees/T-1/H-1`. Its branch has the name of the ticket, such as `fix/login-timeout-T-1-H-1`. It starts from the [starting point](#starting-point) below. To select a different branch, use `--branch`. The worktree stays until bb_mini [records the merge](tickets.md#review-and-merge) or a later attempt [deletes it](#old-worktrees).

If bb_mini cannot create the worktree, the worker does not start. Correct the cause, then run `bb monitor` with the same attempt.

The name of the branch has the type of the ticket, a maximum of 30 characters of its title, the ticket, and the attempt. `bug` becomes `fix`. A ticket without a type uses `feature`.

### Starting point

| Situation | The worker starts from |
| --- | --- |
| First attempt | The ticket in [`--starts-from`](tickets.md#wait-for-another-ticket), or the main branch of the repository |
| A later attempt, and the last one made commits | The commit of the last attempt, to continue its work |
| A later attempt, and the last one made no commits | The same point as a first attempt |

The branch that is checked out has no effect. bb_mini first gets the main branch from the remote. It then starts from the latest commit. It does not change your branches or files:

| Your main branch | The worker starts from |
| --- | --- |
| Is the same as the remote, or behind it | The latest commit of the remote |
| Has commits that you did not push | Your main branch |
| Has different commits from the remote on the two sides | Your selection: `--start-from local` or `--start-from remote` |
| Could not be downloaded in 15 seconds | The latest known commit, with a warning |

The main branch is the local copy of the default branch of the remote. Without a remote, it is `main` or `master`. If there is none, a first attempt starts from the current commit.

The starting point must contain the merge of each ticket in `--depends-on` and `--starts-from`. If it does not, the worker does not start.

To select the starting point, add one of these options to `bb run`:

- `--start-from main`
- `--start-from current`, for the commit that is checked out now
- `--start-from previous`, for the last attempt
- `--start-from T-2`, for the last commit of a different ticket, also if that ticket did not pass
- `--base-commit COMMIT`, for a specified commit, without these checks

**To repair a ticket that is blocked,** start from its commits. For example, T-3 cannot pass until T-4 repairs a test, and T-4 needs the code of T-3. Run T-4 with `--start-from T-3`. Do not declare T-3 with `--starts-from`, because T-4 would then wait for T-3 to pass.

If a ticket changes after an attempt used its work, the Board shows a warning. bb_mini does not rebase.

### Old worktrees

`--clean-previous` deletes the worktrees of earlier attempts after bb_mini creates the new one. This includes files that Git ignores, such as build folders and `.env`.

| Earlier attempt | Result |
| --- | --- |
| A different local branch or the target branch on the remote has all its commits, or it has none | bb_mini deletes the worktree and the branch |
| It has commits that are not merged, or bb_mini cannot get this information | bb_mini deletes the worktree and keeps the branch, also after `bb done`. When the ticket is done, you can delete the branch with [**Clean up**](board.md#clean-up) |
| It has uncommitted changes | bb_mini keeps all, with a note on the Board |

bb_mini always keeps handoffs, telemetry, and submitted evidence.

## Worker permissions

The commands above give the worker **full permission, which is not limited to the project**. Use them only in an environment that you trust. For a narrower mode, change the flags in the command. bb_mini does not add its own limits.

Two sessions need access:

- **The session that starts the worker** runs the CLI, uses the network, and writes to `.bb` and the Git directory. A worker cannot get access that this session does not have.
- **The worker** needs its worktree, the `.bb` directory, and the Git and network access that the ticket needs.

With narrower permissions, two provider rules can stop a worker:

- Codex with `--sandbox workspace-write` can refuse `git add` and `git commit`, because the index of the worktree is in the `.git` of the main repository.
- Claude Code can refuse a permitted command that contains a variable such as `"$BB_TICKET_PATH"`. Give it literal paths.

## Checks and proof

A worker runs its tests through `bb check`. The result thus comes from bb_mini and not from the text of the worker:

```sh
"$BB_CLI_PATH" check "Unit tests" -- npm test
```

bb_mini saves the command, output, exit code, time, and the exact code. A later run with the same name replaces the earlier one. The Board shows all runs, if the code changed between them, and the output of the last three failures. For a bug, `--before-fix` records that a new test fails before the correction. A command that cannot run does not count. If the test passes before the correction, the worker can use `--skip before-fix "REASON"`, and the Board shows a warning with the reason.

If a check fails after a minute or more, bb_mini does not run all of it again immediately. The worker must first run only what failed, and this must pass on the code as it is now:

```sh
"$BB_CLI_PATH" check --for "Unit tests" "Login test" -- npm test -- login
```

- The long check must still pass before the worker can report `PASS`. The small check does not have to run again after that.
- A different name for the same command does not avoid this rule.
- bb_mini cannot know if the small check is the correct one. The Board shows its command.
- If the worker cannot run the failure separately, it uses `--anyway "Why"`. The Board shows the reason as a warning.
- If a check fails and then passes on the same code, the Board shows a warning. The test is possibly unstable, or the setup of the worktree changed. This does not prevent a merge.

![A check that failed two times and then passed on the same code, with all its runs and a review warning](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/repeated-check.png)

bb_mini refuses `bb report PASS`, with a list of the missing items, if:

- a `bug` ticket has no test that failed before the correction and passed after it
- a `frontend` or `full-stack` ticket has no screenshot or recording
- there was no check, or the last run of a check failed or did not end
- the committed code is different from the code that the checks used
- an acceptance criterion has no `--criterion NUMBER "PROOF"` that names a passed check or an evidence file

If one of these items is impossible, the worker can use `--skip KIND "REASON"`. The Board then shows a warning. Set the `--type` and `--domain` of the ticket, because they control which proof is necessary. `bb result`, which you run yourself, does not have these limits.

This proves that the checks ran and passed. It does not prove that they are sufficient. bb_mini does not examine the contents of a screenshot or a test. A worker with full permission can also change its own records. Read the checks before you merge.

## Questions for the user

A worker can run `"$BB_CLI_PATH" ask "Your question"` and wait. The question appears in its ticket and in **Workers** on the Board. The command prints your answer.

To give choices, the worker repeats `--option`, with a maximum of six. Each choice becomes a button. You can also write a different answer.

```sh
"$BB_CLI_PATH" ask "Two settings have no match in the new schema. What should I do?" \
  --option "Keep them: Store both in a legacy field" \
  --option "Drop them: Simpler schema, but the values are lost"
```

A worker cannot use the question dialog of its CLI, because it runs without a screen.

The time limit of the CLI for tools can stop the wait. For Claude Code, set `BASH_DEFAULT_TIMEOUT_MS=600000` before `bb run`. If the monitor stops, `ask` exits with an error. The worker still gets an answer that bb_mini saved before that.

## Model token usage

Only the worker CLI and your AI session use model tokens. Tickets, the Board, the monitor, audits, recovery, cleanup, and the model sync do not.

- **Tokens** is the total of all requests. The same context counts again in each request. The input includes cache reads and writes. Subagents are included if their logs are available.
- **Context** is the size of the main session at its end: its last request and answer.
- **Launch flag** identifies a model or effort from the command. **Requested** identifies one from the assignment. The value from the CLI replaces them.

### Cost

The Board shows the cost that the CLI reports. Codex and Antigravity do not report a cost, so bb_mini estimates it from the [official API prices](model-sync.md#prices).

An estimate is not a bill. It does not include subscriptions, or prices for batch, fast, or regional use. **Estimate basis** shows the source and the date of the price, and tells you if the estimate can be low. The cost is unknown if the model or a price is missing, or if a run used more than one model.

To use your own prices in USD for one million tokens, add `.bb/telemetry-prices.json`. They replace the official prices:

```json
{
  "codex": {
    "example-model": {
      "input_tokens": 2.0,
      "cache_read_tokens": 0.2,
      "cache_write_tokens": 2.0,
      "output_tokens": 8.0,
      "basis": "Example prices, effective 2026-01-01"
    }
  }
}
```

## Board notices

| Notice | Meaning |
| --- | --- |
| Waiting for your answer | The worker has a question. |
| Worker may be stalled | The CLI printed nothing for three minutes. |
| Long-running session | The attempt runs for 30 minutes or more. |
| Rate limit reported | The provider reported a rate limit or a quota limit. |
| Monitor offline | There was no signal from the monitor for 30 seconds. The state of the worker is unknown. |
| Interrupted | A signal stopped the worker, or the worker reported an interruption. |
| Worker exited with an error | The exit status of the process is not zero. |
| Worker could not start | The command did not start. |
| Worker worktree issue | bb_mini could not create or verify the worktree. |
| Not monitored | The attempt has no monitor record. |

These notices describe the process, not the result. If a quota stops the work, record `BLOCKED` with the time of the reset. Run the ticket again later.

### Recover an offline monitor

The worker writes its output to files, so it can continue after its monitor stops. Select **Recover output** on the Board, or run `./.bb/bb recover-trace T-1 1`. To continue to read, add `--follow`.

Recovery only reads the output. It does not start or stop the worker. It cannot find the exit code or apply the verdict. An open Board starts the recovery automatically if it can identify the original process.

## Audit what a CLI did

`bb audit` shows each model request and tool call with its tokens, time, exit code, and output size. It also shows the context, quota, and cost. The last column gives the file and line that prove each row.

```sh
./.bb/bb audit T-1            # Latest attempt
./.bb/bb audit T-1 2 --json   # Every field, for scripts
./.bb/bb audit T-1 --collect  # Attempts from before the automatic collection
```

The Board shows the same data in **Worker activity → Audit**. The raw files are in `.bb/.telemetry/streams/T-1/H-1/`:

| File | Contents |
| --- | --- |
| `launch.json` | The exact command, prompt, and working directory |
| `stdout.log`, `stderr.log` | All output of the CLI, without changes |
| `stdout.times` | The time of each line |
| `session/` | The session logs of the CLI, with subagents |
| `manifest.json` | The size and SHA-256 of each file |

The audit compares the total of the requests with the total from the CLI. It also identifies files that changed after the run. The hashes have no signature, so they do not prevent an intentional change of the two.

Each CLI gives different data:

| | Codex | Claude Code | Antigravity |
| --- | --- | --- | --- |
| Tokens and time of each request | Yes | Yes | Yes |
| Model, effort, and used context | Yes | Yes | Yes |
| Context limit and quota | Yes | Yes | No |
| Cost | Estimate | Yes | Estimate |
| Reasoning text | Encrypted or omitted | Omitted or a summary | Summary |

Some flags stop the session logs, such as Codex `--ephemeral` and Claude Code `--no-session-persistence`. They remove most of this data.

## Privacy and limits

- **Raw files** in `streams/` can contain secrets, full prompts, and account data. They have no size limit. They stay on your computer, and Git ignores them. Examine them before you share them.
- **Traces** in `traces/`, and Board snapshots, do not show known patterns of secrets. This is not a guarantee, so examine them too.
- A trace keeps a maximum of 4 MiB for each attempt and 32 KiB for each event. The Board shows where data is cut.
- A CLI can omit actions from its output. The Git evidence shows only the state at the exit.

## Remove old logs

`bb prune` shows the raw logs of tickets that were completed more than 30 days ago. To delete them permanently, add `--apply`.

```sh
./.bb/bb prune
./.bb/bb prune --days 7 --apply
./.bb/bb prune T-1 --days 0 --traces --apply
```

`--traces` also deletes the traces. bb_mini keeps the usage totals, handoffs, and tickets. It never deletes the logs of open tickets or active workers.
