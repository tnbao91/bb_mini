# Installation and updates

bb_mini runs on macOS or Linux with Python 3.10 or later. The public installer also needs `curl`. Authenticate the CLI for each provider you want to run or sync.

## Install

Run from the root of an existing project:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh
```

To target a different existing directory, append `-s -- /path/to/project` to `sh`. From a local clone, run `python3 /path/to/bb_mini/workflow.py init .` in the target project.

If the project already has a `.workflow/` directory, the installer exits before writing files.

## Installed directory tree

A fresh install creates this structure under the project root:

```text
.workflow/
├── .gitignore
├── AI.md                     # Instructions for an AI session
├── LICENSE
├── README.md
├── bb                        # CLI entry point
├── board_template.html
├── docs/
│   ├── board.md
│   ├── installation.md
│   ├── model-sync.md
│   ├── tickets.md
│   └── worker-monitor.md
├── handoffs/                 # Empty at installation
├── install-manifest.txt
├── sync_models.py
├── tickets/                  # Empty at installation
├── worker_health.py
├── workflow.py
├── workflow_board.py
├── workflow_install.py
└── workflow_store.py
```

After you create `T-1`, assign its first attempt, run the monitor, and sync models, the new data files look like this:

```text
.workflow/
├── handoffs/
│   └── T-1/
│       ├── H-1.md
│       └── H-1.runtime.json
├── provider_models.json
└── tickets/
    └── T-1.md
```

The installer adds `.workflow/.gitignore` for generated data such as exported snapshots, the model cache, runtime records, backups, and lock files. You can commit Markdown tickets and handoffs if your team shares them through Git. Use `./.workflow/bb board` when you want to export a snapshot.

## Update

Run from the target project's root:

```sh
curl -fsSL https://raw.githubusercontent.com/tnbao91/bb_mini/main/install.sh | sh -s -- --update
```

Append a project path after `--update` to target another project. To update from a local checkout, run `python3 /path/to/updated/bb_mini/workflow.py update .` from the target project.

The updater replaces changed tool files and backs up prior copies under `.workflow/backups/`. It adds the default Git rules if `.workflow/.gitignore` is missing. An existing ignore file stays intact. Tickets, handoffs, runtime records, the local model catalog, and exported snapshots stay in place. Restart a running board server to load the update. Export a fresh snapshot if you want to refresh a saved HTML copy.

## Command paths

Use `./.workflow/bb` from the root of an installed project. The examples use this form so they work from regular terminals and AI sessions with a shell tool. From the bb_mini source checkout, use `./bb`. For a shell shortcut, run `alias bb='./.workflow/bb'` from the target project root.

Run `./.workflow/bb --help` for common commands or `./.workflow/bb COMMAND --help` for options. The underlying commands remain accessible through `python3 .workflow/workflow.py --help`.

The optional [model catalog](model-sync.md) is generated on the machine where you use it.
