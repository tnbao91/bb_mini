# Tickets and handoffs

Ticket creation time is recorded automatically. After editing ticket content directly, run `./.bb/bb touch T-1` to record the update time; the Board also uses recorded assignment, result, review, and merge times. Direct edits without this command are not timestamped. Older tickets can have unknown update or completion times.

Set optional `--type bug` and `--difficulty small` on `bb new` to group comparable tickets on the Board. Without a label, the Board uses `unclassified`.

Run the examples from the root of a project with [bb_mini installed](installation.md).

## Create a ticket

```sh
./.bb/bb new T-1 \
  --title "Validate save files" \
  --description "Check a save before replacing the current game state." \
  --acceptance "An invalid save leaves the active game intact." \
  --check "Run the save-file tests." \
  --allowed-file "src/save_loader.py" \
  --allowed-file "tests/test_save_loader.py" \
  --spec "docs/save-format.md"
```

`new` writes `.bb/tickets/T-1.md`. A title, description, and acceptance criterion are required. Repeat `--acceptance`, `--check`, `--allowed-file`, or `--attach` for multiple entries. Use `--depends-on T-1` when a different ticket depends on an existing ticket. Dependencies must be done before assignment.

Use a prefix and a positive number without leading zeros for ticket IDs. For example, `T-1`, `T-2`, `T-999`, and `T-1000` are valid. The board sorts by prefix and then by number within each column.

The verification plan, allowed files, and attachment paths guide the worker. They do not run tests or enforce filesystem permissions.

## Assign a worker

```sh
./.bb/bb assign T-1 worker-1 \
  --provider codex --model MODEL_ID --effort high \
  --branch ticket/T-1 --note "Run the save-file tests."
```

`assign` is a shortcut for `start T-1 --worker worker-1`. It creates `.bb/handoffs/T-1/H-1.md`. An assignment can include `--attach` entries in addition to the ticket attachments. Pass the ticket and handoff paths to the worker.

Handoff IDs are scoped to their ticket. The `H-` prefix identifies the file as a handoff. The number is its attempt without leading zeros, such as `H-1.md`, `H-2.md`, or `H-10.md`. Pass the numeric value in commands that take an attempt number.

A ticket allows one active attempt at a time. An assignment records model and effort as metadata. Use the [model catalog](model-sync.md) to choose a model ID and pass its flags when you [launch the worker](worker-monitor.md). Set `--branch` to select the branch for the attempt's [worktree](worker-monitor.md#worker-worktrees).

## Record a result

```sh
./.bb/bb result T-1 1 PASS \
  --summary "An invalid save leaves the active game intact." \
  --check "Save-file tests passed." \
  --reference "https://github.com/OWNER/REPO/pull/12"
```

`result` is a shortcut for `finish T-1 --attempt 1 --result PASS`. Use the active attempt number. Every result needs a summary.

A monitored worker normally submits its own verdict with `bb report` after running the checks. The monitor writes it to the handoff after the worker exits. Use `bb result` as a manual fallback when the worker could not report. A passing handoff still awaits review.

| Result | Required details | Board state |
| --- | --- | --- |
| `PASS` | At least one reported check and a PR or commit reference | In Review |
| `FAIL` | Summary of the failure | Needs Work |
| `BLOCKED` | A description in `--blocker` | Blocked |

Use `--branch`, `--reference`, repeatable `--check` and `--evidence`, or `--next-step` to record what the next worker needs.

## Review and merge

To return a passing handoff for changes:

```sh
./.bb/bb request-changes T-1 --attempt 1 \
  --notes "Add coverage for a truncated save file."
```

The attempt keeps its original result and the ticket moves to Needs Work. After a failed or blocked attempt or requested changes, use `assign` again when work can resume. The new handoff links to the previous one.

After reviewing and merging the change in your Git workflow, fetch the target branch if necessary, then record the merge commit:

```sh
./.bb/bb done T-1 --merge-ref MERGE_COMMIT_SHA
```

For a monitored ticket, bb_mini verifies the worker's reviewed changes against a commit on the integration branch or its fetched upstream. It records **Done**, retains handoffs and telemetry, archives attached files from a clean worker checkout, and removes the ticket's clean, verified local worktrees and branches. Exact squash merges can also be verified. A worktree with local changes, untracked or ignored files, or unmerged branch commits stays in place. After preserving those files or commits, repeat the command with the same merge SHA to retry cleanup. A queued ticket holds its position until cleanup succeeds.

Handoffs without a managed worker worktree can record a descriptive merge reference.

For a GitHub.com integration remote, include the full pull request URL in the worker's passing report. When recording the merge, bb_mini uses an authenticated GitHub CLI (`gh`) to match the PR repository, branches, reviewed head, and merge SHA. It reads check runs and commit statuses for the exact reviewed SHA and requires at least one successful result. Pending, failed, or canceled results block cleanup. The ticket retains the verified PR, review decision when available, and CI outcomes. Git projects without a GitHub integration remote use local Git merge verification.

## File format

Tickets and handoffs are Markdown with a single-line JSON metadata object between two `---` lines. Edit the Markdown body for notes and use the CLI for assignments, outcomes, reviews, and merge records. The [board](board.md) reads these files and shows the newest handoff first.
