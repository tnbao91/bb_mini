# Board

Run the live board from the root of an installed project:

```sh
./.bb/bb serve
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). To use another port, run `./.bb/bb serve --port 8766`. From the bb_mini source checkout, use `./bb serve`.

Create tickets with `bb new`. To edit a ticket, change its Markdown and run `bb touch T-1` to record the update. Start each worker from a terminal with `bb run` or `bb monitor`. Review feedback and merge recording also use the CLI. [Tickets and handoffs](tickets.md) · [Worker monitoring](worker-monitor.md)

Use **Tickets** to see completion and the status breakdown. Select **Open tickets**, **In progress**, **Awaiting review**, or **Blocked** to filter the results below. Search by ID, title, or worker. On a phone, open **Filters** for status, ticket type, and sorting. Narrow screens start in **List**. Switch to **Board** to group tickets by status.

Open a ticket to see its newest handoff, verdict, checks, evidence, and ticket record in a centered dialog on desktop and a full-screen dialog on mobile. Monitored attempts show process status, usage, cost when available, and a **Worker activity** section. Ticket totals include failed and blocked attempts and show telemetry coverage. Links from **Worker monitors** and **Performance** open the matching handoff.

Open **Attempt investigation** in a handoff to inspect commands, observed tool results, turn or session usage, and signals worth reviewing. Follow the event links to view the captured inputs and outputs. New captures also identify the byte range in the original stdout log. The monitor uses provider-reported duration when available and otherwise shows the time between receiving the matched start and end events. Overlapping matched tool intervals count once toward elapsed time. Time outside those intervals stays unattributed. Costs remain at the scope reported by the provider.

The panel flags operations and gaps in captured activity of at least 30 seconds, exact repeats of a command with the same reported failure, and observed changes outside **Allowed Files**. When a tool's finish event is missing after 30 seconds, the signal shows the time since its start was observed and its duration stays unknown. Scope comparison uses the explicit project-relative files and directories saved when the worker launched. Directory entries end in `/`. An older attempt without a saved scope shows that its launch-time list is unavailable. Open the linked event or Git evidence to evaluate the signal before intervening.

**Worker report staged · not applied** shows a submitted verdict that has yet to be recorded in the handoff. If the monitor rejected it, the details show the recorded reason and how to recover. The ticket's handoff status updates when a verdict is applied.

For each handoff, **Evidence** shows submitted links and previews managed local screenshots and supported videos on the live Board. Other managed files open or download via the evidence link. Local evidence is not embedded in exported snapshots. After verified merge and successful worktree cleanup, submitted managed files are removed and the handoff records that cleanup; unreported files block cleanup, and external links and project files are never deleted. Review the evidence before merging.

Code fences with a supported language, recognized untracked files, and captured shell commands use the bundled highlight.js syntax highlighter; unknown languages remain plain text. Trace events also show up to three explicitly labeled code snippets separately from the original JSON. JSON events and Git diffs keep their own colors and the original content. The highlighter works in offline snapshots. Large code blocks over 64 KiB remain plain text.

Open **Worker activity** to see captured events, Git evidence and recovered output when available. Expand **Monitor summary** for status changes and the monitor’s short event descriptions. On older attempts with summary data only, the summary opens by default. Use **Open expanded trace** to inspect the currently displayed events in a larger view, search or filter them by event type, toggle line wrapping, and copy individual blocks. The expanded view is a snapshot taken when opened; close and reopen it to see updates. For monitored runs, the live Board shows the latest 40 trace events and links to the full activity log; if only recovered trace files are available, it shows all available captured events. Snapshot exports contain the captured trace available at export time. Capture limits, recovery notices, and redaction caveats still apply.

## Performance

The ticket leaderboard groups by provider, model, effort, type, domain, and difficulty. Choose a specific type, domain, and difficulty to rank configurations by cost, quality, or elapsed time. Historical groups with missing labels remain visible without a rank. Open **Dates, ranking and cost basis** to adjust the leaderboard. Its date filters work in the live Board and exported snapshots. On narrow screens, each configuration appears as a card with the same metrics and evidence links. They use the first monitored attempt in UTC and keep all attempts for each matching ticket. The scatter plot compares completion or first-pass rate against median cost. Effort bars show completion, first-pass rate, and cost for the selected model.

Expand **Attempt-level telemetry** for sample sizes, outcomes, median and p90 worker duration, usage and cost coverage, and contributing handoffs. Its first-pass rate is the share of judged first attempts with a `PASS` and no requested changes. This table has its own provider, type, and difficulty filters. On the live Board, **Apply attempt dates** filters this table by run start in UTC. The leaderboard uses its own dates and the first monitored attempt of each ticket.

A ticket is completed when its merge is recorded. The evaluated count includes completed tickets and tickets counted as **Needs Work**. A `PASS` returned for changes counts as **Needs Work** while that handoff is the latest attempt. A latest verdict of `FAIL` also counts as **Needs Work** when that worker exited normally. Pending, blocked, and infrastructure outcomes are outside the evaluated count. Completion and first-pass rates both use that count as their denominator. A first pass requires completion after one attempt with no requested changes.

Cost per completed ticket sums every monitored attempt and requires a complete amount for the chosen cost basis on each attempt. The Board shows coverage for CLI-reported and estimated costs. Elapsed time runs from the first monitored attempt to the recorded merge and includes review and waiting. Ticket evidence also shows worker runtime.

Tickets with multiple configurations are excluded from individual rankings and listed separately with per-attempt and total costs when available. Unmonitored or ambiguous configurations are excluded. A requested model or effort is not proof the CLI actually used it. Rankings are descriptive and are not causal comparisons: ticket differences, incomplete coverage, and small samples can distort them.

The initial thresholds for ranking and recommendations are 20 evaluated tickets, 10 completed tickets, 80% completion, and 80% cost coverage. The leaderboard and CLI start with the most recent 180 UTC days. The optional `.bb/performance-policy.json` object can override `evaluated`, `completed`, `quality`, `cost_coverage`, `cost_gap`, `catalog_max_age_days`, and `recent_days`. Their defaults are `20`, `10`, `0.8`, `0.8`, `0.2`, `30`, and `180` respectively. An invalid policy displays an error in the Board's Performance view. Tickets and Worker monitors remain available.

`./.bb/bb performance --type bug --domain frontend --difficulty easy` returns ticket metrics and a machine-readable recommendation. The default cost basis is estimated. Use `--cost-basis reported` for CLI-reported costs, `--since` and `--until` for UTC first-attempt dates, `--all-time` to remove the default recent window, and `--details` for ticket evidence. Clear the leaderboard's **From (UTC)** field to include all currently loaded dates.

Both the leaderboard and the CLI require CLI-reported model and effort on evaluated tickets. A group with pending or provisional failed tickets needs review. Ranking by cost and automatic selection require a known median cost, including when the coverage threshold is zero. The leaderboard also checks elapsed-time coverage when ranking by time. The CLI checks for a fresh catalog entry matching the model and effort. With multiple eligible configurations, the lowest median cost must be below the next median by at least the configured `cost_gap` fraction, with non-overlapping approximate cost intervals. The CLI returns `selected`, `review`, or `insufficient`; use the user's explicit choice when provided. The recommendation is based on observed runs.

## Appearance

The Board opens in dark theme. Select **Theme** in the header to switch to light or dark. The live Board and its timeline share the browser preference. Exported snapshots also support both themes offline, with the preference retained when the browser allows local storage for the file.

## Refresh and ticket timestamps

The visible tab refreshes every **60 seconds**. Use **Refresh** to read the local records immediately.

If a ticket or one of its handoffs cannot be read, the Board lists its ID above the columns. The CLI includes those IDs in `metrics.skipped_tickets`, reports statistics for readable records, and requires review before selecting a model configuration. Fix the Markdown record to include that ticket again.

Ticket cards show the latest recorded update, and ticket details show creation, latest recorded update, and completion. Times use the browser's local time zone; sorting by update works within each status. Updates include recorded assignments, results, reviews, and merges. After editing ticket content directly, run `bb touch T-1` to record that update; edits made without this step are not tracked. Older tickets show **Not recorded** when a timestamp is unavailable. Completion means the merge was recorded, even if worker cleanup is still pending.

## Worker monitors

Open **Workers** to see the latest handoff for each assigned ticket. Each monitor card links directly to its handoff and shows the available actions. Use **Active**, **Needs attention**, or **Ended** to focus the list. On the live Board, this view refreshes every five seconds while open and visible.

When a monitored worker invokes `bb ask`, **Worker monitors** displays its question and **Waiting for input**. Submit an answer there; the status remains **Answer sent · awaiting worker** until the waiting command receives it. The exchange is also shown in the attempt handoff.

Use **Stop worker** and confirm to stop the selected worker process and close its monitor after it records the final telemetry. The monitor requests termination and waits up to ten seconds before forcing an unresponsive worker to stop. A stop leaves the process marked interrupted and keeps its logs and any worker report already submitted. An offline monitor or a monitor started with an older release has no stop button. When a monitor is offline, **Recover available trace** makes a separate snapshot of the available stdout and, when process identity is available, starts a replacement trace monitor to follow it. It does not restart or stop the worker, recover its exit code or determine its outcome; inspect the process and staged report before taking manual action.

## Export a snapshot

```sh
./.bb/bb board --output /path/to/board.html
```

Run `./.bb/bb board` to export a standalone snapshot to `board.html` under the workflow root. Use `--output` to choose another path. Live and snapshot use the same template and design assets. The snapshot embeds its styles and scripts so it can open offline.
