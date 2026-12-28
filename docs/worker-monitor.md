# Worker monitoring

Use `run` to assign and monitor a worker in one command. It selects the next attempt and creates its handoff before launching the CLI you supply.

```sh
./.bb/bb run T-1 worker-1 -- codex exec --json --dangerously-bypass-approvals-and-sandbox \
  'Read the guide, ticket, and handoff at BB_GUIDE_PATH, BB_TICKET_PATH, and BB_HANDOFF_PATH. Work in BB_WORKTREE_PATH, run the checks, commit verified changes, and submit the verdict with BB_CLI_PATH report.'
```

Put optional assignment flags before the ticket ID. For example, use `bb run --effort medium T-1 worker-1 -- COMMAND`. The worker CLI's own flags control the actual model and effort.

For an existing assignment, run the headless command after `monitor T-1 1 --`. The second argument is the handoff attempt number.

```sh
./.bb/bb monitor T-1 1 -- codex exec --json --dangerously-bypass-approvals-and-sandbox \
  'Read the guide, ticket, and handoff at BB_GUIDE_PATH, BB_TICKET_PATH, and BB_HANDOFF_PATH. Work in BB_WORKTREE_PATH, run the checks, commit verified changes, and submit the verdict with BB_CLI_PATH report.'
```

For Claude Code, use `claude -p --verbose --output-format stream-json --dangerously-skip-permissions <prompt>` after `--`. For Antigravity, use `agy -p <prompt> --output-format stream-json --dangerously-skip-permissions`. Include the model and effort flags supported by that CLI when you want to pin them.

A terminal launch forwards the worker CLI output and reports its exit status. The worker writes stdout and stderr directly to local files under `.bb/.telemetry/streams/T-1/H-1/`; the monitor reads them and publishes a heartbeat and read offsets about every five seconds. If the monitor crashes, the worker may continue writing, but its status and final exit code are not automatically recoverable. An offline attempt can use `./.bb/bb recover-trace T-1 1` or **Recover available trace** on the live Board. Recovery makes a separate bounded replay of complete stdout lines and a bounded stderr preview; it reports bytes examined, saved read offsets, unparsed lines, truncation and detection time. The replay can overlap the original trace. When the original worker PID and start marker are available, the Board also starts a replacement trace monitor that refreshes this replay while the original process remains observable; `recover-trace T-1 1 --follow` does the same in a terminal. The replacement never starts or signals a worker and cannot recover its exit code or apply its verdict automatically. Where no process identity is available, the Board takes a one-time snapshot; repeat recovery to include later output. Recovery cannot recover output the CLI never wrote, and treats worker status as unknown.

While the live Board server is running, it checks for offline monitors and starts one replacement trace monitor when the saved worker PID and start marker still match. Automatic detection depends on the Board server being up; a failed recovery requires inspection and can be retried with the Board or CLI. A matching process marker is used only to decide whether to follow a stream, not to claim a successful worker outcome or send signals.

Raw stream files contain unredacted provider output and may include secrets and sensitive project data. They are private local files, retained until manually deleted and are not size-capped while the worker is running. Ensure sufficient disk space; a full disk can affect the worker. Redaction applies to the separate trace and recovery views only and is best effort. Do not share raw files without inspecting them.

After running its checks, the worker saves review evidence under `BB_EVIDENCE_DIR` and submits `"$BB_CLI_PATH" report PASS --summary "Summary" --check "Check and outcome" --reference "PR URL or commit SHA" --evidence "$BB_EVIDENCE_DIR/verification.log"` before it exits. Use real test output, screenshots, recordings, or an accessible HTTP(S) evidence URL as appropriate. FAIL also requires evidence. BLOCKED requires `--blocker` and can be reported without evidence if producing it is impossible. Explain the limitation. The report is staged until the command exits. The monitor then verifies the worktree and branch, records the worker HEAD and applies the report. It captures the final Git snapshot before the monitor command returns. A passing report goes to **In Review**. The command exit status is tracked independently.

