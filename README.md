# bb_mini

A local workflow for coordinating coding agents. Create tickets and launch workers through the CLI, track handoffs in Markdown, and review evidence on a live Board. Each monitored attempt runs in its own Git worktree.

## Installation

Run from the root of an existing project. Requires macOS or Linux, Python 3.10 or later, and `curl`.

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
```

See the [installed directory tree](docs/installation.md#installed-directory-tree) for what appears in `.bb/`, and [installation and updates](docs/installation.md) for other install options.

Open a new Codex, Claude Code, or Antigravity session from the project root to use the [agent instructions added during installation](docs/installation.md#use-bb_mini-from-an-ai-session).

## Usage

```sh
./.bb/bb new T-1 --title "Validate save files" \
  --description "Check a save before loading it." \
  --acceptance "An invalid save leaves the active game intact."
./.bb/bb run T-1 worker-1 -- codex exec --json \
  'Read the guide, ticket, and handoff at BB_GUIDE_PATH, BB_TICKET_PATH, and BB_HANDOFF_PATH. Work in BB_WORKTREE_PATH, run the checks, commit verified changes, and submit the verdict with BB_CLI_PATH report.'
```

Run `./.bb/bb serve` in a separate terminal to open the [local Board](http://127.0.0.1:8765) while a worker is active. A passing handoff awaits your review. After merging through your Git workflow, use `./.bb/bb done` to record the merge. [Board guide](docs/board.md) · [Review and merge](docs/tickets.md#review-and-merge)

## Documentation

| Guide | Covers |
| --- | --- |
| [Installation and updates](docs/installation.md) | Install, update, back up tool files, and use another project path |
| [Tickets and handoffs](docs/tickets.md) | Create tickets, assign workers, record results, review, and close after merge |
| [Worker monitoring](docs/worker-monitor.md) | Run workers in isolated Git worktrees and understand telemetry and token usage |
| [Board](docs/board.md) | Review handoffs, answer worker questions, compare performance, and export snapshots |
| [Model catalog](docs/model-sync.md) | Sync Claude Code, Codex, and Antigravity model and effort options |
| [AI session guide](AI.md) | Ask an AI session with terminal access to run workflow commands |

For bugs or feature requests, use [GitHub Issues](https://github.com/tnbao91/bb_mini/issues).

## License

bb_mini is available under the [MIT License](LICENSE).
