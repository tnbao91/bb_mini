# Board

Run the live board from the root of an installed project:

```sh
./.bb/bb serve
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). To use another port, run `./.bb/bb serve --port 8766`. From the bb_mini source checkout, use `./bb serve`.

The dark board shows **Ready**, **In Progress**, **In Review**, **Needs Work**, **Blocked**, and **Done**. Expand tickets and handoffs to inspect their records. Dependency blockers and [worker monitoring notices](worker-monitor.md#board-notices) appear on the relevant cards.

The visible tab refreshes every **60 seconds**. Use **Refresh board** to update immediately. The board preserves expanded details when their records remain present. Refresh reads local files.

If a ticket or one of its handoffs cannot be read, the board lists the ticket ID above the columns. Fix the Markdown record to put its card back on the board.

## Export a snapshot

```sh
./.bb/bb board --output /path/to/board.html
```

Run `./.bb/bb board` to export a standalone snapshot to `board.html` under the workflow root. Use `--output` to choose another path. The live board renders current data from `board_template.html`.

## Example workspace

The source repository has a [quota retry example](https://github.com/tnbao91/bb_mini/tree/main/examples/quota-retry) with ticket T-7, a failed first handoff, a second handoff blocked by a simulated quota limit, a runtime record, and an HTML snapshot.

From a source checkout, preview the example live:

```sh
./bb --root examples/quota-retry serve --port 8766
```

Open [http://127.0.0.1:8766](http://127.0.0.1:8766). The example workspace is separate from the default ticket and handoff directories.
