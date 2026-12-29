# bb_mini

Coordinate coding agents from your terminal. Write tickets in Markdown, run Codex, Claude Code, or Antigravity on them, and review the evidence on a local Board before you merge.

![The Board with tickets grouped by status](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/board.png)

- **Isolated:** every attempt runs in its own Git worktree and branch.
- **Reviewable:** a passing result needs a check, evidence, and a commit or pull request.
- **Measured:** time, context, tokens, cost, and every tool call are recorded from the CLI's own output.
- **Local:** plain files in `.bb/`, Python standard library only, no account or server.

## Install

Run from the root of a Git project. Requires macOS or Linux, Python 3.12 or later, and `curl`.

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
```

## Use

**From an AI session:** open Codex, Claude Code, or Antigravity in the project and ask it to create a ticket and run a worker. The installer adds the instructions it needs.

**From the terminal:**

```sh
# 1. Create a ticket
./.bb/bb new T-1 --title "Validate save files" \
  --description "Check a save before loading it." \
  --acceptance "An invalid save leaves the active game intact."

# 2. Open the Board in another terminal, at the address it prints
#    Stop it with Ctrl+C, or with ./.bb/bb serve --stop from any terminal
./.bb/bb serve

# 3. Run a worker, or open the ticket on the Board and select Run
./.bb/bb run T-1 worker-1 -- codex exec --json --dangerously-bypass-approvals-and-sandbox \
  'Read the guide, ticket, and handoff at BB_GUIDE_PATH, BB_TICKET_PATH, and BB_HANDOFF_PATH. Work in BB_WORKTREE_PATH, run every check with BB_CLI_PATH check, commit, and submit the verdict with BB_CLI_PATH report.'

# 4. Review the evidence, merge with Git, then record the merge
./.bb/bb done T-1 --merge-ref MERGE_COMMIT_SHA
```

The example commands for all three CLIs give the worker full permission, which is not limited to your project. Read about [worker permissions](docs/worker-monitor.md#worker-permissions) first, or choose a narrower mode.

**Several projects:** install bb_mini in each one. Their tickets, workers, and Boards are separate, and each Board takes the next free port. Select the project name on a Board to switch to another one.

## The Board

**Open a ticket** to see the next step and the proof of the work. A worker cannot report `PASS` until its checks passed on the final code and every acceptance criterion names its proof. Pictures and videos open right in the ticket. [How this works](docs/worker-monitor.md#checks-and-proof)

![A ticket in review with the proof of each acceptance criterion, the recorded checks, a picture, and a video](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/ticket.png)

**Run** starts a worker. Open a ticket that can start, select **Run**, and choose the CLI, model, and effort; your browser remembers them. bb_mini picks the right branch to start from. [How this works](docs/board.md#run-a-ticket)

![The Run dialog with a CLI, model, and effort selected](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/run.png)

**Worker activity** shows what the worker did: every command and file change in order, how long each took, and what failed. Open a number for the recorded event, or **Code changes** for the diff.

![The steps of a worker, with their times and links to the recorded events](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/activity.png)

**Workers** shows who needs you. Answer a question or stop a worker from here.

![The Workers tab with a question waiting for an answer](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/workers.png)

**Performance** compares the time, context, tokens, and cost of each model on your own tickets.

![The Performance tab with totals, models, and runs](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/performance.png)

**Switch projects** from the project name. The list shows every open Board and where a worker needs you.

![The list of open Boards with their versions and waiting workers](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/switch-board.png)

**Dark or light:** the Board opens in dark theme. Select the sun button at the top right for light; your browser remembers the choice.

| Dark (default) | Light |
| --- | --- |
| ![The Tickets tab in dark theme](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/board.png) | ![The Tickets tab in light theme](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/board-light.png) |

**Small screens:** the Board also fits a phone-sized window.

| Tickets | Evidence | Workers | Performance |
| --- | --- | --- | --- |
| ![The ticket list on a small screen](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/phone-tickets.png) | ![Checks, a picture, and a video in a ticket on a small screen](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/phone-ticket.png) | ![A worker question with choices on a small screen](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/phone-workers.png) | ![Model results on a small screen](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/phone-performance.png) |

The screenshots show sample data.

## Documentation

| Guide | Covers |
| --- | --- |
| [Installation](docs/installation.md) | Install, update, files, development |
| [Tickets](docs/tickets.md) | Create, assign, record results, review, merge |
| [Workers](docs/worker-monitor.md) | Launch commands, permissions, telemetry, cost, audit, logs |
| [Board](docs/board.md) | Tickets, Workers, and Performance tabs, snapshots |
| [Models and prices](docs/model-sync.md) | Sync models, effort levels, and API prices |
| [AI session guide](AI.md) | Instructions that AI sessions and workers follow |

Report bugs and ideas in [GitHub Issues](https://github.com/tnbao91/bb_mini/issues). bb_mini is available under the [MIT License](LICENSE).
