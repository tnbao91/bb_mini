# bb_mini

A local workflow for coding agents. Track work in Markdown tickets, keep a handoff for each worker attempt, and follow progress on a live board. Use the same `bb` command from your terminal or an AI session with terminal access.

## Installation

Run from the root of an existing project. Requires macOS or Linux, Python 3.10 or later, and `curl`.

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
```

See the [installed directory tree](docs/installation.md#installed-directory-tree) for what appears in `.workflow/`, and [installation and updates](docs/installation.md) for other install options.

## Usage

```sh
./.workflow/bb new T-1 --title "Validate save files" \
  --description "Check a save before loading it." \
  --acceptance "An invalid save leaves the active game intact."
./.workflow/bb assign T-1 worker-1
./.workflow/bb serve
```

Open the [local board](http://127.0.0.1:8765). The board uses a dark theme and refreshes every 60 seconds while the tab is visible. For a populated board, see the [example workspace guide](docs/board.md#example-workspace).

## Documentation

| Guide | Covers |
| --- | --- |
| [Installation and updates](docs/installation.md) | Install, update, back up tool files, and use another project path |
| [Tickets and handoffs](docs/tickets.md) | Create tickets, assign workers, record results, review, and close after merge |
| [Worker monitoring](docs/worker-monitor.md) | Run headless workers and interpret runtime notices |
| [Board](docs/board.md) | Start the live board, refresh data, export a snapshot, and run the example |
| [Model catalog](docs/model-sync.md) | Sync Claude Code, Codex, and Antigravity model and effort options |
| [AI session guide](AI.md) | Ask an AI session with terminal access to run workflow commands |

For bugs or feature requests, use [GitHub Issues](https://github.com/tnbao91/bb_mini/issues).

## License

bb_mini is available under the [MIT License](LICENSE).
