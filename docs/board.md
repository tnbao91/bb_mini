# Board

Run the live board from the root of an installed project:

```sh
./.bb/bb serve
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). To use another port, run `./.bb/bb serve --port 8766`. From the bb_mini source checkout, use `./bb serve`.

Use **Tickets** to search by ID, title, or worker and filter by status or ticket type. Select **Awaiting review** or **Blocked** in the summary to jump straight to that queue. Switch between **Board** and **List** at any time. Narrow screens start in **List**.

Open a ticket to see its newest handoff, verdict, checks, evidence, and ticket record in the side panel. Monitored attempts include process status, usage, cost when available, and recent worker events. The live Board links to the full timeline. Ticket totals include failed and blocked attempts and show telemetry coverage. Links from **Worker monitors** and **Performance** open the matching handoff.

Open **Performance** to compare provider, model, and effort for each type and difficulty. Filter by provider, ticket type, difficulty, or, on the live Board, by run start date in UTC. The table shows sample size, outcomes, first-pass rate, median and p90 duration, usage and cost coverage, and the contributing handoffs.

The visible tab refreshes every **60 seconds**. Use **Refresh** to update immediately. Refresh reads local files.

If a ticket or one of its handoffs cannot be read, the board lists the ticket ID above the columns. Fix the Markdown record to put its card back on the board.

## Worker monitors

**Worker monitors** shows the latest handoff for each assigned ticket. Use **Active**, **Needs attention**, or **Ended** to focus the list. On the live Board, this view refreshes every five seconds while open and visible.

Use **Stop monitor** and confirm to stop the selected worker process and close its monitor after it records the final telemetry. The monitor requests termination and waits up to ten seconds before forcing an unresponsive worker to stop. A stop leaves the process marked interrupted and keeps its logs and any worker report already submitted. An offline monitor or a monitor started with an older release has no stop button.

## Export a snapshot

```sh
./.bb/bb board --output /path/to/board.html
```

Run `./.bb/bb board` to export a standalone snapshot to `board.html` under the workflow root. Use `--output` to choose another path. The live board renders current data from `board_template.html`.
