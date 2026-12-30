# bb_mini

Coordinate coding agents from your computer. Write tickets in Markdown and run Codex, Claude Code, or Antigravity on them. Then examine the evidence on a local Board before you merge.

![The Board with tickets grouped by status](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/board.png)

- **Isolated:** each attempt runs in its own Git worktree and branch.
- **Verified:** a worker can pass a ticket only with a check, evidence, and a commit or pull request.
- **Measured:** bb_mini records the time, context, tokens, cost, and tool calls that the CLI reports.
- **Local:** bb_mini keeps plain files in `.bb/`. It uses only the Python standard library. It has no account and no remote server.

## Install

You need macOS or Linux, Python 3.12 or later, and `curl`. Run this command in the root of a Git project:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
```

## Use

**From an AI session:** open Codex, Claude Code, or Antigravity in the project. Tell it to create a ticket and run a worker. The installer adds the necessary instructions.

**From the Board:** the AI session or the terminal creates a ticket. The Board does the other steps, from **Run** to **Merge pull request**.

**From the terminal:**

```sh
# 1. Create a ticket
./.bb/bb new T-1 --title "Validate save files" \
  --description "Check a save before the game loads it." \
  --acceptance "An invalid save does not change the active game."

# 2. Open the Board in a second terminal, at the address that it prints
#    To stop it, press Ctrl+C or run ./.bb/bb serve --stop
./.bb/bb serve

# 3. Run a worker, or open the ticket on the Board and select Run
./.bb/bb run T-1 codex -- codex exec --json --dangerously-bypass-approvals-and-sandbox \
  'Read the guide, ticket, and handoff at BB_GUIDE_PATH, BB_TICKET_PATH, and BB_HANDOFF_PATH. Work in BB_WORKTREE_PATH, run every check with BB_CLI_PATH check, commit, and submit the verdict with BB_CLI_PATH report.'

# 4. Examine the evidence and merge the change
#    The Board records the merge, or you can record it now
./.bb/bb done T-1 --merge-ref MERGE_COMMIT_SHA
```

These commands give the worker full permission, which is not limited to your project. Read about [worker permissions](docs/worker-monitor.md#worker-permissions) first, or use a narrower mode.

**Many projects:** install bb_mini in each project. Each project has its own tickets, workers, and Board. To go to a different Board, select the project name.

## The flow of a ticket

```mermaid
flowchart TD
    New(["Create a ticket"]) --> Ready
    New -- "It waits for another ticket" --> Waits["Blocked<br>Waits for a ticket"]
    Waits -- "That ticket passes or is done" --> Ready

    Ready == "Run" ==> Progress["In Progress"]
    Progress == "PASS" ==> Review["In Review"]
    Review == "Merge pull request<br>or Close ticket" ==> Done(["Done"])

    Progress -- "FAIL" --> Work["Needs Work"]
    Review -- "Request changes" --> Work
    Progress -- "BLOCKED" ---> Blocker["Blocked<br>Has a blocker"]
    Work -- "Run again" --> Progress
    Blocker -- "Run again" --> Progress

    classDef user stroke-width:3px
    class Ready,Review user
