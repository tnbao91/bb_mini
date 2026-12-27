# Worker monitoring

Assign an attempt before running its worker. To collect health information, run the worker as a headless command after `monitor T-1 1 --`. The second argument is the handoff attempt number.

```sh
./.bb/bb monitor T-1 1 -- codex exec --json \
  "Read .bb/tickets/T-1.md and .bb/handoffs/T-1/H-1.md. Implement the ticket and run its verification checks."
```

For Claude Code, use `claude -p --verbose --output-format stream-json <prompt>` after `--`. For Antigravity, use `agy -p <prompt> --output-format stream-json`. Include the model and effort flags supported by that CLI when you want to pin them.

The monitor forwards CLI output to the terminal, publishes a heartbeat about every five seconds, and records status in `.bb/handoffs/T-1/H-1.runtime.json` for attempt 1. It reports the worker command's exit status. Wait for the monitored command to exit before recording its result. For a worker launched from a separate session without the monitor, [record a handoff result](tickets.md#record-a-result) after the work.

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
