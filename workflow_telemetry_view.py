"""Read worker telemetry and summarize monitored handoffs for the Board."""

from collections import defaultdict
from datetime import datetime, timezone
from html import escape
import json
from math import ceil
import sqlite3
from statistics import median
from time import time
from urllib.parse import urlencode

from worker_telemetry import TOKEN_KEYS, database_path, read_connection
from worker_trace import trace_dir

EVENT_LIMIT = 40
MEASURES = dict(zip(
    (*TOKEN_KEYS, "reported_cost_usd", "estimated_cost_usd"),
    ("Input", "Cache read", "Cache write", "Output", "CLI cost", "Estimated cost"),
))


def text(value):
    return escape(str(value))


def observed_time(value):
    try:
        if type(value) not in (int, float):
            return "unknown"
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OSError, OverflowError, ValueError):
        return "unknown"


def load_telemetry(root, attempts):
    if not database_path(root).exists():
        return {}
    runs = {}
    with read_connection(root) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        for ticket_id, handoffs in attempts.items():
            for handoff, _ in handoffs:
                key = (ticket_id, handoff["attempt"])
                row = conn.execute("SELECT * FROM runs WHERE ticket_id = ? AND attempt = ?", key).fetchone()
                if row is None:
                    continue
                run = dict(row)
                run["usage"] = json.loads(run["usage"])
                run["events"] = conn.execute(
                    """SELECT at, kind, detail FROM events WHERE run_id = ?
                       ORDER BY sequence DESC LIMIT ?""",
                    (run["id"], EVENT_LIMIT + 1),
                ).fetchall()
                run["trace"] = read_trace(root, ticket_id, handoff["attempt"])
                runs[key] = run
    return runs


def usage_summary(runs, *, coverage=False, population=None):
    measures = []
    for key, label in MEASURES.items():
        recorded = [run["usage"][key] for run in runs if key in run["usage"]]
        if not recorded:
            continue
        total = sum(recorded)
        value = f"${total:,.6f}" if key.endswith("_usd") else f"{total:,}"
        count = len(recorded)
        population_size = len(runs) if population is None else population
        relevant_partial = any(run["usage_partial"] for run in runs if key in run["usage"])
        suffix = f" ({count}/{population_size} attempts)" if coverage else ""
        if relevant_partial or count < population_size:
            suffix += " · partial"
        measures.append(f"{label} {value}{suffix}")
    return " · ".join(measures) or "Usage and cost unavailable"


def run_labels(run, handoff):
    provider = handoff.get("provider")
    if provider:
        provider = f"{provider} (requested)"
    elif run.get("provider"):
        provider = f"{run['provider']} ({run['cli']} CLI)" if run.get("cli") else run["provider"]
    else:
        provider = "Unknown provider"
    model = run["model"] or "Unknown model"
    effort = run["effort"] or "Unknown effort"
    if run["model"] and not run["model_reported"]:
        model += " (requested)"
    if run["effort"] and not run["effort_reported"]:
        effort += " (requested)"
    return provider, model, effort


def evidence_link(value):
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        return f"<a href='{text(value)}' rel='noreferrer'>{text(value)}</a>"
    return text(value)


def event_list(events):
    items = []
    for event in events:
        at = datetime.fromtimestamp(event["at"], tz=timezone.utc)
        when = f"<time datetime='{at.isoformat()}' title='{at.isoformat()}'>{at:%H:%M:%S} UTC</time>"
        detail = f" · {text(event['detail'])}" if event["detail"] else ""
        items.append(f"<li>{when} · {text(event['kind'])}{detail}</li>")
    return "<ol class='worker-events'>" + "".join(items) + "</ol>"


