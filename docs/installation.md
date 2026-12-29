# Installation

## Requirements

- macOS or Linux, Python 3.12 or later, and `curl`
- A Git project with one commit or more, to run workers
- The Codex, Claude Code, or Antigravity CLI, with an account that is signed in
- GitHub CLI (`gh`), signed in, to [merge and verify](board.md#examine-and-merge) the pull requests of a GitHub.com project

## Install

Run this command in the project root:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
```

| To | Change |
| --- | --- |
| Install a [release](https://github.com/tnbao91/bb_mini/releases) and verify its checksum | End with `\| BB_MINI_VERSION=1.7.0 sh` |
| Install into a different directory | End with `\| sh -s -- /path/to/project` |
| Install from a local clone | Run `python3 /path/to/bb_mini/workflow.py init .` |

The project must not have a `.bb` entry before the installation. The installer also syncs the [models and prices](model-sync.md). If the sync fails, the installation continues.

### Use bb_mini from an AI session

The installer adds a short link to `.bb/AI.md` in the `AGENTS.md` and `CLAUDE.md` files of the project. If there is an `AGENTS.override.md`, the installer also changes that file. It keeps your own instructions. Open a new AI session in the project root to use bb_mini.

## Update

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh -s -- --update
```

To update from a local clone, run `python3 /path/to/bb_mini/workflow.py update .`.

The update keeps tickets, handoffs, and other project data. It saves the old tool files in `.bb/backups/`. After the update, stop the Board and start it again. To see the installed version, run `./.bb/bb --version`.

## Commands

The guides use `./.bb/bb`, which runs from the project root. In the bb_mini source checkout, use `./bb` and omit the `.bb/` prefix in paths. `./.bb/bb --help` shows all commands. `./.bb/bb COMMAND --help` shows the options of one command.

## Files

```text
.bb/
├── bb, workflow.py, bb_mini/   # The tool
├── AI.md, README.md, docs/     # Guides
├── tickets/T-1.md
├── handoffs/T-1/               # H-1.md and runtime records
├── provider_models.json        # Models and prices
├── .evidence/                  # Evidence, deleted after a verified merge
├── .worktrees/T-1/H-1/         # The checkout of a worker
├── .telemetry/
│   ├── workers.sqlite3         # Usage and events
│   ├── streams/                # Raw CLI output and session logs, with secrets
│   └── traces/                 # Events and Git evidence, without known secrets
└── backups/                    # Created by updates
```

`.bb/.gitignore` excludes generated data. If your team shares `tickets/` and `handoffs/` through Git, commit them.

## Develop bb_mini

```sh
python3 -B -m tests.run_parallel
uvx ruff check .
shellcheck bb install.sh
```

The tests use substitutes for the provider CLIs. They do not need an account or a network.

Two more checks need extra tools for development. The first uses the Board in your installed Chrome. The second measures how much of the code the tests run:

```sh
uvx --python 3.12 --with playwright python -B -m unittest tests.browser_board
uvx --python 3.12 coverage run -m tests.run_parallel; uvx coverage combine -q; uvx coverage report
```

Write the guides and the text of the Board in Simplified Technical English (ASD-STE100): short sentences, active voice, and one instruction in each sentence.

Push changes to a branch first. The **Tests** workflow runs all checks there. If only documentation changed, it runs only the lint checks. When the **ready** check passes, move the branch to `main`. `main` does not run the tests again.

To publish a release, update `__version__` in `bb_mini/__init__.py`. Then push a tag with the same version, such as `v1.7.0`. The release workflow runs the tests and uploads the archive with its checksum.
