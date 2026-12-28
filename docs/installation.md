# Installation and updates

bb_mini runs on macOS or Linux with Python 3.10 or later. The public installer also needs `curl`. Authenticate the CLI for each provider you want to run or sync.

Monitored workers run from the root of a Git repository with at least one commit. To verify a merge for a GitHub.com integration remote, install and authenticate the GitHub CLI (`gh`).

## Install

Run from the root of an existing project:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
```

To target a different existing directory, append `-s -- /path/to/project` to `sh`. From a local clone, run `python3 /path/to/bb_mini/workflow.py init .` in the target project.

If the project already has a `.bb/` directory, the installer exits before writing files.

### Use bb_mini from an AI session

Installation adds a short pointer to `.bb/AI.md` in the project root's `AGENTS.md` for Codex and Antigravity and `CLAUDE.md` for Claude Code. Existing instructions stay in place. A local `AGENTS.override.md` also receives the pointer when present, so Codex can pick it up from its override. If Claude Code already imports `AGENTS.md`, that import is enough.

Open a new agent session from the project root. You can ask it to create a ticket, run a monitored worker, or open the Board. If the installer cannot write an instruction file, it prints the affected path.

## Installed directory tree

A fresh install creates this structure under the project root:

```text
.bb/
├── .bb.lock
├── .gitignore
├── AI.md                     # Instructions for an AI session
├── LICENSE
├── README.md
├── bb                        # CLI entry point
├── board_template.html
├── board_performance.js      # Ticket-level leaderboard and charts
├── board_viewer.js           # Shared expanded trace viewer
├── docs/
│   ├── board.md
│   ├── installation.md
│   ├── model-sync.md
│   ├── tickets.md
│   └── worker-monitor.md
├── handoffs/                 # Empty at installation
├── install-manifest.txt
├── sync_models.py
├── vendor/                   # Bundled syntax highlighter and license
├── tickets/                  # Empty at installation
├── worker_health.py
├── worker_telemetry.py
├── worker_trace.py
├── workflow.py
├── workflow_board.py
├── workflow_evidence.py
├── workflow_github.py
├── workflow_install.py
├── workflow_performance.py
├── workflow_queue.py
├── workflow_store.py
├── workflow_telemetry_view.py
└── workflow_worktree.py
```

Initialization syncs provider models when available. Running workers and starting a Board queue generates data such as:

```text
.bb/
├── .queue/
│   └── state.json            # Created when a Board queue starts
├── .telemetry/
│   ├── streams/              # Unredacted CLI output; retained locally
│   ├── traces/               # Redacted event and Git evidence
│   └── workers.sqlite3
├── .evidence/                # Temporary attempt-owned review evidence
├── .worktrees/
│   └── T-1/
│       └── H-1/              # Git worktree for the worker
├── handoffs/
│   └── T-1/
│       ├── H-1.md
│       └── H-1.runtime.json
├── provider_models.json
└── tickets/
    └── T-1.md
```

The installer adds `.bb/.gitignore` for generated data such as exported snapshots, the model cache, runtime records, backups, and lock files. You can commit Markdown tickets and handoffs if your team shares them through Git. Use `./.bb/bb board` when you want to export a snapshot.

## Update

Run from the target project's root:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh -s -- --update
```

Append a project path after `--update` to target another project. To update from a local checkout, run `python3 /path/to/updated/bb_mini/workflow.py update .` from the target project.

The updater replaces changed tool files and backs up prior copies under `.bb/backups/`. It adds the default Git rules if `.bb/.gitignore` is missing. An existing ignore file stays intact. Tickets, handoffs, runtime records, saved queue state, worktrees, the local model catalog, and exported snapshots stay in place. Restart a running Board server to load the update. Export a fresh snapshot if you want to refresh a saved HTML copy.

Updating also adds any missing agent guidance. It keeps existing pointers so repeated updates do not duplicate them.

## Command paths

Use `./.bb/bb` from the root of an installed project. The examples use this form so they work from regular terminals and AI sessions with a shell tool. From the bb_mini source checkout, use `./bb`. For a shell shortcut, run `alias bb='./.bb/bb'` from the target project root.

Run `./.bb/bb --help` for common commands or `./.bb/bb COMMAND --help` for options. The underlying commands remain accessible through `python3 .bb/workflow.py --help`.

The optional [model catalog](model-sync.md) is generated on the machine where you use it.
