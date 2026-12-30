# Tickets

A ticket describes the work. Each attempt at the work is a handoff, with the number `H-1`, `H-2`, and so on. The README shows [the flow of a ticket](../README.md#the-flow-of-a-ticket).

| State | Meaning |
| --- | --- |
| Ready | A worker can start |
| In Progress | An attempt is assigned or runs |
| In Review | The attempt passed and waits for your decision |
| Needs Work | The attempt failed, or you requested changes |
| Blocked | A worker found a blocker, or the ticket waits for another ticket |
| Done | The work is merged, closed without a merge, or cancelled |

## Create a ticket

```sh
./.bb/bb new T-1 \
  --title "Validate save files" \
  --description "Check a save before it replaces the current game state." \
  --acceptance "An invalid save does not change the active game." \
  --check "Run the save-file tests." \
  --allowed-file "src/save_loader.py" \
  --spec "docs/save-format.md" \
  --type bug --domain backend --difficulty easy
```

- A title, a description, and an acceptance criterion are necessary.
- To add more entries, repeat `--acceptance`, `--check`, `--allowed-file`, or `--attach`.
- `--type`, `--domain`, and `--difficulty` group similar work in [Performance](board.md#performance). The domains are `frontend`, `backend`, `full-stack`, `infrastructure`, `data`, and `general`. The difficulties are `easy`, `medium`, and `hard`.
- An ID has uppercase letters or digits, a hyphen, and a number, such as `T-1` or `UI-2`. The first character is a letter.

A worker must prove each acceptance criterion before it can report `PASS`. Write criteria that you can test. [How this works](worker-monitor.md#checks-and-proof) Allowed files and checks are only guidance for the worker. The Board shows changes that are not in the allowed files.

To edit a ticket, change its Markdown. Then run `./.bb/bb touch T-1` to record the time.

### Wait for another ticket

| Option | The ticket waits until | The worker starts from |
| --- | --- | --- |
| `--depends-on T-2` | T-2 is done | A branch that has the merge of T-2 |
| `--starts-from T-2` | T-2 passes | The commit of T-2, before its merge |

- A ticket can start from one ticket only.
- Merge T-2 first, because the later pull request also has the changes of T-2.
- To change a ticket, run `bb touch T-1 --starts-from T-2`. Use `none` to remove it.
- bb_mini refuses dependencies that make tickets wait for each other.

## Assign a worker

`bb run` assigns the ticket and starts the worker with one command. [Workers](worker-monitor.md#launch-a-worker)

To assign without a start:

```sh
./.bb/bb assign T-1 MODEL_ID-high --provider codex --model MODEL_ID --effort high --note "Start with the loader."
```

This command creates `.bb/handoffs/T-1/H-1.md`. A ticket has only one active attempt. The model and effort here are only a record. The flags of the worker command set them.

## Record a result

A monitored worker submits its own verdict with `bb report`. If it did not, select **Record result** [on the Board](board.md#record-a-missing-result), or use `bb result`:

```sh
./.bb/bb result T-1 1 PASS \
  --summary "An invalid save does not change the active game." \
  --check "Save-file tests passed." \
  --reference "https://github.com/OWNER/REPO/pull/12" \
  --evidence "https://example.com/test-report"
```

| Result | Necessary data | The ticket moves to |
| --- | --- | --- |
| `PASS` | Summary, check, evidence, and a pull request or commit | In Review |
| `FAIL` | Summary, and evidence if there is no recorded output | Needs Work |
| `BLOCKED` | Summary and `--blocker` | Blocked |

Evidence is a URL or a file in the evidence directory of the attempt. To see that directory, run `./.bb/bb evidence-dir T-1 1`. For a `PASS` from a worktree, commit the changes first.

bb_mini makes sure that the evidence exists. It does not know if the evidence is good. It adds a warning to a `PASS` if the worker made no commits or did not end correctly.

## Review and merge

Do these steps [on the Board](board.md#examine-and-merge), or use the commands.

To request changes:

```sh
./.bb/bb request-changes T-1 --attempt 1 --notes "Add a test for a save file that is not complete."
```

Then run the ticket again. The new handoff has a link to the last one.

To accept the work, merge the change with Git or GitHub. bb_mini then [records the merge](#merges-that-bb_mini-records). To record it now:

```sh
./.bb/bb done T-1 --merge-ref MERGE_COMMIT_SHA
```

For a monitored ticket, `done` makes sure that the target branch has the reviewed changes. For a GitHub.com project, it also uses `gh` to make sure that:

- the pull request in the report is merged and has the reviewed commit
- the CI checks of that commit are complete, and all required checks passed

If a check failed and the branch requires no checks, `done` refuses the merge. If the failure is not important, name each failed check:

```sh
./.bb/bb done T-1 --merge-ref MERGE_COMMIT_SHA --allow-failed-check "Lint"
```

If no CI ran, bb_mini records the merge, and the ticket shows that there was no CI.

If the worker made no commits, there is nothing to merge. This is usual for a test or research ticket. Examine the result, then close the ticket:

```sh
./.bb/bb done T-1 --no-merge
```

bb_mini refuses this command if the attempt has commits.

Then `done` deletes the worktree, the local branch, and the submitted evidence files. It keeps the handoffs and the telemetry.

- Local changes, commits that are not merged, or unknown evidence files stop the cleanup. Save what you need and run the command again.
- If only files that Git ignores remain, add `--discard-ignored` to delete them. Look for files such as `.env` first.
- bb_mini does not verify handoffs without a monitor, and it keeps their evidence.

### Merges that bb_mini records

Usually you do not run `done`. An open Board gets the target branch every five minutes and records the merges that it finds. `bb run` and `bb assign` do the same for the tickets that the new ticket waits for. Tickets that waited become **Ready**. They do not start automatically.

- If a check refuses the merge, the ticket shows the reason. If GitHub checks failed, you can select **Record with failed checks**.
- If a worktree has files that Git ignores, bb_mini records the merge and keeps the worktree. The card shows **Worktree kept**. Open the ticket and select [**Clean up**](board.md#clean-up).
- A ticket without commits has no merge. Examine it, then select **Close ticket**.

## Cancel a ticket

If a ticket is no longer necessary, select **Cancel ticket** on the Board, or run:

```sh
./.bb/bb cancel T-1 --reason "Replaced by T-4"
```

The ticket moves to **Done** with the label **Cancelled**. It does not count as done in the progress or in Performance. bb_mini keeps its handoffs, logs, and cost.

- `--clean` deletes its worktrees and the files in them that Git ignores. bb_mini keeps uncommitted work and branches with commits that are not merged on the remote. To delete a branch that stays, or a branch on GitHub, use [**Clean up**](board.md#clean-up) on the Board.
- `./.bb/bb cancel T-1 --undo` opens the ticket again.

Tickets that wait for a cancelled ticket stay **Blocked**, because they can need its work. If they do not, select **Stop waiting** in each one, or run:

```sh
./.bb/bb touch T-2 --drop-dependency T-1
./.bb/bb touch T-3 --starts-from none
```

## File format

Tickets and handoffs are Markdown files. One line of JSON metadata is between two `---` lines. You can edit the text below it. Use the Board or the CLI for assignments, results, reviews, and merges.
