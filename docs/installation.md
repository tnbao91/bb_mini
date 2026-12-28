# Installation and updates

bb_mini runs on macOS or Linux with Python 3.10 or later. The public installer also needs `curl`. Authenticate the CLI for each provider you want to run or sync.

Monitored workers run from the root of a Git repository with at least one commit. To verify a merge for a GitHub.com integration remote, install and authenticate the GitHub CLI (`gh`).

## Install

Run from the root of an existing project:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
```

To target a different existing directory, append `-s -- /path/to/project` to `sh`. From a local clone, run `python3 /path/to/bb_mini/workflow.py init .` in the target project.

If the project already has a `.bb` entry, use the update command for an existing installation. Fresh installation requires that path to be free.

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
├── bb_mini/                  # Python application package
│   ├── board/                 # Board server and HTML rendering
│   │   └── assets/            # HTML, CSS, JavaScript and bundled highlighter
│   ├── workers/               # Monitor, telemetry, trace and questions
│   ├── cli.py                 # Command handling
│   └── …                      # Storage, verification, installation and model catalog
├── docs/
├── handoffs/                  # Empty at installation
├── install-manifest.txt
├── sync_models.py             # Compatibility entry point for model sync
├── tickets/                   # Empty at installation
└── workflow.py                # Compatibility entry point for the CLI
```

Initialization syncs provider models when available. Running workers generates data such as:

```text
.bb/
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
│       ├── H-1.runtime.json
│       ├── H-1.questions.runtime.json  # Created when the worker uses bb ask
│       └── H-1.result.runtime.json     # Created when the worker uses bb report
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

The updater installs new or changed files from `install-manifest.txt` and backs up replaced copies under `.bb/backups/`. When migrating a pre-package installation, it also backs up the old managed Python modules and Board assets before removing them from their former paths. It removes the retired ticket queue module, saved queue state, and queue lock from older installations. The updater adds the default Git rules if `.bb/.gitignore` is missing and preserves tickets, handoffs, and other project data. Restart a running Board server to load the update. Export a fresh snapshot to refresh a saved HTML copy.

Updating also adds any missing agent guidance. It keeps existing pointers so repeated updates do not duplicate them.

## Command paths

Use `./.bb/bb` from the root of an installed project. The examples use this form so they work from regular terminals and AI sessions with a shell tool. From the bb_mini source checkout, use `./bb`. For a shell shortcut, run `alias bb='./.bb/bb'` from the target project root.

Run `./.bb/bb --help` for common commands or `./.bb/bb COMMAND --help` for options. The underlying commands remain accessible through `python3 .bb/workflow.py --help`.

The optional [model catalog](model-sync.md) is generated on the machine where you use it.
