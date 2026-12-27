"""Read worker telemetry and summarize monitored handoffs for the Board."""

from collections import defaultdict
from datetime import datetime, timezone
from html import escape
import json
from math import ceil
import sqlite3
from statistics import median
from urllib.parse import urlencode

from worker_telemetry import TOKEN_KEYS, database_path, read_connection

EVENT_LIMIT = 40
MEASURES = dict(zip(
    (*TOKEN_KEYS, "reported_cost_usd", "estimated_cost_usd"),
    ("Input", "Cache read", "Cache write", "Output", "CLI cost", "Estimated cost"),
))


def text(value):
    return escape(str(value))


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


def render_run(run, handoff, *, live, incomplete=False):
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
    return (
        f"<p>{text(configuration)}</p>"
        f"<p>Process {text(run['phase'])}{elapsed}{exit_code}</p>"
        f"<p>{text(metrics)}</p>{estimate}{capture}{timeline}"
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
        "time{color:#a1acad;font:500 12px ui-monospace,monospace}"
        "a:focus-visible{outline:2px solid #d4f36b;outline-offset:3px}</style>"
        f"<header><div><a href='/#attempt-{text(run['ticket_id'])}-{run['attempt']}'>← Back to {handoff}</a>"
        f"<h1>Worker timeline</h1></div></header><main>{body}"
        f"<nav aria-label='Timeline pages'>{' · '.join(pages)}</nav></main></html>"
    )
