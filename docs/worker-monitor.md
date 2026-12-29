# Workers

bb_mini launches a worker CLI in its own worktree, follows its output, and records its result.

## Launch a worker

For a ticket that can start, you can open it on the Board and [select **Run**](board.md#run-a-ticket). It uses the same commands.

To launch from the terminal, put one of these commands after `--` in `bb run`:

| CLI | Command |
| --- | --- |
| Codex | `codex exec --json --dangerously-bypass-approvals-and-sandbox "PROMPT"` |
| Claude Code | `claude -p --verbose --output-format stream-json --include-partial-messages --include-hook-events --forward-subagent-text --dangerously-skip-permissions "PROMPT"` |
| Antigravity | `agy -p "PROMPT" --output-format stream-json --dangerously-skip-permissions` |

```sh
./.bb/bb run T-1 codex -- codex exec --json --dangerously-bypass-approvals-and-sandbox \
  'Read the guide, ticket, and handoff at BB_GUIDE_PATH, BB_TICKET_PATH, and BB_HANDOFF_PATH. Work in BB_WORKTREE_PATH, run every check with BB_CLI_PATH check, commit, and submit the verdict with BB_CLI_PATH report.'
```

- Set the model and effort with the CLI's own `--model` and `--effort` flags.
- Put bb_mini options before the ticket ID, as in `bb run --branch my-branch T-1 WORKER -- COMMAND`.
- Name the worker after its model and effort, such as `claude-opus-5-6-low`. The Board does this for you.
- For an attempt that is already assigned, use `bb monitor T-1 1 -- COMMAND`, where `1` is the attempt number.
- Pass the prompt as an argument. The monitor closes the worker's standard input.
- Claude Code's three extra output flags only add detail for the audit. They do not use more tokens.

The worker receives these variables:

| Variable | Contents |
| --- | --- |
| `BB_GUIDE_PATH`, `BB_TICKET_PATH`, `BB_HANDOFF_PATH` | Files to read |
| `BB_WORKTREE_PATH`, `BB_WORKER_BRANCH` | Where to work |
| `BB_EVIDENCE_DIR` | Where to save review evidence |
| `BB_CLI_PATH` | The `bb` command, for `check`, `report`, and `ask` |

Before it exits, the worker submits its verdict with `bb report`. The monitor verifies the worktree and applies the report after the process ends. If there is no verdict, review the output and [record the result](tickets.md#record-a-result) yourself.

## Worker worktrees

Each attempt gets a checkout at `.bb/.worktrees/T-1/H-1` on a branch named after the ticket, such as `fix/login-timeout-T-1-H-1`, from the [starting point](#starting-point) below. `--branch` selects another branch. The worktree stays until [the merge is recorded](tickets.md#review-and-merge) or a later attempt [cleans it up](#old-worktrees).

If the worktree cannot be created, the worker does not start. Fix the cause, then run `bb monitor` with the same attempt.

The branch name has the ticket's type, up to 30 characters of its title without accents, the ticket, and the attempt. `bug` becomes `fix`, and a ticket without a type uses `feature`.

### Starting point

| Situation | Starts from |
| --- | --- |
| First attempt | The passed ticket in [`--starts-from`](tickets.md), or the repository's main branch |
| Another attempt, and the last one made commits | The last attempt's commit, to continue its work |
| Another attempt, and the last one made no commits | The same as a first attempt |

None of these depends on the branch that is checked out. bb_mini fetches the main branch first and starts from its latest commit, without changing your branches or files:

| Your main branch | Starts from |
| --- | --- |
| Same as the remote, or behind it | The remote's latest commit |
| Has commits you have not pushed | Your main branch |
| Both sides have commits that the other lacks | You choose, with `--start-from local` or `--start-from remote` |
| Could not be fetched within 15 seconds | The latest known commit, with a warning |

The main branch is the local copy of the remote's default branch, or `main` or `master` without a remote. Only if there is none does a first attempt start from the current commit.

The starting point must contain the merge of every ticket in `--depends-on` and `--starts-from`. Otherwise the worker does not start.

To choose yourself, add `--start-from main`, `--start-from current` for what is checked out now, `--start-from previous`, or `--start-from T-2` to `bb run`. `--base-commit` takes any commit and skips these checks. If the ticket an attempt was built on changes later, the Board shows a warning; bb_mini does not rebase.

### Old worktrees

`--clean-previous` deletes the worktrees of earlier attempts after the new one is created, including files ignored by Git, such as build folders and `.env`.

| Earlier attempt | What happens |
| --- | --- |
| All its commits are in another branch, or it has none | Worktree and branch deleted |
| Has commits found nowhere else | Worktree deleted, branch kept, also after `bb done` |
| Has uncommitted changes | Everything kept, with a note on the Board |

Handoffs, telemetry, and submitted evidence always stay.

## Worker permissions

The commands above give the worker **full permission, which is not limited to the project**. Use them only in an environment you trust. For a narrower mode, change the flags in the command; bb_mini adds none of its own.

Two sessions need access:

- **The launching session** runs the CLI, uses the network, and writes `.bb` and the Git directory. A worker cannot gain access that this session lacks.
- **The worker** needs its worktree, the project's `.bb`, and the Git and network access that the ticket requires.

With narrower permissions, two provider rules can stop a worker:

- Codex `--sandbox workspace-write` can refuse `git add` and `git commit`, because the worktree's index is in the main repository's `.git`.
- Claude Code can refuse an allowed command that contains a variable such as `"$BB_TICKET_PATH"`. Give it literal paths.

## Checks and proof

A worker runs its tests through `bb check`, so the result comes from bb_mini and not from the worker's own words:

```sh
"$BB_CLI_PATH" check "Unit tests" -- npm test
```

bb_mini saves the command, output, exit code, time, and the exact code that was tested. A later run under the same name replaces the earlier one, and the Board shows how often it ran. For a bug, `--before-fix` records that a new test fails before the fix; a command that cannot run does not count.

`bb report PASS` is refused, with a list of what is missing, when:

- a `bug` ticket has no test that failed before the fix and passed after it
- a `frontend` or `full-stack` ticket has no screenshot or recording
- no check was run, or the last run of a check failed or did not finish
- the committed code differs from the code that was tested
- an acceptance criterion has no `--criterion NUMBER "PROOF"` that names a passing check or an evidence file

When a check, a failing test, or a screenshot is impossible, the worker can pass with `--skip KIND "REASON"`, which shows a warning to the reviewer. Set the ticket's `--type` and `--domain`, because they decide which proof is needed. `bb result`, which you run yourself, has none of these limits.

This proves that the checks ran and passed, not that they are good enough. bb_mini does not look inside a screenshot or judge a test. A worker with full permission could also change its own records. Read the checks before you merge.

## Questions for the user

A worker can run `"$BB_CLI_PATH" ask "Your question"` and wait. The question appears under **Workers** on the Board, and your answer becomes the command's output.

To offer choices, the worker repeats `--option`, up to six times. Each one becomes a button that sends its text; you can still type another answer.

```sh
"$BB_CLI_PATH" ask "Two settings have no match in the new schema. What should I do?" \
  --option "Keep them: Store both in a legacy field" \
  --option "Drop them: Simpler schema, but the values are lost"
```

A CLI's own question dialog is not available to a worker, because it runs without a screen.

The CLI's tool timeout can interrupt the wait. For Claude Code, raise it with `BASH_DEFAULT_TIMEOUT_MS=600000` before `bb run`. If the monitor stops, `ask` exits with an error; an answer that was already saved is still delivered.

## Model token usage

Only the worker CLI and your AI session use model tokens. Tickets, the Board, monitoring, audits, recovery, cleanup, and model sync do not.

- **Tokens** adds up every request, so the same context counts each time it is sent. Input includes cache reads and writes. Subagents are included when their logs are available.
- **Context** is what the main session held at its end: its last request and answer.
- **Launch flag** marks a model or effort taken from the command, and **requested** one taken from the assignment, until the CLI reports it.

### Cost

The Board shows the cost that the CLI reports. Codex and Antigravity report none, so bb_mini estimates it from the [official API prices](model-sync.md#prices).

An estimate is not a bill. It ignores subscriptions and batch, fast, or regional rates. **Estimate basis** in the run's activity names the source and date of the price, and says when the estimate may be low. The cost stays unknown when the model or a needed price is missing, or when a run used several models.

To use your own prices in USD per million tokens, add `.bb/telemetry-prices.json`. They take priority over the official ones:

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
| Waiting for your answer | The worker asked a question. |
| Worker may be stalled | The CLI has printed nothing for three minutes. |
| Long-running session | The attempt has run for at least 30 minutes. |
| Rate limit reported | The provider reported a rate or quota limit. |
| Monitor offline | No heartbeat for 30 seconds. The worker's state is unknown. |
| Interrupted | The worker ended on a signal or reported an interruption. |
| Worker exited with an error | The process returned a nonzero exit status. |
| Worker could not start | The command could not be launched. |
| Worker worktree issue | The worktree could not be created or verified. |
| Not monitored | The attempt has no monitor record. |

These notices describe the process, not the result. When quota stops the work, record `BLOCKED` with the reset time, then start another attempt later.

### Recover an offline monitor

The worker writes its output to files, so it can continue after its monitor stops. Select **Recover output** on the Board or run `./.bb/bb recover-trace T-1 1`. Add `--follow` to keep reading.

Recovery only reads output. It does not restart or stop the worker, and it cannot recover the exit code or apply the verdict. While the Board is running, it starts recovery on its own when the original process can still be identified.

## Audit what a CLI did

`bb audit` lists every model request and tool call with its tokens, duration, exit code, and output size, plus context, quota, and cost. The last column names the file and line that proves each row.

```sh
./.bb/bb audit T-1            # Latest attempt
./.bb/bb audit T-1 2 --json   # Every field, for scripts
./.bb/bb audit T-1 --collect  # Attempts run before collection was automatic
```

The Board shows the same data under **Worker activity → Audit**. The raw files are in `.bb/.telemetry/streams/T-1/H-1/`:

| File | Contents |
| --- | --- |
| `launch.json` | Exact command, prompt, and working directory |
| `stdout.log`, `stderr.log` | Everything the CLI printed, unmodified |
| `stdout.times` | When each line arrived |
| `session/` | The CLI's own session logs, including subagents |
| `manifest.json` | Size and SHA-256 of each file |

The audit compares the sum of the requests with the CLI's total, and marks files that changed since the run. The hashes are not signed, so they do not stop a deliberate edit of both.

What each CLI provides:

| | Codex | Claude Code | Antigravity |
| --- | --- | --- | --- |
| Tokens and time of each request | Yes | Yes | Yes |
| Model, effort, and context used | Yes | Yes | Yes |
| Context limit and quota | Yes | Yes | No |
| Cost | Estimate | Yes | Estimate |
| Reasoning text | Encrypted or omitted | Omitted or summarized | Summary |

Flags that turn off session logs, such as Codex `--ephemeral` and Claude Code `--no-session-persistence`, remove most of this detail.

## Privacy and limits

- **Raw files** in `streams/` are not redacted. They can hold secrets, full prompts, and account details. They have no size limit, stay on your machine, and are ignored by Git. Inspect them before sharing.
- **Traces** in `traces/`, and Board snapshots made from them, redact known secret patterns. This is best effort, so inspect them too.
- A trace keeps up to 4 MiB per attempt and 32 KiB per event. The Board marks anything that was cut.
- A CLI can leave actions out of its output, and Git evidence shows only the state at exit.

## Remove old logs

`bb prune` lists the raw logs of tickets merged more than 30 days ago. Add `--apply` to delete them permanently.

```sh
./.bb/bb prune
./.bb/bb prune --days 7 --apply
./.bb/bb prune T-1 --days 0 --traces --apply
```

`--traces` also removes the redacted traces. Usage totals, handoffs, and tickets are kept. Logs of unfinished tickets and running workers are never removed.