def read_trace(root, ticket, attempt):
    directory = trace_dir(root, ticket, attempt)
    if not directory.is_dir():
        return None
    try:
        events = []
        malformed = False
        try:
            with (directory / "events.jsonl").open(encoding="utf-8") as source:
                for line in source:
                    try:
                        entry = json.loads(line)
                        if not isinstance(entry, dict) or not isinstance(entry.get("event", {}), dict):
                            raise ValueError
                        events.append(entry)
                    except ValueError:
                        malformed = True
        except FileNotFoundError:
            malformed = True
        try:
            status = json.loads((directory / "status.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            status = {"running": True}
        if not isinstance(status, dict):
            status = {"error": True}
        if malformed:
            status["error"] = True
        try:
            git = json.loads((directory / "git.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            git = None
        try:
            recovery = json.loads((directory / "recovery.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            recovery = None
        try:
            follow = json.loads((directory / "follow.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            follow = None
        if git is not None and (not isinstance(git, dict) or not isinstance(git.get("sections"), dict)):
            status["error"] = True
            git = None
        return {"events": events, "status": status, "git": git, "recovery": recovery, "follow": follow}
    except (OSError, ValueError, TypeError):
        return {"events": [], "status": {"error": True}, "git": None}


def trace_event_list(events, prefix="trace"):
    items = []
    for index, entry in enumerate(events):
        event = entry.get("event", {})
        kind = event.get("type") or event.get("event") or entry.get("event_type") or "unknown"
        nested = event.get("item") or event.get("step_update") or {}
        if not isinstance(nested, dict):
            nested = {}
        subtype = nested.get("type") or nested.get("tool_name") or nested.get("step_type") or ""
        info = nested.get("tool_info") if isinstance(nested.get("tool_info"), dict) else {}
        params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        action = nested.get("command") or params.get("CommandLine") or params.get("Path") or ""
        if not isinstance(action, str):
            action = ""
        action = action[:180] + ("…" if len(action) > 180 else "")
        exit_code = nested.get("exit_code")
        outcome = f" · exit {exit_code}" if type(exit_code) is int else ""
        duration = nested.get("duration_seconds")
        if type(duration) in (int, float) and 0 <= duration < 10**9:
            outcome += f" · {duration:.2f}s"
        when = datetime.fromtimestamp(entry.get("received_at", 0), tz=timezone.utc).strftime("%H:%M:%S UTC")
        payload = json.dumps(event, ensure_ascii=False, indent=2) if event else (
            "Event exceeded capture limit. Preview:\n" + str(entry.get("preview", "")))
        label = f"{when} · {kind} {subtype} {action}{outcome}"
        key = f"{prefix}-event-{entry.get('sequence', index)}"
        items.append(f"<li><details data-detail='{text(key)}'><summary>{text(label)}</summary>"
                     f"<pre>{text(payload)}</pre></details></li>")
    return "<ol class='worker-events'>" + "".join(items) + "</ol>"


def trace_evidence(trace, *, limit=None, prefix="trace"):
    if trace is None:
        return "<p>Detailed trace unavailable for this attempt.</p>"
    status = trace["status"]
    notes = []
    if status.get("running"):
        notes.append("Capture is still running; Git evidence is recorded at exit.")
    if status.get("offline"):
        notes.append("Monitor offline; worker status and missing output are unknown. Last heartbeat: " + observed_time(status.get("last_heartbeat_at")))
    if status.get("truncated"):
        notes.append("Trace was truncated; some event data is missing.")
    if status.get("error") or status.get("telemetry_error"):
        notes.append("Trace capture or storage reported an error.")
    if not status.get("running") and not status.get("terminal_seen"):
        notes.append("Provider terminal event was not observed by the original monitor.")
    events = trace["events"]
    shown = events[-limit:] if limit else events
    note = f"Showing latest {len(shown)} of {len(events)} captured events." if limit and len(events) > limit else ""
    notices = "".join(f"<p>{text(item)}</p>" for item in [*notes, note] if item)
    body = trace_event_list(shown, prefix) if shown else "<p>No detailed events captured.</p>"
    search = ("<label>Filter captured events <input type='search' placeholder='Tool, command, path or error' "
              "oninput=\"for(const row of this.parentNode.nextElementSibling.querySelectorAll('li')) "
              "row.hidden=!row.textContent.toLowerCase().includes(this.value.toLowerCase())\"></label>")
    git_html = ""
    recovery_html = ""
    recovery = trace.get("recovery")
    follow = trace.get("follow")
    if isinstance(recovery, dict):
        recovered = recovery.get("events", [])
        if not isinstance(recovered, list):
            recovered = []
        original = [entry.get("event") for entry in events]
        common = 0
        for before, after in zip(original, recovered):
            if before is None or before != after:
                break
            common += 1
        aligned = common == min(len(original), len(recovered))
        visible = recovered[common:] if aligned else recovered
        overlap = (f"{common} events match the original trace and are not repeated. " if aligned else
                   "Event overlap could not be matched reliably; the replay is shown separately and may overlap. ")
        recovered_rows = "".join(f"<li><details data-detail='{text(prefix)}-recovered-{index + (common if aligned else 0)}'><summary>Recovered event {index + 1 + (common if aligned else 0)}</summary>"
                                 f"<pre>{text(json.dumps(item, ensure_ascii=False, indent=2))}</pre></details></li>"
                                 for index, item in enumerate(visible))
        follow_text = (f"Replacement monitor: {text(follow.get('phase'))}; heartbeat: {text(observed_time(follow.get('heartbeat_at')))}. "
                       if isinstance(follow, dict) else "")
        recovery_html = (f"<details data-detail='{text(prefix)}-recovery'><summary>Recovered stdout · {len(recovered)} events</summary>"
                         f"<p>Original monitor PID: {text(recovery.get('monitor_pid') or 'unknown')}; "
                         f"last heartbeat: {text(observed_time(recovery.get('last_heartbeat_at')))}; first recovery: {text(observed_time(recovery.get('detected_at')))}; last replay: {text(observed_time(recovery.get('updated_at')))}. "
                         f"Bytes: {text(recovery.get('recovered_to'))}/{text(recovery.get('source_size'))}; "
                         f"unparsed lines: {text(recovery.get('unparsed_lines'))}; truncated events: {text(recovery.get('truncated_events'))}. "
                         f"Last saved stdout read offset (not a durable parsing checkpoint): {text(recovery.get('previous_stdout_offset'))}; "
                         f"stderr bytes: {text(recovery.get('stderr_recovered_to'))}/{text(recovery.get('stderr_size'))}, "
                         f"last saved read offset: {text(recovery.get('previous_stderr_offset'))}. "
                         f"{follow_text}{overlap}Worker status and output not present in the saved streams are unknown.</p>"
                         f"<details data-detail='{text(prefix)}-ranges'><summary>Unparsed or truncated byte ranges</summary>"
                         f"<pre>{text(json.dumps(recovery.get('uncertain_ranges', []), ensure_ascii=False, indent=2))}</pre>"
                         f"<p>Additional ranges omitted: {text(recovery.get('ranges_omitted', 0))}. "
                         f"Unscanned stdout bytes: {text(recovery.get('unread_bytes', 0))}.</p></details>"
                         f"<ol>{recovered_rows}</ol><details data-detail='{text(prefix)}-stderr'><summary>Recovered stderr</summary>"
                         f"<pre>{text(recovery.get('stderr_text') or 'No stderr captured.')}</pre></details></details>")
    if trace["git"]:
        sections = trace["git"].get("sections", {})
        pieces = []
        for key, title in (("status", "Worktree status"), ("committed", "Committed diff from base"),
                           ("staged", "Staged diff"), ("unstaged", "Unstaged diff"),
                           ("untracked", "Untracked paths")):
            section = sections.get(key, {})
            suffix = " · truncated" if section.get("truncated") else ""
            content = section.get("error") or section.get("text") or "No changes."
            pieces.append(f"<details data-detail='{text(prefix)}-git-{text(key)}'><summary>{text(title + suffix)}</summary><pre>{text(content)}</pre></details>")
        for index, item in enumerate(trace["git"].get("untracked_files", [])):
            suffix = " · truncated" if item.get("truncated") else ""
            content = item.get("error") or item.get("note") or item.get("text") or "Empty file."
            pieces.append(f"<details data-detail='{text(prefix)}-untracked-{index}'><summary>Untracked: {text(item.get('path', 'unknown') + suffix)}</summary>"
                          f"<pre>{text(content)}</pre></details>")
        git_html = (f"<details data-detail='{text(prefix)}-git'><summary>Git evidence · base {text(trace['git'].get('base', 'unknown'))}</summary>"
                    + "".join(pieces) + "</details>")
    return ("<p>Provider events and Git evidence may omit activity. Redaction is best effort; "
            "trace can contain sensitive data.</p>" + notices + search + body + recovery_html + git_html)


def render_run(run, handoff, *, live, incomplete=False, runtime=None):
    elapsed = f" · {run['finished'] - run['started']:.1f}s" if run["finished"] is not None else ""
    exit_code = f" · exit {run['exit_code']}" if run["exit_code"] is not None else ""
    configuration = " / ".join(run_labels(run, handoff))
    metrics = usage_summary([run])
    if not any(key.endswith("_usd") for key in run["usage"]) and metrics != "Usage and cost unavailable":
        metrics += " · Cost unavailable"
    basis = run["usage"].get("estimate_basis")
    estimate = f"<p>Estimate basis {text(basis)}</p>" if basis else ""
    capture = "<p>Telemetry capture may be incomplete.</p>" if incomplete else ""
    events = run["events"]
    timeline = ""
    if events:
        note = ""
        if len(events) > EVENT_LIMIT:
            note = f"<p>Showing the latest {EVENT_LIMIT} events.</p>"
        all_events = f"<p><a href='/worker-events?{urlencode({'run': run['id']})}'>Full timeline</a></p>" if live else ""
        timeline = (
            f"<details data-detail='run-{run['id']}-events'><summary>Worker timeline</summary>"
            f"{event_list(reversed(events[:EVENT_LIMIT]))}{note}{all_events}</details>"
        )
    trace = run.get("trace")
    if trace is not None and runtime and runtime.get("phase") in ("starting", "running"):
        heartbeat = runtime.get("last_heartbeat_at")
        if type(heartbeat) in (int, float) and time() - heartbeat >= 30:
            trace["status"].update(running=False, offline=True, last_heartbeat_at=heartbeat)
    trace_link = (f"<p><a href='/worker-events?{urlencode({'run': run['id']})}'>Full detailed trace</a></p>"
                  if live and trace is not None else "")
    trace_prefix = f"run-{run['id']}"
    detailed = (f"<details data-detail='run-{run['id']}-trace'><summary>Detailed worker trace</summary>"
                f"{trace_evidence(trace, limit=40 if live else None, prefix=trace_prefix)}"
                f"{trace_link}</details>"
                if trace is not None else "")
    return (
        f"<p>{text(configuration)}</p>"
        f"<p>Process {text(run['phase'])}{elapsed}{exit_code}</p>"
        f"<p>{text(metrics)}</p>{estimate}{capture}{timeline}{detailed}"
    )


def render_ticket_totals(runs, attempts):
    if not runs:
        return "<p class='empty-message'>No monitored attempts yet. Start a worker with bb run to collect usage and outcomes.</p>"
    counts = {result: sum(handoff["result"] == result for handoff, _ in attempts)
              for result in ("PASS", "FAIL", "BLOCKED")}
    outcomes = " · ".join(f"{count} {result}" for result, count in counts.items() if count)
    duration = sum(run["finished"] - run["started"] for run in runs if run["finished"] is not None)
    return (
        f"<p>{len(runs)}/{len(attempts)} monitored · {duration:.1f}s recorded"
        f"{' · ' + outcomes if outcomes else ''}</p>"
        f"<p>{text(usage_summary(runs, coverage=True, population=len(attempts)))}</p>"
    )


def ticket_label(ticket, field):
    value = ticket.get(field)
    return value.strip().casefold() if isinstance(value, str) and value.strip() else "unclassified"


def render_comparison(tickets, attempts, runs, *, unavailable=False, live=False, since=None, until=None):
    if unavailable:
        return "<p>Worker telemetry unavailable.</p>"
    groups = defaultdict(list)
    completed_cost = {"reported_cost_usd": [], "estimated_cost_usd": []}
    merged_count = 0
    for ticket_id, handoffs in attempts.items():
        ticket = tickets[ticket_id]
        ticket_runs = []
        for handoff, _ in handoffs:
            run = runs.get((ticket_id, handoff["attempt"]))
            ticket_runs.append(run)
            day = datetime.fromtimestamp(run["started"], timezone.utc).date() if run else None
            if run and (since is None or day >= since) and (until is None or day <= until):
                key = (*run_labels(run, handoff), ticket_label(ticket, "type"), ticket_label(ticket, "difficulty"))
                groups[key].append((run, handoff, ticket_id))
        if ticket.get("merge"):
            merged_count += 1
            for key in completed_cost:
                if ticket_runs and all(run and key in run["usage"] and not run["usage_partial"] for run in ticket_runs):
                    completed_cost[key].append(sum(run["usage"][key] for run in ticket_runs))
    if not runs:
        return ""
    cost_text = []
    for key, values in completed_cost.items():
        if values:
            cost_text.append(f"{MEASURES[key]} per merged ticket, all time ${sum(values) / len(values):.6f} "
                             f"({len(values)}/{merged_count} merged tickets covered)")
    rows = []
    for (provider, model, effort, kind, difficulty), group in sorted(groups.items()):
        verdicts = [handoff["result"] for _, handoff, _ in group]
        returned = sum(bool(handoff.get("review")) for _, handoff, _ in group)
        retries = sum(handoff["attempt"] > 1 for _, handoff, _ in group)
        quota_blocks = sum(handoff["result"] == "BLOCKED" and run["phase"] == "rate_limited"
                           for run, handoff, _ in group)
        quota_label = f" ({quota_blocks} rate limited)" if quota_blocks else ""
        outcomes = " · ".join(f"{number} {label}" for number, label in (
            (verdicts.count("PASS"), "pass"), (verdicts.count("FAIL"), "fail"),
            (verdicts.count("BLOCKED"), "blocked" + quota_label), (verdicts.count(None), "pending"),
            (returned, "returned"),
        ) if number)
        first = [handoff for _, handoff, _ in group if handoff["attempt"] == 1 and handoff["result"]]
        first_pass = sum(handoff["result"] == "PASS" and not handoff.get("review") for handoff in first)
        rate = f"{first_pass}/{len(first)} ({first_pass / len(first):.0%})" if first else "No judged first attempt"
        durations = sorted(run["finished"] - run["started"] for run, _, _ in group if run["finished"] is not None)
        timing = f"{median(durations):.1f}s / {durations[ceil(len(durations) * .9) - 1]:.1f}s" if durations else "—"
        links = " · ".join(
            f"<a href='#attempt-{text(ticket_id)}-{handoff['attempt']}'>{text(ticket_id)} H-{handoff['attempt']}</a>"
            for _, handoff, ticket_id in group
        )
        rows.append(
            f"<tr data-provider='{text(provider)}' data-type='{text(kind)}' data-difficulty='{text(difficulty)}'>"
            f"<th scope='row' class='configuration'><strong>{text(model)}</strong>"
            f"<small>{text(provider)} · {text(effort)}</small></th>"
            f"<td>{text(kind)} / {text(difficulty)}</td>"
            f"<td>{len(group)} attempts · {len({item[2] for item in group})} tickets · {retries} retries</td>"
            f"<td>{outcomes}</td>"
            f"<td>{rate}</td><td>{timing}</td>"
            f"<td class='usage-column'>{text(usage_summary([run for run, _, _ in group], coverage=True))}</td>"
            f"<td><details><summary>Attempts</summary>{links}</details></td></tr>"
        )
    filters = ""
    for name, label, position in (("provider", "Provider", 0), ("type", "Ticket type", 3), ("difficulty", "Difficulty", 4)):
        options = "".join(f"<option>{text(option)}</option>" for option in sorted({key[position] for key in groups}))
        filters += (f"<label>{label} <select data-filter='{name}'>"
                    f"<option value=''>All</option>{options}</select></label>")
    dates = ""
    if live:
        clear_dates = "<a href='/#performance'>Clear dates</a>" if since or until else ""
        dates = (
            "<form class='worker-filters' method='get' action='/#performance'>"
            f"<label>From (UTC) <input type='date' name='since' value='{since or ''}'></label>"
            f"<label>Through (UTC) <input type='date' name='until' value='{until or ''}'></label>"
            f"<button type='submit'>Apply dates</button>{clear_dates}</form>"
        )
    empty = "<p class='empty-message'>No monitored attempts in this date range.</p>" if not groups else ""
    cost = f"<p>{text(' · '.join(cost_text))}</p>" if cost_text else ""
    return (
        "<div id='worker-comparison'>"
        "<p class='panel-note'>Monitored attempts only. First-pass rate counts passes without requested changes, "
        "out of all judged first attempts.</p>"
        f"{cost}{dates}{empty}<div class='worker-filters'>{filters}</div>"
        "<div class='worker-table'><table aria-label='Compare worker performance'>"
        "<thead><tr><th>Model / Provider / Effort</th><th>Ticket type / Difficulty</th><th>Sample</th>"
        "<th>Outcomes</th><th>First-pass rate</th><th>Median / p90</th><th>Usage and cost</th><th>Evidence</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        "<p id='no-performance-matches' class='empty-message' hidden>No configurations match these filters.</p></div>"
    )


def render_timeline(root, run_id, page):
    if not database_path(root).exists():
        return None
    with read_connection(root) as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute("SELECT ticket_id, attempt FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not run:
            return None
        page_size = 100
        events = conn.execute(
            """SELECT at, kind, detail FROM events WHERE run_id = ? ORDER BY sequence
               LIMIT ? OFFSET ?""", (run_id, page_size + 1, page_size * (page - 1)),
        ).fetchall()
    handoff = f"{text(run['ticket_id'])} H-{run['attempt']}"
    pages = []
    if page > 1:
        pages.append(f"<a href='?run={run_id}&amp;page={page - 1}'>Previous</a>")
    if len(events) > page_size:
        pages.append(f"<a href='?run={run_id}&amp;page={page + 1}'>Next</a>")
    body = event_list(events[:page_size]) if events else "<p>No events on this page.</p>"
    trace = read_trace(root, run["ticket_id"], run["attempt"])
    detailed = trace_evidence(trace) if trace else "<p>Detailed trace unavailable for this attempt.</p>"
    return (
        "<!doctype html><html lang='en'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{handoff} · Worker timeline</title>"
        "<style>:root{color-scheme:dark}body{background:#101315;color:#edf1ec;font:15px/1.55 system-ui;margin:0}"
        "header{background:#171c1e;border-bottom:1px solid #323b3d;padding:26px 16px}"
        "header div,main{max-width:64rem;margin:auto}"
        "h1{margin:8px 0 0;font-size:clamp(25px,5vw,40px);letter-spacing:-.045em}main{padding:20px 16px}"
        "a{color:#d4f36b;text-underline-offset:.2em}"
        "ol{padding:10px 16px 10px 40px;margin:0 0 16px;background:#171c1e;border:1px solid #323b3d;border-radius:7px}"
        "li{padding:7px 0;border-bottom:1px solid #323b3d;overflow-wrap:anywhere}li:last-child{border:0}"
        "pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:30rem;overflow:auto}summary{cursor:pointer}"
        "time{color:#a1acad;font:500 12px ui-monospace,monospace}"
        "a:focus-visible{outline:2px solid #d4f36b;outline-offset:3px}</style>"
        f"<header><div><a href='/#attempt-{text(run['ticket_id'])}-{run['attempt']}'>← Back to {handoff}</a>"
        f"<h1>Worker timeline</h1></div></header><main><h2>Detailed trace</h2>{detailed}<h2>Summary events</h2>{body}"
        f"<nav aria-label='Timeline pages'>{' · '.join(pages)}</nav></main></html>"
    )
