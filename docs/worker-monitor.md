# Worker monitoring

Use `run` to assign and monitor a worker in one command. It selects the next attempt and creates its handoff before launching the CLI you supply.

```sh
./.bb/bb run T-1 worker-1 -- codex exec --json \
  'Read .bb/AI.md, "$BB_TICKET_PATH" and "$BB_HANDOFF_PATH". Complete the work, run its checks, and submit the verdict with bb report.'
```

Put optional assignment flags before the worker name. For example, use `bb run --effort medium T-1 worker-1 -- COMMAND`. The worker CLI's own flags control the actual model and effort.

For an existing assignment, run the headless command after `monitor T-1 1 --`. The second argument is the handoff attempt number.

```sh
./.bb/bb monitor T-1 1 -- codex exec --json \
  'Read .bb/AI.md, "$BB_TICKET_PATH" and "$BB_HANDOFF_PATH". Implement the ticket, run its verification checks, and submit the verdict with bb report.'
```

For Claude Code, use `claude -p --verbose --output-format stream-json <prompt>` after `--`. For Antigravity, use `agy -p <prompt> --output-format stream-json`. Include the model and effort flags supported by that CLI when you want to pin them.

The monitor forwards CLI output to the terminal, publishes a heartbeat about every five seconds, and records status in `.bb/handoffs/T-1/H-1.runtime.json` for attempt 1. It reports the worker command's exit status.

After running its checks, the worker submits `bb report PASS --summary "Summary" --check "Check and outcome" --reference "PR URL or commit SHA"` before it exits. It can report `FAIL` or `BLOCKED` when appropriate, with `--blocker` required for `BLOCKED`. The monitor saves the worker report to the handoff after it flushes the final telemetry. The worker verdict and command exit status remain separate. A passing report goes to **In Review**.

If the worker exits without a report, or a stopped monitor leaves a staged `H-1.result.runtime.json`, review the available evidence and [record the result manually](tickets.md#record-a-result) after the worker has stopped.

## Worker telemetry

The monitor stores recognized structured events from Codex, Claude Code, and Antigravity in `.bb/.telemetry/workers.sqlite3` on the local filesystem. It records tool and command labels, exit codes when reported, workspace-relative file paths from structured operations, and model usage where the CLI exposes it. Command arguments, prompt or response text, raw stdout/stderr, and tool output are excluded from the database. Keep test reports or other artifacts as handoff evidence.

Codex usage is collected from completed turns. Claude Code and Antigravity usage is taken from their result summaries. The Board labels missing counters, partial coverage, CLI-reported cost, and estimated cost. Model and effort from assignment metadata or launch flags are marked requested until the CLI reports them. Other commands still produce process health and duration records.

To enable local cost estimates when the CLI does not report a cost, add `.bb/telemetry-prices.json`. Entries are indexed by CLI executable and model. Set rates in USD per million tokens, and put the source and effective date in `basis`. These illustrative values are for a fictitious model.

```json
{
  "codex": {
    "example-model": {
      "input_tokens": 2.0,
      "cache_read_tokens": 0.2,
      "cache_write_tokens": 2.0,
      "output_tokens": 8.0,
      "basis": "Example prices, effective 2026-01-01"
    }
  }
}
```

If a cache counter is unavailable, the estimate requires that category to have the same price as ordinary input. Runs covering multiple reported models have no single-model estimate. CLI-reported and estimated amounts are separate from billing, and the monitor makes no billing, model, or network requests of its own.

## Board notices

| Notice | Evidence |
| --- | --- |
| Long-running session | The active attempt has run for at least 30 minutes. |
| Worker may be stalled | The monitor is reachable and the CLI has produced no output for three minutes. |
| Monitor offline | The board has received no heartbeat for 30 seconds. The worker's state is unknown. |
| Rate limit reported | A recognized structured provider event reported a rate or quota limit. |
| Interrupt requested | The monitor forwarded an interrupt and the worker has yet to exit. |
| Interrupted | The worker ended on a signal or its CLI reported an interruption. |
| Waiting for input | The CLI reported that it stopped while waiting for input. |
| Worker exited | The process ended. Record the test outcome separately. |
| Worker exited with an error | The process returned a nonzero exit status. |
| Worker could not start | The monitor could not launch the command. |
| Not monitored | The assignment has no monitor record. |
| Monitoring data unavailable | The runtime record could not be read or interpreted. |

The board reads local records. Monitoring and board refresh do not make model inference calls. The worker command uses your provider plan or API normally.

When quota prevents progress, record a `BLOCKED` handoff with the blocker and the next step. Include a reset time in the notes if it is available. Decide when to retry or change providers, then create a new attempt. Worker health does not determine the test verdict.