If the worker exits and the handoff still has no verdict, review the evidence, including any staged `H-1.result.runtime.json`, and [record the result manually](tickets.md#record-a-result). Check the handoff for the final verdict.

## Worker worktrees

Monitored launches require bb_mini at the root of a Git project with at least one commit. Each attempt runs in its own checkout at `.bb/.worktrees/T-1/H-1` in an installed project. The default branch is `bb/T-1/H-1`, created from the project checkout's current commit. A retry gets a new worktree and default branch for its attempt number.

Use `--branch` on `run` or `assign` to select a local branch. bb_mini creates it if needed. To start a new branch from a specific commit, pass `--base-commit REF` before the ticket ID on `run` or `monitor`. For an existing branch, that commit must be in its history. If the branch is checked out elsewhere, the launch stops before starting the worker. After resolving a worktree setup failure, use `bb monitor` with the same handoff. For other attempts that already have a monitor record, record the outcome before starting a new attempt.

Relative worker paths resolve from the worker checkout. The monitor supplies absolute paths for the guide, ticket, handoff, and reporting command in `BB_GUIDE_PATH`, `BB_TICKET_PATH`, `BB_HANDOFF_PATH`, and `BB_CLI_PATH`. The handoff and Board show the branch and worktree. Worktrees and branches stay available through review and are [cleaned after the merge is recorded](tickets.md#review-and-merge).

## Worker permissions

There are two permission boundaries. The launching session must be able to run the provider CLI, access its authentication and network, write `.bb`, and update the Git common directory and refs to create the worktree and branch. The worker then needs access to its worktree, the original `.bb` directory for `bb report`, and any Git or network operations required by the ticket. A child process cannot grant itself access denied by the parent's sandbox. A provider's own worker sandbox can impose additional restrictions.

The commands above launch workers with the provider's full-permission flag, so workers do not wait for routine approval prompts. Full permission can allow actions outside the project and disable provider sandboxing; use it in a trusted environment. Parent sandbox restrictions and provider or organization policies can still apply. A direct `bb run` or `bb monitor` executes the command you supply and does not add permission flags for you. If the user asks for a narrower permission mode, configure it explicitly in that command instead of using the full-permission flag.

If worktree creation or the worker reports `Permission denied`, `Operation not permitted`, a read-only filesystem, or an unavailable approval, report the failing operation and path to the user. Check whether the denial is in the launching session or the worker. If the parent session cannot obtain the required access, tell the user to enable full permission/full access for the launching session. After checking the handoff state, use `bb monitor` to retry a worktree setup failure; other monitored attempts may require a new handoff after their result is recorded. Do not assume every launch failure is a permission problem.

## Worker telemetry

The monitor stores summarized events and usage in `.bb/.telemetry/workers.sqlite3`. It also stores a per-attempt provider-event trace and Git snapshot under `.bb/.telemetry/traces/T-1/H-1/`. The Board displays event payloads and Git evidence separately. Trace data can include command arguments, tool inputs, outputs, responses, diffs, and file contents. Known secret patterns are redacted on a best-effort basis; this does not guarantee removal of sensitive data. Reasoning and thinking blocks are omitted. Files are local and excluded from Git by `.telemetry/.gitignore`; traces remain until manually deleted. Restrict access to the project and inspect trace contents before sharing a Board snapshot.

The trace is limited to 4 MiB per attempt and 32 KiB per event. An event exceeding the limit is replaced with a truncation marker; if the total limit is reached, later events are omitted. Git snapshots include base-to-HEAD, staged and unstaged diffs, status, and up to 100 untracked files, with size limits and binary contents omitted. The Board marks known truncation, missing provider terminal events, and capture errors. Events are labeled by monitor receive time, not necessarily provider event time. Trace capture is not a complete operating-system audit: providers can omit actions or details, and a Git snapshot records state at exit only.

Codex usage is collected from completed turns. Claude Code and Antigravity usage is taken from their result summaries. The Board labels missing counters, partial coverage, CLI-reported cost, and estimated cost. Model and effort from assignment metadata or launch flags are marked requested until the CLI reports them. Other commands still produce process health and duration records.

### Model token usage

| Operation | Model token usage |
| --- | --- |
| Interactive AI coordination, planning, and review | Uses tokens in the coordinating AI session, outside the Board's worker totals. |
| Worker launch or retry | Uses tokens when the selected CLI calls its model. Worker analysis of files, logs, or evidence also uses tokens. |
| Deterministic tests, builds, linting, and scripted browser checks | The commands themselves use no model tokens. An AI session interpreting their output uses tokens in that session. |
| Creating or assigning tickets, recording verdicts, Board refresh, telemetry, monitor recovery, and worktree cleanup | These operations run without model inference. |
| GitHub PR and CI verification or model catalog sync | Uses GitHub API requests or provider metadata reads, respectively, without model inference. |

Board usage reflects counters reported by monitored worker CLIs, including cache counters when available. Provider billing and quota accounting can differ from those counts.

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
| Worker worktree issue | The monitor recorded a worktree setup or verification error. |
| Not monitored | The assignment has no monitor record. |
| Monitoring data unavailable | The runtime record could not be read or interpreted. |

When quota prevents progress, record a `BLOCKED` handoff with the blocker and the next step. Include a reset time in the notes if it is available. Decide when to retry or change providers, then create a new attempt. Worker health does not determine the test verdict.

## Questions for the user

A monitored worker can run `"$BB_CLI_PATH" ask "Your question"` to wait for a user decision. The live Board shows **Waiting for input** under Worker monitors; the answer is returned as the command output, so the provider continues its existing session. The worker must choose to call this command; arbitrary provider prompts are not automatically intercepted. Worker CLI tool timeouts can interrupt the wait.

Questions and answers are stored in the attempt's private `H-N.questions.runtime.json` and shown in the handoff on the Board. They may contain sensitive project information. The Board shows an answer as sent until the command reads it; if the worker or monitor stops, delivery is not guaranteed. A Board restart preserves pending questions. An offline monitor cannot accept an answer because the worker's status is unknown.

If the monitor goes offline while a question awaits an answer, `bb ask` marks the question interrupted and exits with an error. An answer already saved can still be received.
