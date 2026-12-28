# Use bb_mini from an AI session

Use this guide when the user asks you to manage a ticket in a project with a bb_mini installation. Work from the project root and run `./.bb/bb` through the session's terminal or shell tool. In the bb_mini source checkout, use `./bb` and omit the `.bb/` prefix from the data paths below.

Use the interactive session to coordinate tickets and launch monitored workers. Each worker implements and verifies its own assigned ticket in its dedicated worktree.

## Default workflow for worker launches

1. Read the ticket, its acceptance criteria and verification plan, and the current handoff if one exists. Use the ticket ID, project, worker, and provider/model/effort selected for the assignment. For parallel work, resolve the project and active attempt for each worker before launch.
   If the user has not selected a provider/model/effort, run `./.bb/bb performance --type TYPE --domain DOMAIN --difficulty DIFFICULTY` (use `./bb` in the source checkout). Use the recommendation only when its status is `selected`; report its evidence and limitations. For `review` or `insufficient`, present the available evidence and ask the user to choose. Preserve any provider, model, or effort the user specifies; if a recommendation conflicts, ask rather than substitute. A request only to create or assign a ticket does not authorize starting a worker.
   When the user specifies a model or effort, inspect `.bb/provider_models.json` (or `provider_models.json` in the source checkout) for that provider before assigning or launching. Match the requested model to the catalog's exact `id` or `cli_alias`, and check its `effort_levels`. For Antigravity, use the exact `effort_model_ids` entry for the requested effort when present. Record the selected model and effort in the handoff and pass the provider CLI's corresponding flags on launch; metadata alone does not configure the worker. If the provider or requested option is missing, stale, ambiguous, or effort support is unknown, run `./.bb/bb models --provider PROVIDER` (use `./bb` in the source checkout) and inspect the result. If still unresolved, report the limitation and ask the user rather than guessing or silently substituting another model or effort.
2. Route every authorized launch through bb_mini. Use `./.bb/bb run T-1 worker-1 -- COMMAND` to create the handoff and start monitoring in one command. If the ticket already has an active handoff, use `./.bb/bb monitor T-1 1 -- COMMAND` with that handoff's actual attempt number. When the user asks only for assignment, use `assign` and report that the worker is waiting to be launched. Before launching, check the permission requirements in [worker permissions](docs/worker-monitor.md#worker-permissions); the parent session and the worker have separate restrictions.
3. Enable the provider's structured stream from the start using the commands below. Tell the worker to read the files at `BB_GUIDE_PATH`, `BB_TICKET_PATH`, and `BB_HANDOFF_PATH`, work in `BB_WORKTREE_PATH` on `BB_WORKER_BRANCH`, save review evidence in `BB_EVIDENCE_DIR`, run the required checks, and submit its verdict with `BB_CLI_PATH report` before exiting. Put the provider/model/effort in the assignment when known, and set the applicable CLI flags in the worker command itself.
4. If a worker needs a user decision, run `"$BB_CLI_PATH" ask "Question for the user"` and wait for the answer printed by the command. The live Board shows the question under Worker monitors. Continue the same task after receiving the answer; do not guess. This requires the worker command to support a long-running tool call.
5. Keep the monitor attached through worker exit so it can receive terminal usage. If structured mode or monitoring cannot start, surface the launch problem instead of starting the worker directly. If the monitor reports lost or incomplete telemetry after launch, record the gap and continue with the available verification evidence.
6. Verify the exact attempt on the Board or in a local Board snapshot from `bb board`. Check its `H-<n>.runtime.json`, then check that the matching Board handoff shows the process result, timeline and usage where the CLI reported them. If a monitor is offline, use `bb recover-trace TICKET ATTEMPT` to snapshot available output without restarting the worker; treat worker state and any unrecorded output as unknown. If usage, cost, model or effort is unavailable, say which value is missing or only requested. Preserve reported zero values and avoid relaunching the worker solely to recover telemetry.
7. Verify that the handoff contains the worker's verdict and evidence. The monitor applies a submitted report after the worker exits. If the worker could not submit, use `bb result` after reviewing the available evidence. In the completion update, give the ticket and attempt, verdict, evidence reference, and any telemetry gap.

## If you are the monitored worker

