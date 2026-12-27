# Ticket Workflow

Track coding work with Markdown tickets, one handoff per worker attempt, and a local board. Use the terminal to assign work, monitor headless workers, record verification, and close tickets after merge. The board reads the files directly.

Python 3.10 or later is required on macOS or Linux. Ticket commands and the board use the Python standard library. Install and authenticate the provider CLI you plan to run or sync.

## Quick start

From this repository, run:

```sh
python3 workflow.py serve
```

Open the [local board](http://127.0.0.1:8765). To see a populated example instead, run:

```sh
python3 workflow.py --root examples/quota-retry serve --port 8766
```

Open the [live example board](http://127.0.0.1:8766) or view its [standalone snapshot](examples/quota-retry/board.html). The [T-007 example ticket](examples/quota-retry/tickets/T-007.md) has a [failed first attempt](examples/quota-retry/handoffs/T-007/001.md) and a [second attempt blocked by a simulated quota limit](examples/quota-retry/handoffs/T-007/002.md). The example is a separate workflow root. Example test results and provider output are simulated.

## Install in another project

From the root of an existing project, install the workflow and open the board:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
./.workflow/bb serve
```

The installer requires `curl` and Python 3.10 or later. You can target another existing directory by appending `-s -- /path/to/project` to `sh`. To install from a local checkout, run `python3 /path/to/bb_mini/workflow.py init .` from the target project.

Initialization installs the scripts, template, documentation, empty ticket and handoff directories, and an empty HTML snapshot under `.workflow/`. If `.workflow/` already exists, installation exits without overwriting it. The example workspace is available in the source repository. Build a provider catalog for the current machine with `python3 .workflow/sync_models.py`.

In the commands below, use `python3 .workflow/workflow.py` from the root of an initialized project. Pass paths such as `.workflow/tickets/T-001.md` and `.workflow/handoffs/T-001/001.md` to workers. Worker commands use the directory from which you run the monitor.

## Use the short command from any session

The installed `./.workflow/bb` entry point works in a regular terminal and in AI sessions with a terminal tool. From the source checkout, use `./bb`.

```sh
./.workflow/bb assign T-001 worker-1
./.workflow/bb models --provider codex
./.workflow/bb serve
```

For a terminal alias scoped to your current shell, run `alias bb='./.workflow/bb'` from the project root. Then run `bb assign T-001 worker-1`. Use the explicit path in AI prompts so the command does not depend on an interactive shell alias.

Use this prompt in another AI session:

> Read `.workflow/AI.md`. From this project root, assign ticket T-001 to worker-1 and tell me the handoff path.

The [AI session guide](AI.md) describes assignment, monitoring, test results, review, and merge recording. An AI session needs access to the project and a terminal tool. To record a result concisely, use `./.workflow/bb result T-001 1 PASS --summary "Summary" --check "Check and outcome" --reference "PR #12"`.

## Update an installed workflow

From the target project's root, run:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh -s -- --update
```

Append a project path after `--update` to update another project. For a local source checkout, use `python3 /path/to/updated/bb_mini/workflow.py update .` from the target project.

The updater maintains the tool scripts, `bb` launcher, board template, and installed guides. It saves previous copies of changed files in `.workflow/backups/`. It preserves ticket and handoff files, runtime records, the local model catalog, and any exported board snapshot. Restart any running board server to load the new code. Run `board` again if you also want to regenerate a snapshot.

## Create a ticket and assign a worker

```sh
python3 workflow.py new T-001 \
  --title "Validate the save file" \
  --description "Show a clear error when a save file cannot be read." \
  --acceptance "An invalid save file leaves the current game intact." \
  --check "Run the save-file tests." \
  --allowed-file "src/save_loader.py" \
  --allowed-file "tests/test_save_loader.py" \
  --spec "docs/save-format.md"

python3 workflow.py start T-001 \
  --worker worker-1 \
  --provider codex \
  --model gpt-6.3-astra \
  --effort high \
  --branch ticket/T-001 \
  --note "Run the save-file tests before reporting the result."
```

- `new` writes `tickets/T-001.md`. A title, description and at least one acceptance criterion are required. Optional fields cover the verification plan, allowed files, attachments, specification, and dependencies. Repeat `--acceptance`, `--check`, `--allowed-file`, `--attach` or `--depends-on` to add entries. Dependencies must already exist and be marked **Done** before assignment.
- `start` writes `handoffs/T-001/001.md`. Record the worker and optionally the provider, model, effort, branch, assignment note, and additional attachments. Pass the ticket and handoff paths to the worker. These fields are assignment metadata. Select the actual model and effort with the flags of the worker CLI.
- A ticket has one active attempt at a time. Ticket checks, file lists and attachment paths record instructions for the worker. The workflow does not execute the listed checks or enforce those paths when launching a command.

## Run and monitor a worker

`start` records the assignment. Launch the worker yourself, or wrap a headless CLI command with `monitor T-001 1 --`. The number `1` refers to handoff `001.md`. For example:

```sh
python3 workflow.py monitor T-001 1 -- codex exec --json \
  "Read tickets/T-001.md and handoffs/T-001/001.md. Implement the ticket and run its verification checks."
```

For Claude Code, use `claude -p --verbose --output-format stream-json <prompt>` after `--`. For Antigravity, use `agy -p <prompt> --output-format stream-json`. These are alternative worker commands for an active attempt. Choose one command per attempt. A worker started in a separate session can still submit a handoff result. The board shows **Not monitored** for that active assignment.

The monitor forwards worker output to the terminal, records timestamps and status in `NNN.runtime.json`, and writes a heartbeat about every five seconds. It returns the worker's exit status. Board refresh reads these local records. Model sync, the monitor itself, and board refresh do not send inference prompts. The worker command uses its provider plan or API as usual.

| Board notice | Meaning |
| --- | --- |
| Long-running session | The active attempt has run for at least 30 minutes. |
| Worker may be stalled | The monitor is still reachable, but the CLI has produced no output for three minutes. The worker may still be active. |
| Monitor offline | The last heartbeat was at least 30 seconds ago. The worker's state is unknown. |
| Rate limit reported | A recognized structured provider event reported a rate or quota limit. |
| Interrupt requested | An interrupt was forwarded to the worker and it has yet to exit. |
| Interrupted | The process ended on an interrupt or termination signal, or the CLI reported an interruption. |
| Waiting for input | The CLI reported that it stopped while waiting on input. |
| Worker exited | The process ended. Record the outcome in the handoff. |
| Worker exited with an error | A nonzero exit was observed. Review the output before recording the handoff. |
| Worker could not start | The monitor could not launch the worker command. |
| Not monitored | The active attempt has no monitor record. |
| Monitoring data unavailable | The runtime record could not be read or interpreted. |

When quota prevents progress, record a `BLOCKED` handoff with the reason and next step. If a reset time is available, include it in the notes. Use the board's rate-limit notice to decide when to start the next attempt.

## Record the result, review, and merge

```sh
python3 workflow.py finish T-001 --attempt 1 --result PASS \
  --summary "An invalid save file leaves the active game intact." \
  --check "python3 -m unittest tests.test_save_loader passed" \
  --reference "PR #12"

python3 workflow.py done T-001 --merge-ref "PR #12 merged"
```

| Result | How the workflow handles it |
| --- | --- |
| `PASS` | Requires at least one reported check and a PR or commit reference. The ticket moves to **In Review** when dependencies are complete. |
| `FAIL` | Records the unsuccessful outcome. Include the failed check, evidence, and what should happen next when known. The ticket moves to **Needs Work** when dependencies are complete. |
| `BLOCKED` | Requires `--blocker`. Include what must change before work resumes. The ticket moves to **Blocked**. |

Every result requires a summary. Use `--branch`, `--reference`, repeatable `--check` and `--evidence`, and `--next-step` to record useful continuation details. File and command references are recorded as supplied.

If review finds an issue, record it against the passing attempt:

```sh
python3 workflow.py request-changes T-001 --attempt 1 \
  --notes "Add coverage for a truncated save file."
```

The worker's original result stays in the handoff, and the ticket moves to **Needs Work** when dependencies are complete. After `FAIL`, `BLOCKED`, or requested changes, run `start` again on the same ticket when work can resume. The new handoff links to the previous attempt. Report results with the active attempt number to avoid updating a closed attempt.

After approving and merging the actual change, run `done` to record the merge reference. A passing attempt in **In Review** is required. This command records the decision locally.

## Board and files

The live board uses a dark theme and shows **Ready**, **In Progress**, **In Review**, **Needs Work**, **Blocked**, and **Done**. Open a ticket to read its details and handoff history. Runtime notices appear on the relevant ticket while test results and merge state remain governed by the handoffs and ticket record.

- **Live board** runs at `127.0.0.1:8765` by default. Pass `serve --port 8766` for a different port.
- **Auto-refresh** reads the files every **60 seconds** while the tab is visible. **Refresh board** reloads the data immediately. Open details are preserved when their records are still present.
- **Optional export** uses `python3 workflow.py board` to write a standalone `board.html` under the workflow root. Use `board --output /path/to/snapshot.html` for another location. Exported snapshots show the data from the export time.

| File or directory | Purpose |
| --- | --- |
| `tickets/<ID>.md` | Ticket scope, acceptance criteria, dependencies, and merge record. |
| `handoffs/<ID>/<NNN>.md` | Assignment, verification, review feedback, and continuation notes for one attempt. |
| `handoffs/<ID>/<NNN>.runtime.json` | Optional monitoring data for an attempt. Raw worker output stays in the terminal. |
| `board_template.html` | The layout and refresh behavior used by the live board and snapshot export. |
| `board.html` | An optional generated snapshot. The live server renders from the template and current records. |
| `provider_models.json` | The local CLI model catalog with model IDs, effort options, and source metadata. |
| `bb`, `AI.md` | The short terminal entry point and instructions that can be read by an AI session. |
| `workflow.py`, `worker_health.py`, `sync_models.py` | Workflow and board commands, worker monitoring, and model catalog sync. |

Ticket and handoff files start with a single-line JSON metadata object between two `---` lines. Use the CLI for state changes. The Markdown body can be edited and is visible on the board. The board derives state from the ticket and its latest handoff and displays handoff history from newest to oldest.

## Sync model and effort options

```sh
python3 sync_models.py
python3 sync_models.py --provider antigravity
python3 sync_models.py --provider claude-code --provider codex --output /path/to/catalog.json
```

The script reads Claude Code's startup metadata, Codex's `model/list` catalog with a local-cache fallback, and `agy models` for Antigravity. For each recognized model family, it keeps the highest available version reported by that CLI. Antigravity's effort-specific CLI IDs are preserved when reported. Each provider entry identifies its source and update time, so a live result can be distinguished from cached or captured values.

The default output is `provider_models.json` next to the script. If a provider fails, the command returns a nonzero exit status. Successful results are still saved, and existing data for the failed provider is retained. If a provider is unavailable, confirm that its CLI is installed and authenticated, then retry that provider alone. The catalog is a reference for choosing worker options. Pass those options to the actual worker command when launching it.

## Command reference

| Command | Purpose |
| --- | --- |
| `workflow.py init [PROJECT]` | Install a clean workflow into an existing project. Defaults to the current directory. |
| `workflow.py update [PROJECT]` | Update an installed workflow from a newer source checkout. Defaults to the current directory. |
| `workflow.py new ID` | Create a Markdown ticket. |
| `workflow.py start ID` | Record an assignment and create a numbered handoff. |
| `workflow.py monitor ID ATTEMPT -- COMMAND` | Launch one headless command and record worker health. |
| `workflow.py finish ID --attempt N --result RESULT --summary TEXT` | Record the active attempt's verification outcome. |
| `workflow.py request-changes ID --attempt N --notes TEXT` | Record review feedback and reopen the ticket for work. |
| `workflow.py done ID --merge-ref REF` | Record a completed merge after a passing reviewable attempt. |
| `workflow.py serve [--port PORT]` | Serve the live board on localhost. |
| `workflow.py board [--output PATH]` | Generate a standalone HTML snapshot. |
| `sync_models.py [--provider CLI] [--output PATH]` | Refresh the selected CLI model and effort catalogs. |

Run `python3 workflow.py <command> --help` or `python3 sync_models.py --help` for exact options. Place the global `--root PATH` before the workflow command when using a different ticket and handoff directory.

Slash-command dispatch, automatic worker retries or provider switching, quota reset countdowns, and automatic merges are outside the current CLI workflow.
