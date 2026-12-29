# Tickets

A ticket describes the work. Each attempt at it is a handoff, numbered `H-1`, `H-2`, and so on.

| State | Meaning |
| --- | --- |
| Ready | Can be assigned |
| In Progress | An attempt is assigned or running |
| In Review | The attempt passed and waits for your review |
| Needs Work | The attempt failed, or you requested changes |
| Blocked | A blocker or an unfinished dependency |
| Done | The merge is recorded |

## Create a ticket

```sh
./.bb/bb new T-1 \
  --title "Validate save files" \
  --description "Check a save before replacing the current game state." \
  --acceptance "An invalid save leaves the active game intact." \
  --check "Run the save-file tests." \
  --allowed-file "src/save_loader.py" \
  --spec "docs/save-format.md" \
  --type bug --domain backend --difficulty easy
```

- A title, a description, and an acceptance criterion are required.
- Repeat `--acceptance`, `--check`, `--allowed-file`, or `--attach` for more entries.
- `--depends-on T-2` blocks the ticket until T-2 is done. The worker's starting point must then contain T-2's merge.
- `--starts-from T-2` blocks the ticket only until T-2 passes. Its workers then start from T-2's commit, before T-2 is merged. Set it on an existing ticket with `bb touch T-1 --starts-from T-2`, or remove it with `none`. A ticket can start from one ticket only. Merge T-2 first, because the later pull request also contains its changes.
- `--type`, `--domain`, and `--difficulty` group similar work in [Performance](board.md#performance). Domains are `frontend`, `backend`, `full-stack`, `infrastructure`, `data`, and `general`. Difficulties are `easy`, `medium`, and `hard`.
- An ID is uppercase letters or digits, starting with a letter, then a hyphen and a number: `T-1`, `UI-2`.

The worker must prove each acceptance criterion before it can report `PASS`, so write criteria that can be tested. [How this works](worker-monitor.md#checks-and-proof) Allowed files and checks guide the worker; bb_mini does not enforce them. The Board flags changes outside the allowed files.

To edit a ticket, change its Markdown, then run `./.bb/bb touch T-1` to record the time.

## Assign a worker

`bb run` assigns and launches in one command. [Workers](worker-monitor.md#launch-a-worker)

To assign without launching:

```sh
./.bb/bb assign T-1 worker-1 --provider codex --model MODEL_ID --effort high --note "Start with the loader."
```

This creates `.bb/handoffs/T-1/H-1.md`. A ticket has one active attempt at a time. Model and effort here are a record only; the worker command's own flags set them.

## Record a result

A monitored worker submits its own verdict with `bb report`. Use `bb result` when it could not:

```sh
./.bb/bb result T-1 1 PASS \
  --summary "An invalid save leaves the active game intact." \
  --check "Save-file tests passed." \
  --reference "https://github.com/OWNER/REPO/pull/12" \
  --evidence "https://example.com/test-report"
```

| Result | Requires | Ticket moves to |
| --- | --- | --- |
| `PASS` | Summary, check, evidence, and a pull request or commit | In Review |
| `FAIL` | Summary and evidence | Needs Work |
| `BLOCKED` | Summary and `--blocker` | Blocked |

Evidence is an HTTP(S) URL or a nonempty file in the attempt's evidence directory. `./.bb/bb evidence-dir T-1 1` prints that directory. A `PASS` from a worktree also requires its changes to be committed.

bb_mini checks that evidence exists, not that it proves the claim. It adds a warning to a `PASS` when the worker made no commits or did not end normally.

## Review and merge

To return a passing attempt:

```sh
./.bb/bb request-changes T-1 --attempt 1 --notes "Add coverage for a truncated save file."
```

Then run another attempt. The new handoff links to the previous one.

To accept it, merge the change with Git and record the merge. `done` fetches the target branch itself:

```sh
./.bb/bb done T-1 --merge-ref MERGE_COMMIT_SHA
```

For a monitored ticket, `done` first verifies that the reviewed changes are in the integration branch, including exact squash merges. For a GitHub.com project, the passing report must reference the pull request; `done` then uses `gh` to match the pull request and requires passing CI on the reviewed commit.

If the worker made no commits, as in a test or research ticket, there is nothing to merge. Close the ticket after your review:

```sh
./.bb/bb done T-1 --no-merge
```

bb_mini refuses this when the attempt has commits, including those continued from an earlier attempt.

After the ticket is closed, `done` removes the attempt's worktree, branch, and submitted evidence files. Handoffs and telemetry stay.

- Local changes, unmerged commits, or unreported evidence files stop the cleanup. Save what you need and run the same command again.
- If only files ignored by Git remain, add `--discard-ignored` to delete them. Check for files such as `.env` first.
- Handoffs that were never monitored are not verified. Their evidence is kept.

## File format

Tickets and handoffs are Markdown with one line of JSON metadata between two `---` lines. Edit the body freely, and use the CLI for assignments, results, reviews, and merges.
