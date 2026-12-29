# Board

Run the live board from the root of an installed project:

```sh
./.bb/bb serve
```

Open the address it prints. It is [http://127.0.0.1:8765](http://127.0.0.1:8765), or the next free port when another project's Board has that one. Add `--port 9000` to choose a port yourself.

To stop the Board, press Ctrl+C, or run this from any terminal in the project. Workers keep running:

```sh
./.bb/bb serve --stop
```

The Board shows the work, starts workers on **Ready** tickets, and answers them. You create tickets and record merges with the CLI or an AI session.

The Board has three tabs: **Tickets**, **Workers**, and **Performance**. The number beside **Workers**, repeated in the browser tab title, counts the workers that need you.

### Switch between projects

Select the project name at the top left to list your open Boards, with each one's bb_mini version and the number of workers that need you. Select a project to go to its Board; it opens on **Workers** when one needs you. A number beside the project name counts the workers that need you in the other projects.

Only running Boards from bb_mini 1.2.0 or later are listed. To find each other, they keep a small file with the project's path and port in `~/.local/state/bb_mini/boards/`, or under `XDG_STATE_HOME`. It is removed when the Board stops.

## Tickets

Tickets are grouped by status. A colored line on a card says why it needs attention, such as review feedback, a blocker, an unfinished dependency, or a worker question. **Ready** follows ticket order; the other groups show the most recently updated ticket first. **Done** shows the latest five until you select **Show all**.

Search by ID, title, kind of work, or worker. Switch between **Board** and **List** at any time; narrow screens start in **List**.

### Run a ticket

Open a ticket that is **Ready**, **Needs Work**, or **Blocked** by its last attempt, and select **Run** under **Next step**. Choose the CLI, model, and effort, then select **Run worker**. bb_mini builds and runs the command. The ticket moves to **In Progress** and the worker appears under **Workers**. It keeps running if you stop the Board.

- The list shows the installed CLIs and the models from the last [model sync](model-sync.md). After a sync, reload the page.
- The first time, you choose the model yourself. The browser then remembers your last choice.
- **Start from** is already set to the [right starting point](worker-monitor.md#starting-point): the ticket this one builds on, the previous attempt's work, or the main branch. The dialog warns you if you pick one without the code that the ticket needs, and does not start without the merge of a ticket it depends on. It also points out tickets that the description names but the ticket does not declare.
- When you run a ticket again, the dialog offers to delete the old worktrees and shows their size and the ignored files in them. [What is kept](worker-monitor.md#old-worktrees)
- The worker gets [full permission](worker-monitor.md#worker-permissions), as with the documented commands. For narrower permissions or your own prompt, use `bb run`.
- If the worker cannot start, the dialog says why. A ticket that waits for another ticket has no **Run** button.

### Cancel or release a ticket

Open a ticket that has no running worker and select **Cancel ticket** to close it with a reason. A cancelled ticket has **Reopen ticket**. If a ticket waits for one that was cancelled or no longer exists, select **Stop waiting**. [What is kept](tickets.md#cancel-a-ticket)

### Ticket details

Open a ticket to see:

- **Next step**: what to do now, with the `bb` command to copy. Replace the words in capitals, such as `COMMIT`, before you run it.
- **Attempts**: every handoff, newest first and open. Each shows its verdict, summary, your feedback, the proof of each acceptance criterion, the checks bb_mini recorded with their output, change, evidence, and the run's model, time, context, tokens, and cost. The totals of all attempts appear when there are two or more, and include failed and blocked ones.
- **Ticket**: the description, acceptance criteria, and other sections of the Markdown record.

**Worker report staged · not applied** shows a submitted verdict that has yet to be recorded in the handoff. If the monitor rejected it, the details show the recorded reason and how to recover.

**Evidence** shows submitted links and previews managed local screenshots and supported videos on the live Board. Other managed files open or download through their link. Local evidence is not embedded in exported snapshots. After a verified merge and successful worktree cleanup, submitted managed files are removed and the handoff records that cleanup. Unreported files block cleanup, and external links and project files are never deleted. Review the evidence before merging.

## Workers

**Workers** shows the latest handoff of each assigned ticket in three groups: **Needs attention**, **Running**, and **Finished**.

When a monitored worker runs `bb ask`, its question appears here as **Waiting for your answer**. Select one of the offered options, which sends it at once, or write an answer and select **Send answer**. The status stays **Answer sent** until the worker receives it. The exchange is also kept in the attempt.

Use **Stop worker** and confirm to stop that worker process. The monitor records the final telemetry, and waits up to ten seconds before forcing an unresponsive worker to stop. The run is marked interrupted, and its logs and any submitted report are kept. An offline monitor, or one started with an older release, has no stop button.

When a monitor is offline, **Recover output** makes a separate snapshot of the available stdout. When the process identity is available, it also starts a replacement trace monitor to follow the output. It does not restart or stop the worker, recover its exit code, or determine its outcome; inspect the process and the staged report before taking manual action.

## Worker activity

Open **Worker activity** in an attempt to see what the CLI did. The live Board loads it when opened; close and reopen it to see newer events. It shows the latest 40 trace events and links to the full log.

- **Worth checking** lists operations and gaps of at least 30 seconds, repeats of a command with the same failure, and changes outside **Allowed Files**. Follow the event links before you act on a signal.
- **Steps** lists commands and tool calls in order, with failures and time. Paths inside the worktree or `.bb` are shortened. The numbers open the captured events.
- **How this was measured** has the exact usage, its cost basis, and the file scope saved at launch. Provider-reported durations are used when available; otherwise the time runs between the received start and end events. Parallel tools count once.
- **Audit** has the context, quota, requests, and tool counts from the [audit](worker-monitor.md#audit-what-a-cli-did).
- **Code changes** has the Git status and diffs captured at the end of the run.
- **Raw events** has the original JSON. Search it, filter it by type, or copy a block.

A missing finish event leaves a step's duration unknown. An attempt without a saved scope says so. Capture limits, recovery notices, and redaction still apply.

Code is highlighted by the bundled highlight.js, which also works offline. Unknown languages and blocks over 64 KiB stay plain text.

## Performance

The Performance view shows totals for the chosen period, one row for each model, and the latest runs. Choose a kind of work to compare models on similar tickets.

- **Models** shows completed tickets and the median time, context, tokens, and cost of one run. Bars compare models within a column.
- **Runs** lists every monitored attempt. **Notes** appears only when something needs attention, such as failed tool calls, a context at least 70% full, or incomplete usage. Open a run for its full activity and audit.

**Context** is what the main session held at its end. **Tokens** is all input and output across every request, so it counts the same context again each time it is sent. The line below it shows how much of that was read from cache and how much the model wrote. A dash means the CLI did not provide the value. Context and quota come from the [audit](worker-monitor.md#audit-what-a-cli-did). For attempts run before it was automatic, use `bb audit T-1 --collect` while the CLI still has its session log.

A ticket is completed when its merge is recorded. Judged tickets are the completed ones plus those that failed or were returned for changes. Tickets that used several configurations or unknown settings appear only under **Runs**.

### Recommendations

A model is marked **Recommended** for one kind of work when it has, within the last 180 days:

- at least 20 judged and 10 completed tickets
- at least 80% of judged tickets completed, and a known cost for 80% of them
- a median cost at least 20% below the next model, with cost ranges that do not overlap
- a model and effort confirmed by the CLI or by launch flags, and listed in a [catalog](model-sync.md) no older than 30 days

To see why no model is recommended, or to use the result in a script:

```sh
./.bb/bb performance --type bug --domain frontend --difficulty easy
```

It returns `selected`, `review`, or `insufficient`. Costs are estimates by default; add `--cost-basis reported` for costs reported by the CLI. `--since`, `--until`, `--all-time`, and `--details` select the tickets to include. Treat the result as a description of past runs: tickets differ, and small samples mislead.

To change the limits, add any of these to `.bb/performance-policy.json`. The values shown are the defaults:

```json
{"evaluated": 20, "completed": 10, "quality": 0.8, "cost_coverage": 0.8, "cost_gap": 0.2, "catalog_max_age_days": 30, "recent_days": 180}
```

## Refresh, times, and theme

The Board refreshes every 60 seconds, and **Workers** every five seconds while it is open. The refresh button updates it at once. Open details and a half-written answer are kept.

Times, including those in worker activity, use your browser's time zone. With scripts off they stay in UTC. Direct edits to a ticket file count as an update only after `bb touch T-1`.

If a ticket cannot be read, the Board lists its ID above the columns. Fix its Markdown to bring it back.

The Board opens in dark theme. The sun button at the top right switches to light, and the moon button back to dark. The browser remembers the choice for all your Boards.

## Export a snapshot

```sh
./.bb/bb board --output board.html
```

The snapshot is one HTML file that works offline. It contains the captured traces, so it can be large and hold sensitive data. Add `--no-activity` to leave them out. Evidence files are not included.
