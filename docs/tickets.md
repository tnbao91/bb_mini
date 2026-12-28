# Tickets and handoffs

Ticket creation time is recorded automatically. After editing ticket content directly, run `./.bb/bb touch T-1` to record the update time; the Board also uses recorded assignment, result, review, and merge times. Direct edits without this command are not timestamped. Older tickets can have unknown update or completion times.

Set optional `--type bug` and `--difficulty easy` on `bb new` to group comparable tickets on the Board. Difficulty accepts `easy`, `medium`, or `hard`. Without a label, the Board uses `unclassified`. For display and Performance grouping, legacy `small`, `normal`, and `large` values are read as `easy`, `medium`, and `hard` respectively; ticket files are not rewritten. Other existing labels remain separate.

Use `--domain frontend`, `backend`, `full-stack`, `infrastructure`, `data`, or `general` for the ticket's main work domain. Type, domain, and difficulty are independent labels; classify consistently. Changing them later changes how existing ticket evidence is grouped, and historical labels are not retained.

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

Use a prefix starting with an uppercase letter and containing only uppercase letters or digits, followed by a hyphen and a positive number without leading zeros. Examples include `T-1`, `T-1000`, and `UI-2`. The Board's default order sorts by prefix and then by number within each column.

The verification plan, allowed files, and attachment paths guide the worker. They do not run tests or enforce filesystem permissions.

## Assign a worker

```sh
./.bb/bb assign T-1 worker-1 \
  --provider codex --model MODEL_ID --effort high \
  --branch ticket/T-1 --note "Run the save-file tests."
```

`assign` is a shortcut for `start T-1 --worker worker-1`. It creates `.bb/handoffs/T-1/H-1.md`. An assignment can include `--attach` entries in addition to the ticket attachments. Pass the ticket and handoff paths to the worker.

Handoff IDs are scoped to their ticket. The `H-` prefix identifies the file as a handoff. The number is its attempt without leading zeros, such as `H-1.md`, `H-2.md`, or `H-10.md`. Pass the numeric value in commands that take an attempt number.

A ticket allows one active attempt at a time. Launch a previously assigned worker with `bb monitor`. Use `bb run` to assign and launch in one command. An assignment records model and effort as metadata. Use the model catalog to choose a model ID and pass its flags when you launch the worker. Set `--branch` to select the branch for the attempt's worktree. [Model catalog](model-sync.md) · [Worker monitoring](worker-monitor.md)

## Record a result

```sh
./.bb/bb result T-1 1 PASS \
  --summary "An invalid save leaves the active game intact." \
  --check "Save-file tests passed." \
  --reference "https://github.com/OWNER/REPO/pull/12" \
  --evidence "https://example.com/test-report"
```

`result` is a shortcut for `finish T-1 --attempt 1 --result PASS`. Use the active attempt number. Every result needs a summary.

A monitored worker normally submits its own verdict with `bb report` after running the checks. The monitor writes it to the handoff after the worker exits. Use `bb result` as a manual fallback when the worker could not report. A passing handoff still awaits review.

For a managed worktree, recording `PASS` requires committing the tracked changes and any new project files first. The handoff stores the verified commit. Keep review artifacts in the managed evidence directory.

| Result | Required details | Board state |
| --- | --- | --- |
| `PASS` | At least one reported check, evidence, and a PR or commit reference | In Review |
| `FAIL` | Summary of the failure and evidence | Needs Work |
| `BLOCKED` | A description in `--blocker` | Blocked |

Use `--branch`, `--reference`, repeatable `--check` and `--evidence`, or `--next-step` to record what the next worker needs. For local evidence, save files under the attempt's managed directory (`BB_EVIDENCE_DIR` in a monitored worker, or `./.bb/bb evidence-dir T-1 1` for a manual result), then pass their absolute path or path relative to that directory. HTTP(S) URLs are also accepted but are not fetched or verified by bb_mini. PASS and FAIL require at least one existing, nonempty managed file or URL. BLOCKED can be recorded without evidence when producing it is impossible; explain why.

This checks that a file exists and is nonempty, or that a URL is syntactically valid; it does not prove the artifact is relevant or that a check actually ran. The user reviews that evidence before deciding whether to merge.

On the live Board, the handoff shows local screenshots and supported videos, plus links to other evidence. Local files are not embedded in exported snapshots. Review evidence before merging. After a monitored ticket's merge is verified and all worktree cleanup succeeds, bb_mini removes only submitted files in the attempt's managed evidence directory and records the cleanup in its handoff. Unexpected or unreported files block evidence cleanup for inspection. External URLs and project files are never removed. For manually recorded, unmonitored handoffs, bb_mini does not verify the merge and therefore retains managed evidence for manual review and cleanup.

## Review and merge

To return a passing handoff for changes:

```sh
./.bb/bb request-changes T-1 --attempt 1 \
  --notes "Add coverage for a truncated save file."
```

The attempt keeps its original result and the ticket moves to Needs Work. After a failed or blocked attempt or requested changes, use `assign` again when work can resume. The new handoff links to the previous one.

After reviewing and merging the change in your Git workflow, fetch the target branch if necessary, then record the merge commit:

```sh
./.bb/bb done T-1 --attempt 1 --merge-ref MERGE_COMMIT_SHA
```

The optional `--attempt` pins the operation to the handoff you reviewed. For a monitored ticket, bb_mini verifies the worker's reviewed changes against a commit on the integration branch or its fetched upstream. Exact squash merges can also be verified. If the reviewed worktree still exists, tracked changes or untracked project files there must be resolved before bb_mini records **Done**. Worktree and evidence cleanup follow merge recording. Handoffs and telemetry are retained, and older evidence in a worker checkout can be archived. A remaining worktree with local files, ignored files, or unmerged branch commits stays in place. After preserving those files or commits, repeat the command with the same merge SHA to retry cleanup.

Handoffs without a managed worker worktree can record a descriptive merge reference.

For a GitHub.com integration remote, include the full pull request URL in the worker's passing report. When recording the merge, bb_mini uses an authenticated GitHub CLI (`gh`) to match the PR repository, branches, reviewed head, and merge SHA. It reads check runs and commit statuses for the exact reviewed SHA and requires at least one successful result. Pending, failed, or canceled results block cleanup. The ticket retains the verified PR, review decision when available, and CI outcomes. Git projects without a GitHub integration remote use local Git merge verification.

## File format

Tickets and handoffs are Markdown with a single-line JSON metadata object between two `---` lines. Edit the Markdown body for notes and use the CLI for assignments, outcomes, reviews, and merge records. The [board](board.md) reads these files and shows the newest handoff first.
