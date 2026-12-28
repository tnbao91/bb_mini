# Board

Run the live board from the root of an installed project:

```sh
./.bb/bb serve
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). To use another port, run `./.bb/bb serve --port 8766`. From the bb_mini source checkout, use `./bb serve`.

Use **Tickets** to search by ID, title, or worker and filter by status or ticket type. Select **Awaiting review** or **Blocked** in the summary to filter the tickets by that status. Switch between **Board** and **List** at any time. Narrow screens start in **List**.

Open a ticket to see its newest handoff, verdict, checks, evidence, and ticket record in the side panel. Monitored attempts include process status, usage, cost when available, and recent worker events. The live Board links to the full timeline. Ticket totals include failed and blocked attempts and show telemetry coverage. Links from **Worker monitors** and **Performance** open the matching handoff.

Open **Performance** to compare provider, model, and effort for each type and difficulty. Filter by provider, ticket type, difficulty, or, on the live Board, by run start date in UTC. The table shows sample size, outcomes, first-pass rate, median and p90 duration, usage and cost coverage, and the contributing handoffs.

The visible tab refreshes every **60 seconds**. Use **Refresh** to read the local records immediately.

If a ticket or one of its handoffs cannot be read, the board lists the ticket ID above the columns. Fix the Markdown record to put its card back on the board.

## Worker monitors

**Worker monitors** shows the latest handoff for each assigned ticket. Use **Active**, **Needs attention**, or **Ended** to focus the list. On the live Board, this view refreshes every five seconds while open and visible.

Use **Stop worker** and confirm to stop the selected worker process and close its monitor after it records the final telemetry. The monitor requests termination and waits up to ten seconds before forcing an unresponsive worker to stop. A stop leaves the process marked interrupted and keeps its logs and any worker report already submitted. An offline monitor or a monitor started with an older release has no stop button. When a monitor is offline, **Recover available trace** makes a separate snapshot of the available stdout and, when process identity is available, starts a replacement trace monitor to follow it. It does not restart or stop the worker, recover its exit code or determine its outcome; inspect the process and staged report before taking manual action.

### Ticket queue

On the live Board, open **Worker monitors** and add tickets to **Ticket queue**. Set the order with **Move up** and **Move down**. Set the provider, worker name and optional catalog model and effort for the queue; each ticket can override its provider, model and effort. Blank model and effort use the CLI defaults. Sync options with `bb models` before selecting them. The queue checks dependency order and catalog selections on the server. It uses the provider CLI on the Board server's PATH and the provider's full-permission flag. Use `bb monitor` directly when an existing handoff has incompatible settings or needs a narrower permission mode.

While a queue is running, edit, reorder, add or remove waiting entries. These changes affect queue configuration only, not the ticket records. **Pause queue** prevents the next launch while the current worker continues; **Continue queue** resumes when review and dependencies allow it. **Cancel queue** removes waiting entries and allows the current worker to finish; it does not delete the tickets or stop the worker. The current worker's verdict remains available for review. The Board persists these decisions across restarts.

The queue launches one worker at a time in a [dedicated worktree and branch](worker-monitor.md#worker-worktrees). After the worker reports **PASS**, the ticket enters **In Review** and the queue displays **Awaiting merge**.

After reviewing and merging the PR, fetch its target branch if necessary and enter the merge commit SHA in **Record merge**, or use [`bb done`](tickets.md#review-and-merge). GitHub.com projects also verify the PR and CI on the reviewed commit. The Board records **Done** and cleans the ticket's local worker worktrees and branches. The next worker starts from the verified merge commit, even when the project checkout is behind. If you request changes, the queue holds the same ticket for retry.

If cleanup finds local files or commits outside the verified merge, the queue pauses. Preserve the work and use **Retry ticket** to retry cleanup. The next ticket waits until cleanup succeeds.

The queue pauses on a failed or blocked verdict, a missing verdict, a stopped worker, or a launch error. Open the linked handoff for details. Use **Retry ticket**, or **Skip ticket** for a ticket that has yet to enter review. If a monitor exited without a verdict, review its evidence and record the handoff outcome with `bb result` before retrying. Skipping advances the queue and keeps the ticket's recorded workflow status.

The Board saves the ticket order, current handoff, merge status, and next worker base in `.bb/.queue/state.json`. Restart `bb serve` to resume the queue. If a worker is still running, the new server waits for the original monitor and reads its saved verdict before continuing. A paused queue stays paused across restart. Keep one Board server running per project.

## Export a snapshot

```sh
./.bb/bb board --output /path/to/board.html
```

Run `./.bb/bb board` to export a standalone snapshot to `board.html` under the workflow root. Use `--output` to choose another path. The live board renders current data from `board_template.html`.
