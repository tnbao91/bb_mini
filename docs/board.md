# Board

Run the live board from the root of an installed project:

```sh
./.bb/bb serve
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). To use another port, run `./.bb/bb serve --port 8766`. From the bb_mini source checkout, use `./bb serve`.

The dark board shows **Ready**, **In Progress**, **In Review**, **Needs Work**, **Blocked**, and **Done**. Expand tickets and handoffs to inspect their records. Dependency blockers and [worker monitoring notices](worker-monitor.md#board-notices) appear on the relevant cards.

Monitored handoffs show process status, token usage, cost when available, and recent worker events. The live Board links to the full timeline. The ticket card totals include failed and blocked attempts and show telemetry coverage.

Expand **Compare worker performance** to compare provider, model, and effort for each ticket type and difficulty. The table shows sample size, outcomes, first-pass rate, median and p90 duration, usage and cost coverage, and links to the contributing handoffs. The live Board also filters by run start date in UTC. Cost per merged ticket includes all its attempts and uses only tickets with complete cost data of the indicated kind.

The visible tab refreshes every **60 seconds**. Use **Refresh board** to update immediately. The board preserves expanded details when their records remain present. Refresh reads local files.

If a ticket or one of its handoffs cannot be read, the board lists the ticket ID above the columns. Fix the Markdown record to put its card back on the board.

## Worker monitors

The **Worker monitors** panel shows the latest handoff for each assigned ticket, including workers without a monitor, active monitors, offline monitors, and finished runs. On the live Board, the panel refreshes every five seconds while the tab is visible.

Use **Stop monitor** and confirm to stop the selected worker process and close its monitor after it records the final telemetry. The monitor requests termination and waits up to ten seconds before forcing an unresponsive worker to stop. A stop leaves the process marked interrupted and keeps its logs and any worker report already submitted. An offline monitor or a monitor started with an older release has no stop button.

## Export a snapshot

```sh
./.bb/bb board --output /path/to/board.html
```

Run `./.bb/bb board` to export a standalone snapshot to `board.html` under the workflow root. Use `--output` to choose another path. The live board renders current data from `board_template.html`.
