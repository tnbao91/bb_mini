# Board

Run the live Board from the root of a project:

```sh
./.bb/bb serve
```

Open the address that it prints. The usual address is [http://127.0.0.1:8765](http://127.0.0.1:8765). If a different Board uses that port, bb_mini uses the next free port. To select a port, add `--port 9000`.

To stop the Board, press Ctrl+C, or run this command in the project. Workers continue to run:

```sh
./.bb/bb serve --stop
```

The Board has three tabs: **Tickets**, **Workers**, and **Performance**. The number near **Workers** is the number of workers that need you. The title of the browser tab also shows it.

You do all steps on the Board, from the start of a worker to the merge. Only the CLI or an AI session can create a ticket or change its text.

### Go to a different project

Select the project name at the top left to see your open Boards. The list shows the bb_mini version of each Board and the number of workers that need you. Select a project to open its Board.

The list contains only Boards that run bb_mini 1.2.0 or later. Each Board writes a small file with its project path and port in `~/.local/state/bb_mini/boards/`, or below `XDG_STATE_HOME`. The Board deletes this file when it stops.

## Tickets

The Board groups the tickets by state. A colored line on a card tells you why the ticket needs attention. [The first ticket in a group](#what-to-do-first) is usually the best one to do next. **Done** shows five tickets until you select **Show all**.

You can search by ID, title, type of work, or worker. Select **Board** or **List** to change the layout.

### What to do first

You can run all tickets in **Ready** now. A ticket that must wait is in **Blocked**, and its card shows the ticket that it waits for.

In **Ready**, **In Review**, and **Needs Work**, the first ticket is the one that the most other tickets need, directly or through others. If this number is equal, **Ready** shows the lower ID first, and the other two show the last updated ticket first. **In Progress**, **Blocked**, and **Done** always show the last updated ticket first.

The cards show these links until the ticket is done:

| On the card | Meaning |
| --- | --- |
| **Waiting for T-2 to merge** | The ticket depends on T-2, which is not done |
| **Waiting for T-3 to pass** | The ticket starts from T-3, which has no `PASS` |
| **Needed by T-4, T-6** | T-4 and T-6 need the work of this ticket |
| **Starts from T-3** | The worker gets the code of T-3, which is not merged. Merge T-3 first |

Open a ticket to see all its links in **Starts from**, **Depends on**, and **Needed by**, with the state of each ticket. Select an ID to go to that ticket. If the description names a ticket that is not declared, a message tells you. [How to declare a link](tickets.md#wait-for-another-ticket)

![A ticket in Ready that two other tickets need, with a link to each of them](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/links.png)

### Buttons in a ticket

Open a ticket to see its buttons below **Next step**. The cards on the Board have no buttons.

| Button | When you see it | Result |
| --- | --- | --- |
| **Run** | Ready, Needs Work, or Blocked by the last attempt | [Starts a worker](#run-a-ticket) |
| **Send answer** | A worker has a question | The worker gets your answer and continues |
| **Stop worker** | A worker runs | The worker stops, and bb_mini keeps its logs |
| **Record result** | No monitor follows the worker, and there is no result | The ticket moves to Needs Work or Blocked, and you can run it again |
| **Merge pull request** | In Review, with a GitHub pull request | [Merges the work on GitHub](#examine-and-merge) |
| **Request changes** | In Review | The ticket moves to Needs Work, and the next worker reads your text |
| **Open pull request** | In Review, with a GitHub pull request | Opens GitHub in a new tab |
| **Check for a merge now** | In Review | Records a merge that you made on GitHub or with Git |
| **Record with failed checks** | In Review, after a merge on GitHub with failed checks | The ticket moves to Done, and shows these checks |
| **Close ticket** | In Review, without commits | The ticket moves to Done without a merge |
| **Stop waiting for T-1** | The ticket waits for a ticket that was cancelled or deleted | Removes that dependency |
| **Cancel ticket** | Ready, In Review, Needs Work, or Blocked | The ticket moves to Done as Cancelled |
| **Reopen ticket** | The ticket was cancelled | The ticket goes back to its last state |
| **Clean up** | Done, and a worktree or a branch on GitHub stays | [Deletes what you select](#clean-up) |
| **Copy worktree path** | The worktree of the last attempt is there | Copies the path, so that you can try the work |

### Run a ticket

1. Open a ticket and select **Run**.
2. Select the CLI, the model, and the effort. The browser remembers your last selection.
3. Make sure that **Start from** is correct. bb_mini sets the [usual starting point](worker-monitor.md#starting-point).
4. If necessary, write a note. The note goes into the handoff of this run only.
5. Select **Run worker**. The worker continues to run if you stop the Board.

- The list shows the installed CLIs and the models of the last [sync](model-sync.md). If a model is not in the list, select **Sync models**.
- **Start from** also shows tickets with commits that are not merged, with their state, such as `T-3 H-1 (blocked, not merged)`.
- If the description names one of these tickets, bb_mini does not select a starting point. Select the ticket or the main branch.
- The dialog shows a warning if the starting point does not have code that the ticket needs. You cannot start without the merge of a ticket in `--depends-on`.
- If you run a ticket again, the dialog can delete the old worktrees. It shows their size and the files that Git ignores. [What bb_mini keeps](worker-monitor.md#old-worktrees)
- The worker gets [full permission](worker-monitor.md#worker-permissions). To use narrower permissions or your own prompt, use `bb run`.

![The Run dialog with the work of a blocked ticket as the starting point](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/start-from.png)

### Examine and merge

1. Open a ticket in **In Review**. Read the proof, the checks, and the evidence.
2. To examine the code, select **Open pull request** or **Copy worktree path**.
3. Select **Merge pull request** to accept the work, or **Request changes** to send it back.

**Merge pull request** changes the target branch on GitHub. The dialog shows the pull request, the branch, and the merge methods that the repository permits. You cannot merge if:

- the pull request is a draft, is closed, or has conflicts
- the pull request does not have the commit that the worker submitted
- a CI check continues to run
- a CI check failed that the branch requires
- the branch rules or a necessary review prevent the merge

Some checks are not important for a merge. bb_mini uses the required checks of the target branch on GitHub to know this:

| Check that failed | Result |
| --- | --- |
| The branch requires it | You cannot merge |
| The branch requires other checks | The dialog shows a warning, and you can merge |
| The branch requires no checks | You must select **Merge with failed checks** for this merge |

The ticket shows the checks that failed. To avoid this decision, set the [required checks](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches#require-status-checks-before-merging) of the branch on GitHub.

If no CI ran on the commit, the dialog shows a warning, and you can merge. Examine the checks of the worker first.

bb_mini uses your `gh` account. It does not bypass the branch rules. The dialog can also [delete the worktree and the branch](#clean-up).

If the work is based on a ticket that is not merged, the dialog tells you to merge that ticket first. If you do not, the merge also includes the changes of that ticket.

If you merge on GitHub or with Git, the Board finds the merge in five minutes or less. Select **Check for a merge now** if you do not want to wait. [How bb_mini records a merge](tickets.md#merges-that-bb_mini-records)

**Request changes** has two buttons. **Save** records your text. **Save and run again** also opens the Run dialog.

### Record a missing result

Sometimes a worker stops without a result, for example after a restart of the computer. The ticket then stays in **In Progress**.

1. Make sure that the worker does not run.
2. Open the ticket and select **Record result**.
3. Select **Blocked** or **Failed**, and write what occurred.
4. Select **Record result**, or **Save and run again**.

![The Record a result dialog with the result, the cause, and the button Save and run again](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/record-result.png)

bb_mini refuses the result if the worker process continues to run. You cannot record `PASS` on the Board. Use [`bb result`](tickets.md#record-a-result) for that.

### Clean up

A ticket can leave worktrees and branches on your computer, and branches on GitHub. You can delete them in three places:

- **When you finish the ticket.** The dialogs of **Merge pull request**, **Close ticket**, and **Cancel ticket** show what stays.
- **For one ticket in Done.** Open it and select **Clean up**.
- **For all tickets in Done.** Select **Clean up** next to the search field. The button shows only if there is something to delete.

![The list of what finished tickets left, with options to delete each worktree and each branch on GitHub](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/clean-up.png)

bb_mini selects the items of merged and closed tickets for you, but not these:

| Not selected | Why |
| --- | --- |
| Each item of a cancelled ticket | You possibly need the work later |
| A worktree with a file that looks private, such as `.env` | You possibly need the file |
| A branch with commits that are not merged | It can be the only copy |

- After a merge or **Close ticket**, bb_mini deletes a worktree without ignored files automatically. If a worktree has ignored files, such as build folders, the dialog shows their names and the size.
- If you delete the worktree of a merged or closed ticket, bb_mini also deletes its local branch and the evidence files of the worker. It keeps the records.
- If you delete the worktree of a cancelled ticket, bb_mini also deletes its local branch if the work is merged. If the work is not merged, bb_mini keeps the branch, and the ticket shows the reason. You can then delete the branch with **Clean up**.
- bb_mini gets the target branch from the remote before it decides if work is merged. You do not have to pull. It also finds work that GitHub merged as a squash or a rebase.
- bb_mini deletes a branch on GitHub only if it still has the commit that you saw. It keeps a branch if an open pull request goes into it.
- If you delete the branch of an open pull request, GitHub closes that pull request. The dialog tells you this.
- bb_mini shows only branches that it named. It does not show a branch that you selected with `--branch`.
- A card in **Done** shows **Worktree kept**, **Branch kept on GitHub**, or **Branch kept on this computer** until you delete them. This is also the result if you merge on GitHub.

### Cancel or release a ticket

Select **Cancel ticket** and write a reason. bb_mini keeps the records. You can also delete the worktrees and the branches on GitHub, but the dialog does not select them for you.

![The Cancel dialog with a reason and an option to delete the old worktree](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/cancel.png)

If a ticket waits for a cancelled ticket, open it and select **Stop waiting**. [What bb_mini keeps](tickets.md#cancel-a-ticket)

### Ticket details

- **Next step** tells you what to do now.
- **Attempts** shows each handoff, with the last one first. It shows the verdict, your feedback, the proof, the checks, the evidence, and the use of the model.
- **Ticket** shows the description, the acceptance criteria, and the other text of the ticket.

**Worker report staged · not applied** shows a verdict that is not in the handoff yet. If the monitor refused the verdict, the details show the reason.

**Evidence** shows links, pictures, and videos. After a verified merge and cleanup, bb_mini deletes the evidence files that the worker submitted. It does not delete external links or project files. Examine the evidence before you merge.

## Workers

The top of **Workers** shows the time that your workers used:

| Value | Meaning |
| --- | --- |
| **Running now** | The number of workers that run |
| **Today**, **Last 7 days** | The time, the number, the tokens, and the cost of the runs that started in this period. If two workers run together, bb_mini adds the time of both |
| **Usual run** | The median time of all completed runs |

Below that, **Workers** shows the last handoff of each ticket in three groups: **Needs attention**, **Running**, and **Finished**. Each worker shows when it started, how long it ran, its tokens, and its cost. If a ticket has more than one run, you also see the total of all its runs. A question shows how long it has waited for you.

The cost comes from the CLI. If the CLI does not report a cost, bb_mini calculates an **estimate** from the standard API prices when the run ends. It is not a bill. A dash or no value means that the data is unknown. `$3.20 for 5 of 7 runs` means that two runs have no known cost.

- **A question:** select an option to send it immediately, or write an answer and select **Send answer**.
- **Stop worker:** the monitor records the last telemetry. If the worker does not stop in ten seconds, the monitor forces it to stop.
- **Recover output:** use this when a monitor is offline. bb_mini reads the available output and continues to follow it. This does not start or stop the worker, and it does not find the result.

![A ticket with a worker question, two choices, and a field for a different answer](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/question.png)

## Worker activity

Open **Worker activity** in an attempt to see what the CLI did. Close it and open it again to see newer events. It shows the last 40 events and a link to the full log.

- **Worth checking** shows long operations, repeated failures, and changes that are not in **Allowed Files**. Read the events before you act on a signal.
- **Steps** shows the commands and tool calls in order, with their failures and times.
- **How this was measured** shows the exact usage, the basis of the cost, and the file scope.
- **Audit** shows the data of the [audit](worker-monitor.md#audit-what-a-cli-did).
- **Code changes** shows the Git status and the diffs at the end of the run.
- **Raw events** shows the original JSON. You can search it, filter it, or copy it.

If a finish event is missing, the time of that step is unknown. Limits on size and the removal of secrets also apply here.

## Performance

Performance shows the totals of a period, one row for each model, and the last runs. Select a type of work to compare models on similar tickets.

- **Models** shows the completed tickets, and the median time, context, tokens, and cost of one run. The bars compare the models in a column.
- **Runs** shows each monitored attempt. **Notes** tells you about failed tool calls, a full context, or incomplete usage.

**Context** is the size of the main session at its end. **Tokens** is the total input and output of all requests. The same context counts again in each request. A dash means that the CLI did not give the value.

A ticket is completed when bb_mini records its merge. The judged tickets are the completed tickets, the failed tickets, and the tickets with requested changes. A ticket with more than one configuration appears only in **Runs**.

### Recommendations

A model gets the label **Recommended** for one type of work if all these conditions are true for the last 180 days:

- It has 20 or more judged tickets and 10 or more completed tickets.
- 80% or more of the judged tickets are completed, and the cost is known for 80% of them.
- Its median cost is 20% or more below the next model, and the cost ranges do not overlap.
- The CLI or the launch flags confirm the model and the effort, and a [catalog](model-sync.md) of the last 30 days contains them.

To see why there is no recommendation, or to use the result in a script:

```sh
./.bb/bb performance --type bug --domain frontend --difficulty easy
```

The result is `selected`, `review`, or `insufficient`. Costs are estimates by default. Add `--cost-basis reported` to use the costs that the CLI reports. Use `--since`, `--until`, `--all-time`, and `--details` to select the tickets. The result describes past runs only, and small samples can be incorrect.

To change the limits, add values to `.bb/performance-policy.json`. These are the default values:

```json
{"evaluated": 20, "completed": 10, "quality": 0.8, "cost_coverage": 0.8, "cost_gap": 0.2, "catalog_max_age_days": 30, "recent_days": 180}
```

## Updates, times, and theme

The Board updates every 60 seconds, and when a worker changes its state. The refresh button updates it immediately. The Board keeps open details and answers that you did not send.

Times use the time zone of your browser. Without scripts, they are in UTC. If you change a ticket file, run `bb touch T-1` to record the time.

If the Board cannot read a ticket, it shows the ID above the columns. Correct the Markdown of that ticket.

The Board opens in the dark theme. The sun button selects the light theme, and the moon button selects the dark theme.

## Export a snapshot

```sh
./.bb/bb board --output board.html
```

The snapshot is one HTML file that you can read offline. It shows commands instead of buttons. It contains the recorded traces, so it can be large and contain sensitive data. To omit them, add `--no-activity`. It does not contain the evidence files.