```

The thick line is the usual path. You make the decisions: when to run, what to merge, and what to cancel. bb_mini records merges and releases the tickets that wait for them.

| State | Meaning | What you can do on the Board |
| --- | --- | --- |
| **Ready** | A worker can start | **Run** |
| **In Progress** | A worker has the ticket | Answer its question, **Stop worker**, or **Record result** if it stopped without a result |
| **In Review** | The worker passed the ticket | **Merge pull request**, **Request changes**, **Open pull request**, or **Close ticket** if there are no commits |
| **Needs Work** | The worker failed, or you requested changes | **Run** again |
| **Blocked** | A worker found a blocker, or the ticket waits for another ticket | **Run** again, or **Stop waiting** if that ticket was cancelled |
| **Done** | The work is merged, closed, or cancelled | **Reopen ticket** if it was cancelled, or **Clean up** what stays |

- Each run is a new handoff: `H-1`, `H-2`, and so on. A new run continues from the commits of the last one.
- You can select **Cancel ticket** in **Ready**, **In Review**, **Needs Work**, and **Blocked**.

[More about tickets](docs/tickets.md)

## The Board

**The first ticket** in **Ready**, **In Review**, and **Needs Work** is the one that the most other tickets need. The cards show which tickets need each other. [What to do first](docs/board.md#what-to-do-first)

**Open a ticket** to see the next step and the proof of the work. A worker cannot report `PASS` until its checks pass on the final code. It must also give proof for each acceptance criterion. You can see pictures and videos in the ticket. [How this works](docs/worker-monitor.md#checks-and-proof)

![A ticket in review with buttons to merge or request changes, the proof of each criterion, the checks, a picture, and a video](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/ticket.png)

**Run** starts a worker. Select the CLI, model, and effort, and add a note if necessary. bb_mini finds the correct branch to start from. [How this works](docs/board.md#run-a-ticket)

![The Run dialog with a CLI, model, effort, and starting point](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/run.png)

**Merge pull request** merges the work on GitHub after your confirmation. bb_mini makes sure that the pull request has the commit that you examined. If a required check failed, you cannot merge. If a different check failed, you make the decision. The dialog can also delete the worktree and the branch on GitHub. To do this later for all finished tickets, select **Clean up**. [How this works](docs/board.md#examine-and-merge)

![The Merge dialog with the pull request, its target branch, the merge method, a failed check to accept, and options to delete the worktree and the branch](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/merge.png)

**Request changes** sends your text to the next worker. You can start that worker immediately.

![The Request changes dialog with a text field and the button Save and run again](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/request-changes.png)

**Worker activity** shows each command and file change in order, with its time and its failures. Open a number to see the recorded event. Open **Code changes** to see the diff.

![The steps of a worker, with their times and links to the recorded events](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/activity.png)

**Workers** shows the workers that need you, when each one started, how long it ran, and its tokens and cost. Answer a question or stop a worker here, or in its ticket.

![The Workers tab with a question that waits for an answer](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/workers.png)

**Performance** compares the time, context, tokens, and cost of each model on your own tickets.

![The Performance tab with totals, models, and runs](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/performance.png)

**The project name** opens a list of your open Boards. The list shows where a worker needs you.

![The list of open Boards with their versions and waiting workers](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/switch-board.png)

**Themes:** the Board opens in the dark theme. Select the sun button for the light theme. Your browser remembers your selection.

| Dark (default) | Light |
| --- | --- |
| ![The Tickets tab in dark theme](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/board.png) | ![The Tickets tab in light theme](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/board-light.png) |

**Small screens:** the Board also fits a window of the size of a phone.

| Tickets | Ticket | Workers | Performance |
| --- | --- | --- | --- |
| ![The ticket list on a small screen](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/phone-tickets.png) | ![A ticket in review on a small screen](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/phone-ticket.png) | ![A worker question with choices on a small screen](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/phone-workers.png) | ![Model results on a small screen](https://raw.githubusercontent.com/tnbao91/bb_mini/main/docs/images/phone-performance.png) |

The screenshots show sample data.

## Documentation

| Guide | Contents |
| --- | --- |
| [Installation](docs/installation.md) | Install, update, files, development |
| [Tickets](docs/tickets.md) | Create, assign, record results, examine, merge, cancel |
| [Workers](docs/worker-monitor.md) | Commands, permissions, telemetry, cost, audit, logs |
| [Board](docs/board.md) | All buttons and tabs, snapshots |
| [Models and prices](docs/model-sync.md) | Models, effort levels, and API prices |
| [AI session guide](AI.md) | Instructions for AI sessions and workers |

Report problems and ideas in [GitHub Issues](https://github.com/tnbao91/bb_mini/issues). bb_mini has the [MIT License](LICENSE).
