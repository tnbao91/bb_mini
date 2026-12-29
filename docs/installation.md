# Installation

## Requirements

- macOS or Linux, Python 3.12 or later, and `curl`
- A Git project with at least one commit, to run workers
- A signed-in Codex, Claude Code, or Antigravity CLI for each provider you use
- GitHub CLI (`gh`), signed in, to [verify merges](tickets.md#review-and-merge) of a GitHub.com project

## Install

Run from the project root:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
```

| To | Change |
| --- | --- |
| Install a [release](https://github.com/tnbao91/bb_mini/releases) and verify its checksum | End with `\| BB_MINI_VERSION=1.0.0 sh` |
| Install into another directory | End with `\| sh -s -- /path/to/project` |
| Install from a local clone | Run `python3 /path/to/bb_mini/workflow.py init .` |

A fresh installation needs a project without a `.bb` entry. It also syncs [models and prices](model-sync.md); a failed sync does not stop the installation.

### Use bb_mini from an AI session

The installer adds a short pointer to `.bb/AI.md` in the project's `AGENTS.md` and `CLAUDE.md`, and in `AGENTS.override.md` when it exists. Your own instructions stay in place. Open a new agent session from the project root to use it.

## Update

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh -s -- --update
```

To update from a local clone, run `python3 /path/to/bb_mini/workflow.py update .`.

Tickets, handoffs, and other project data are kept. Replaced or retired tool files are saved in `.bb/backups/`. Restart a running Board afterward. `./.bb/bb --version` shows the installed version.

## Commands

The guides use `./.bb/bb`, which runs from the project root. In the bb_mini source checkout, use `./bb` and leave out the `.bb/` prefix in paths. `./.bb/bb --help` lists every command, and `./.bb/bb COMMAND --help` its options.

## Files

```text
.bb/
├── bb, workflow.py, bb_mini/   # The tool
├── AI.md, README.md, docs/     # Guides
├── tickets/T-1.md
├── handoffs/T-1/               # H-1.md, plus runtime records
├── provider_models.json        # Synced models and prices
├── .evidence/                  # Review evidence, removed after a verified merge
├── .worktrees/T-1/H-1/         # The worker's checkout
├── .telemetry/
│   ├── workers.sqlite3         # Usage and events
│   ├── streams/                # Raw CLI output and session logs, unredacted
│   └── traces/                 # Redacted events and Git evidence
└── backups/                    # Created by updates
```

`.bb/.gitignore` excludes generated data. Commit `tickets/` and `handoffs/` if your team shares them through Git.

## Develop bb_mini

```sh
python3 -B -m tests.run_parallel
uvx ruff check .
shellcheck bb install.sh
```

Tests replace the provider CLIs with stubs, so they need no login or network access.

Two more checks need extra tools, which are for development only. The first uses the Board in your installed Chrome; the second measures how much of the code the tests run:

```sh
uvx --python 3.12 --with playwright python -B -m unittest tests.browser_board
uvx --python 3.12 coverage run -m tests.run_parallel; uvx coverage combine -q; uvx coverage report
```

Push changes to a branch first. The **Tests** workflow runs everything there, or only the lint checks when nothing but documentation changed. Move the branch to `main` after its **ready** check passes; `main` does not run the tests again.

To publish a release, update `__version__` in `bb_mini/__init__.py`, then push a matching tag such as `v1.0.0`. The release workflow runs the tests and uploads the archive with its checksum.