Read the ticket and handoff paths in `BB_TICKET_PATH` and `BB_HANDOFF_PATH`. Complete the work and run the required checks in `BB_WORKTREE_PATH` on `BB_WORKER_BRANCH`. Save real review evidence in `BB_EVIDENCE_DIR`: for example, screenshots or recordings for UI changes, or actual test output for non-visual work. Do not fabricate or claim unperformed verification. Before exiting, submit the outcome using `BB_CLI_PATH`, the executable selected by the monitor. PASS requires at least one evidence file or HTTP(S) URL, a check, and a reference. If evidence cannot be produced, report the limitation rather than PASS.

```sh
"$BB_CLI_PATH" report PASS --summary "Implemented validation" \
  --check "Verification command and passing result" --reference "PR URL or commit SHA" \
  --evidence "$BB_EVIDENCE_DIR/verification.log"
```

For `FAIL`, include the failed check, reason, and evidence. For `BLOCKED`, supply `--blocker` and the next step when known; include evidence when available and explain if none can be obtained. Use BLOCKED rather than claiming PASS or FAIL without evidence. The report belongs to your current attempt, and a passing report sends it to **In Review** after the monitor flushes the worker logs. The user reviews the evidence and handles approval or merge separately.

For GitHub projects, include the full PR URL as the passing report reference so bb_mini can verify CI on the reviewed commit at merge.

### Structured worker commands

Use one of these after `--` in `bb run` or `bb monitor` for an authorized worker launch. These use full permission by default; follow any narrower permission the user explicitly requests. Full permission is not limited to the project.

| Worker CLI | Command |
| --- | --- |
| Codex | `codex exec --json --dangerously-bypass-approvals-and-sandbox "<worker prompt>"` |
| Claude Code | `claude -p --verbose --output-format stream-json --dangerously-skip-permissions "<worker prompt>"` |
| Antigravity | `agy -p "<worker prompt>" --output-format stream-json --dangerously-skip-permissions` |

Use the [worker monitoring guide](docs/worker-monitor.md#model-token-usage) for the difference between worker usage, monitoring, and provider billing.

## Common requests

| User request | Command or action |
| --- | --- |
| Create a ticket | Run `./.bb/bb new T-1 --title "Title" --description "Scope" --acceptance "Acceptance criterion"`. When known, record `--type`, `--domain` and `--difficulty easy`, `medium`, or `hard`. |
| Edit a ticket | After changing a ticket's content directly, run `./.bb/bb touch T-1` to record the update time. |
| Assign a ticket | Read `.bb/tickets/T-1.md`. Run `./.bb/bb assign T-1 worker-1` and report the handoff path, such as `.bb/handoffs/T-1/H-1.md`. |
| Queue tickets | Open [Ticket queue](docs/board.md#ticket-queue) in **Worker monitors**. After a worker passes, the queue waits for verified merge and cleanup. |
| Record a result manually | Follow the [manual fallback](docs/tickets.md#record-a-result) after the monitor exits and the evidence has been reviewed. |
| Find an attempt's evidence directory | Run `./.bb/bb evidence-dir T-1 1` before recording a manual result. |
| Request changes after review | Run `./.bb/bb request-changes T-1 --attempt 1 --notes "Review feedback"`. |
| Record a merge | After the user merges the PR, fetch the target branch if needed and run `./.bb/bb done T-1 --merge-ref MERGE_COMMIT_SHA`. |
| Report status | Read the ticket and numbered handoff files. A `*.runtime.json` file stores optional monitoring evidence. |
| Open the local board | Run `./.bb/bb serve` and report the local URL. |
| Sync provider options | Run `./.bb/bb models`. Inspect `.bb/provider_models.json` for the available catalog and its source. |

Use the ticket ID, worker name, attempt number, provider, model, effort, and branch from the user's request when they apply. Record optional assignment metadata with `--provider`, `--model`, `--effort`, `--branch`, `--note`, or `--attach`. The selected CLI's own flags control the actual model and effort.

When creating or assigning a ticket without a user-selected configuration, consult `bb performance` after identifying its type, domain, and difficulty. Report the selected configuration or ask the user when the evidence is insufficient; do not create an assignment when the user only requested ticket creation.

Report command errors with the affected paths.
