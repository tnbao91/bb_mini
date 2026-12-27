# Use bb_mini from an AI session

Use this guide when the user asks you to manage a ticket in a project with a bb_mini installation. Work from the project root and run `./.bb/bb` through the session's terminal or shell tool. In the bb_mini source checkout, use `./bb` and omit the `.bb/` prefix from the data paths below.

## Default workflow for worker launches

1. Read the ticket, its acceptance criteria and verification plan, and the current handoff if one exists. Use the ticket ID, project, worker, and provider/model/effort selected for the assignment. For parallel work, resolve the project and active attempt for each worker before launch.
2. Route every authorized launch through bb_mini. Use `./.bb/bb run T-1 worker-1 -- COMMAND` to create the handoff and start monitoring in one command. If the ticket already has an active handoff, use `./.bb/bb monitor T-1 1 -- COMMAND` with that handoff's actual attempt number. When the user asks only for assignment, use `assign` and report that the worker is waiting to be launched.
3. Enable the provider's structured stream from the start using the commands below. Tell the worker to read `AI.md`, the ticket and the handoff, run the required checks, and submit its verdict with `bb report` before exiting. The monitor sets `BB_TICKET_PATH` and `BB_HANDOFF_PATH` to the exact files. Put the provider/model/effort in the assignment when known, and set the applicable CLI flags in the worker command itself.
4. Keep the monitor attached through worker exit so it can receive terminal usage. If structured mode or monitoring cannot start, surface the launch problem instead of starting the worker directly. If the monitor reports lost or incomplete telemetry after launch, record the gap and continue with the available verification evidence.
5. Verify the exact attempt on the Board or in a local Board snapshot from `bb board`. Check its `H-<n>.runtime.json`, then check that the matching Board handoff shows the process result, timeline and usage where the CLI reported them. If usage, cost, model or effort is unavailable, say which value is missing or only requested. Preserve reported zero values and avoid relaunching the worker solely to recover telemetry.
6. Verify that the handoff contains the worker's verdict and evidence. The monitor applies a submitted report after the worker exits. If the worker could not submit, use `bb result` after reviewing the available evidence. In the completion update, give the ticket and attempt, verdict, evidence reference, and any telemetry gap.

## If you are the monitored worker

Read the ticket and handoff paths in `BB_TICKET_PATH` and `BB_HANDOFF_PATH`. Complete the work and run the required tests/checks in this session. Before exiting, submit the outcome using `BB_CLI_PATH`, the executable selected by the monitor.

```sh
"$BB_CLI_PATH" report PASS --summary "Implemented validation" \
  --check "Verification command and passing result" --reference "PR URL or commit SHA"
```

For `FAIL`, include the failed check and reason. For `BLOCKED`, supply `--blocker` and the next step when known. Attach existing test reports or artifacts with `--evidence`. The report belongs to your current attempt, and a passing report sends it to **In Review** after the monitor flushes the worker logs. The user or Lead reviews the work and handles approval or merge separately.

### Structured worker commands

Use one of these after `--` in `bb run` or `bb monitor`.

| Worker CLI | Command |
| --- | --- |
| Codex | `codex exec --json "<worker prompt>"` |
| Claude Code | `claude -p --verbose --output-format stream-json "<worker prompt>"` |
| Antigravity | `agy -p "<worker prompt>" --output-format stream-json` |

The monitor captures recognized structured operations, runtime, and the input, cache, output and cost fields supplied by the CLI. SQLite stores this telemetry for the Board. Prompts, full responses, raw stdout/stderr and tool output are outside the default capture. Use handoff evidence for existing test reports or artifacts. Monitoring and Board reads make no extra model calls.

## Common requests

| User request | Command or action |
| --- | --- |
| Create a ticket | Run `./.bb/bb new T-1 --title "Title" --description "Scope" --acceptance "Acceptance criterion"`. |
| Assign a ticket | Read `.bb/tickets/T-1.md`. Run `./.bb/bb assign T-1 worker-1` and report the handoff path, such as `.bb/handoffs/T-1/H-1.md`. |
| Assign and launch a worker | Use `./.bb/bb run T-1 worker-1 -- COMMAND` with the requested headless CLI. The command creates the handoff and starts the worker with monitoring. Put optional assignment flags before the worker name. |
| Run an assigned worker | Use `./.bb/bb monitor T-1 1 -- COMMAND` with the requested headless CLI. Include the ticket and handoff paths in the worker's prompt. |
| Submit a worker result | The monitored worker runs `./.bb/bb report PASS --summary "Summary" --check "Check and outcome" --reference "PR #12"` with actual verification evidence. |
| Record a result manually | If the worker could not report, use `./.bb/bb result T-1 1 PASS --summary "Summary" --check "Check and outcome" --reference "PR #12"` after the monitor exits. For `BLOCKED`, supply `--blocker`. |
| Request changes after review | Run `./.bb/bb request-changes T-1 --attempt 1 --notes "Review feedback"`. |
| Record a merge | After the merge has happened, run `./.bb/bb done T-1 --merge-ref "Merge reference"`. |
| Report status | Read the ticket and numbered handoff files. A `*.runtime.json` file stores optional monitoring evidence. |
| Open the local board | Run `./.bb/bb serve` and report the local URL. |
| Sync provider options | Run `./.bb/bb models`. Inspect `.bb/provider_models.json` for the available catalog and its source. |

Use the ticket ID, worker name, attempt number, provider, model, effort, and branch from the user's request when they apply. Record optional assignment metadata with `--provider`, `--model`, `--effort`, `--branch`, `--note`, or `--attach`. The selected CLI's own flags control the actual model and effort.

Use the active attempt number when recording a result. Base the verdict on verification evidence and report command errors with the affected paths.

The command interface is shared across AI sessions. A session needs a terminal tool and access to the project. Native slash commands are specific to the application hosting that session.
