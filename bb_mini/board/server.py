"""Render ticket records and serve the local HTML board."""

from contextlib import suppress
from datetime import datetime, timedelta, timezone
import errno
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
import json
import os
from pathlib import Path
import re
import signal
from secrets import compare_digest, token_urlsafe
from statistics import median
import sqlite3
import stat
import subprocess
import sys
from time import monotonic, sleep, time
from threading import Event, Thread
from urllib.parse import parse_qs, urlencode, urlsplit

from bb_mini.workers.monitor import (
    TERMINAL_HEALTH, health_notices, monitor_active, process_start_marker, read_runtime, request_monitor_stop, stop_requested,
)
from bb_mini.workers.launch import change_ticket, launch_worker, sync_models, worker_choices
from bb_mini.workers.questions import answer_worker, question_alive, read_questions
from bb_mini.workers.trace import recover_trace, redact, trace_dir
from bb_mini.cleanup import clean_up, cleanup_options, kept_worktrees, remembered_branches
from bb_mini.github import CHECKS_FAILED, FAILED, METHODS, PR, merge_options
from bb_mini.evidence import PREFIX, local_evidence, open_evidence
from bb_mini.store import (
    RESULT_STATES, ROOT, STATES, TICKET_ID, WorkflowError, atomic_write, attempt_path, load_attempts, load_project_records, monitor_lock,
    pending_dependencies, pending_start, ticket_id, ticket_label, ticket_paths, ticket_state, timestamp,
)
from bb_mini import __version__
from bb_mini.board import ASSETS
from bb_mini.blockers import merge_refusals, record_merges, unrecorded_merges, waiting_tickets
from bb_mini.start import made_no_commits, outdated_start, start_options, undeclared_tickets
from bb_mini.checks import check_line, check_logs, check_passed, read_checks
from bb_mini.board.registry import board_id, other_boards, register, unregister
from bb_mini.performance import load_policy
from bb_mini.workers.telemetry import database_path, load_telemetry, read_connection
from bb_mini.board.views import (
    activity_placeholder, evidence_link, markdown_html, render_activity, render_comparison, render_run, render_ticket_totals,
    render_timeline, short_cost, short_count, short_time, syntax_text, highlight_script, design_css, theme_script, HIGHLIGHT_CSS, SYNTAX_CSS, THEME_CONTROL, usage_totals,
)

BOARD_REFRESH_SECONDS = 60
# The Board is one self-contained page, so its scripts and styles are inline.
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; "
                                "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
MERGE_CHECK_SECONDS = 300
# The changes that an open ticket offers, with the longest text that the user can give; 0 means no text.
TICKET_ACTIONS = {"cancel": 500, "reopen": 0, "release": 0, "close": 0, "clean": 0, "check": 0, "accept": 0, "merge": 0, "request-changes": 4000, "result": 4000}
STATE_STYLES = {state: state.lower().replace(" ", "-") for state in STATES}


def ticket_times(ticket, attempts):
    def valid(value):
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else None
        except ValueError:
            return None

    merge = ticket.get("merge") or ticket.get("cancelled") or {}
    completed = valid(merge.get("recorded_at"))
    candidates = [valid(ticket.get("updated_at")), completed]
    for attempt, _ in attempts:
        candidates.extend((valid(attempt.get("started_at")), valid(attempt.get("finished_at"))))
        review = attempt.get("review")
        if isinstance(review, dict):
            candidates.append(valid(review.get("recorded_at")))
    updated = max((item for item in candidates if item is not None), default=None)
    return valid(ticket.get("created_at")), updated, completed


def time_html(value, *, relative=False):
    if value is None:
        return "Not recorded"
    stamp = value.astimezone(timezone.utc).isoformat(timespec="seconds")
    return f"<time class='ticket-time'{' data-relative' if relative else ''} datetime='{html_text(stamp)}'>{html_text(stamp)}</time>"


def epoch_html(value, attribute):
    """A Unix time the page turns into an age or a running duration."""
    return time_html(datetime.fromtimestamp(value, timezone.utc)).replace("class='ticket-time'", f"class='ticket-time' {attribute}")


def html_text(value):
    return escape(str(value))


def render_checks(root, identifier, attempt, checks, *, live=False):
    """What bb_mini saw when it ran the worker's checks, then the worker's own notes."""
    evidence = attempt.get("evidence") or []
    rows = []

    def output(run):
        entry = PREFIX + str(run.get("log"))
        if not live or entry not in evidence or attempt.get("evidence_cleaned_at"):
            return ""
        url = "/worker-evidence?" + urlencode({"ticket": identifier, "attempt": attempt["attempt"], "index": evidence.index(entry)})
        return f"<a href='{html_text(url)}' target='_blank' rel='noreferrer'>Output</a>"

    def earlier_runs(check):
        """Each run of a check that ran more than once, and if the code was different."""
        history = check.get("history") or []
        if not history:
            return ""
        items, runs = [], [*history, check]
        for index, run in enumerate(runs):
            code = run.get("exit_code")
            facts = ["Did not finish" if code is None else "Passed" if code == 0 else f"Failed · exit {code}",
                     f"{run['seconds']:g} s" if isinstance(run.get("seconds"), (int, float)) else "",
                     ("same code" if run.get("tree") == runs[index - 1].get("tree") else "code changed") if index and run.get("tree") else "",
                     f"without a separate check: {html_text(run['anyway'])}" if run.get("anyway") else "", output(run) if run is not check else ""]
            items.append(f"<li>{' · '.join(filter(None, facts))}</li>")
        key = f"{identifier}-{attempt['attempt']}-runs-{check.get('log')}"
        return (f"<details data-detail='{html_text(key)}'><summary>All runs</summary>"
                f"<ol start='{max(1, (check.get('runs') or 0) - len(history))}'>{''.join(items)}</ol></details>")

    for check in checks:
        code, passed = check.get("exit_code"), check_passed(check)
        if code is None:
            tone, label = ("in-progress", "Running") if attempt.get("result") is None else ("needs-work", "Did not finish")
        elif check.get("before_fix"):
            tone, label = ("done", "Failed first, as expected") if passed else ("needs-work", "Passed before the fix" if code == 0 else "Did not run")
        else:
            tone, label = ("done", "Passed") if passed else ("needs-work", f"Failed · exit {code}")
        facts = [f"part of {html_text(check['for'])}" if check.get("for") else "",
                 f"{check['seconds']:g} s" if isinstance(check.get("seconds"), (int, float)) else "",
                 f"run {check['runs']} times" if type(check.get("runs")) is int and check["runs"] > 1 else "", output(check)]
        rows.append(f"<li><span class='badge {tone}'>{html_text(label)}</span><div><strong>{html_text(check['name'])}</strong>"
                    f"<code>{html_text(check.get('command') or '')}</code>{earlier_runs(check)}</div><span class='panel-note'>{' · '.join(filter(None, facts))}</span></li>")
    recorded = {check_line(check) for check in checks}
    notes = [note for note in attempt.get("checks") or [] if note not in recorded]
    if not rows and not notes:
        return ""
    return ("<h4>Checks</h4>" + (f"<ul class='check-runs'>{''.join(rows)}</ul>" if rows else "")
            + (f"<ul class='checks'>{''.join(f'<li>{html_text(note)}</li>' for note in notes)}</ul>" if notes else ""))


def render_criteria(attempt):
    items = attempt.get("criteria") or []
    if not any(item.get("proof") for item in items):
        return ""
    return "<h4>Acceptance criteria</h4><dl class='exchange'>" + "".join(
        f"<dt>{html_text(item['criterion'])}</dt><dd>{html_text(item.get('proof') or 'No proof given.')}</dd>" for item in items) + "</dl>"


def render_evidence(root, identifier, attempt, *, live=False):
    entries = attempt.get("evidence") or []
    logs = {PREFIX + log for check in attempt.get("verified_checks") or [] for log in check_logs(check)}  # Linked from the checks.
    if not set(map(str, entries)) - logs:
        return ""
    items = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, str) or entry in logs:
            continue
        if not entry.startswith(PREFIX):
            items.append(f"<li>{evidence_link(entry)}</li>")
            continue
        name = entry[len(PREFIX):]
        if attempt.get("evidence_cleaned_at"):
            items.append(f"<li>{html_text(name)} · removed after verified merge and cleanup</li>")
            continue
        try:
            path = local_evidence(root, identifier, attempt["attempt"], name)
        except (OSError, WorkflowError):
            items.append(f"<li>{html_text(name)} · unavailable</li>")
            continue
        if not live:
            items.append(f"<li>{html_text(name)} · open it on the live Board; files are not embedded in this snapshot</li>")
            continue
        url = "/worker-evidence?" + urlencode({"ticket": identifier, "attempt": attempt["attempt"], "index": index})
        link = f"<a href='{html_text(url)}' target='_blank' rel='noreferrer'>{html_text(name)}</a>"
        suffix = path.suffix.casefold()
        if suffix in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
            preview = f"<a href='{html_text(url)}' target='_blank' rel='noreferrer'><img loading='lazy' src='{html_text(url)}' alt='Evidence: {html_text(name)}'></a>"
        elif suffix in (".mp4", ".webm"):
            preview = f"<video controls preload='metadata' src='{html_text(url)}' aria-label='Evidence: {html_text(name)}'></video>"
        else:
            preview = ""
        items.append(f"<li>{link}{preview}</li>")
    return "<h4>Evidence</h4><ul class='attempt-evidence'>" + "".join(items) + "</ul>"


def control_form(action, token, button, hidden, *, content=""):
    fields = "".join(f"<input type='hidden' name='{name}' value='{html_text(value)}'>" for name, value in {"token": token, **hidden}.items())
    return f"<form action='/worker-monitors/{action}' method='post'>{fields}{content}<button type='submit'>{button}</button></form>"


def answer_fields(options):
    """One button per option, then a free answer. The button sends its index, so the worker gets its own text back."""
    buttons = []
    for index, option in enumerate(options):
        label, _, meaning = option.partition(": ")
        buttons.append(f"<button type='submit' name='option' value='{index}' formnovalidate><strong>{html_text(label)}</strong>"
                       + (f"<span>{html_text(meaning)}</span>" if meaning else "") + "</button>")
    hint = "Or type another answer" if buttons else "Type your answer"
    return ((f"<div class='answer-options' role='group' aria-label='Options'>{''.join(buttons)}</div>" if buttons else "")
            + f"<textarea name='answer' maxlength='4000' rows='2' aria-label='Answer' placeholder='{hint}' required></textarea>")


def pending_question(handoff, runtime):
    """The question this monitor's worker is blocked on, if its process still waits for it."""
    question = next((item for item in reversed(read_questions(handoff))
                     if item.get("status") in ("waiting", "answered") and item.get("monitor") == runtime.get("monitor_id")), None)
    return question, bool(question and question_alive(question))


def latest_steps(root, active):
    """The last recorded step and model of each running attempt."""
    if not active or not database_path(root).exists():
        return {}
    with read_connection(root) as connection:
        return {key: connection.execute(
            """SELECT r.model, e.at, e.kind, e.detail FROM runs r LEFT JOIN events e ON e.run_id = r.id
               WHERE r.ticket_id = ? AND r.attempt = ? ORDER BY e.sequence DESC LIMIT 1""", key).fetchone() for key in active}


def live_worker(identifier, sequence, handoff, runtime, control_token):
    """The question of an active worker, its form, and the button that stops the worker."""
    monitor_id = runtime.get("monitor_id")
    hidden = {"ticket": identifier, "attempt": sequence, "monitor": monitor_id}
    stopping = bool(runtime.get("interrupt_requested") or stop_requested(handoff, monitor_id))
    question, alive = pending_question(handoff, runtime)
    question_html = ""
    if question and alive and not stopping:
        question_html = f"<p class='worker-question'>{html_text(question['question'])}</p>"
        if question["status"] == "waiting" and control_token:
            question_html += control_form("answer", control_token, "Send answer", {**hidden, "question": question["id"]},
                                          content=answer_fields(question.get("options") or []))
    stop = control_form("stop", control_token, "Stop worker", hidden) if control_token and monitor_id and not stopping else ""
    return stopping, question, alive, question_html, stop


def worker_times(root, attempts):
    """When each monitored attempt started, how long it ran, and if it still runs: {(ticket, attempt): (started, seconds, active)}."""
    times = {}
    for identifier, handoffs in attempts.items():
        for attempt, _ in handoffs:
            with suppress(OSError, ValueError, KeyError, TypeError, WorkflowError):
                runtime = read_runtime(attempt_path(root, identifier, attempt["attempt"])) or {}
                started, finished = runtime.get("started_at"), runtime.get("finished_at")
                active = finished is None and attempt["result"] is None and runtime["phase"] not in TERMINAL_HEALTH and monitor_active(runtime)
                # A monitor that stopped without a record was last seen at its heartbeat.
                ended = time() if active else finished if finished is not None else runtime.get("last_heartbeat_at")
                if type(started) in (int, float) and type(ended) in (int, float) and ended >= started:
                    times[identifier, attempt["attempt"]] = started, ended - started, active
    return times


def worked(seconds):
    """A duration in whole minutes, so that the text of a running worker does not change at each update."""
    return "< 1 min" if seconds < 60 else f"{int(seconds // 60)} min" if seconds < 5400 else short_time(seconds)


def usage_text(runs, count):
    """The tokens and the cost of a number of runs. A cost that leaves out runs says so."""
    tokens, cost, known = usage_totals(runs)
    return " · ".join(filter(None, (f"{short_count(tokens)} tokens" if tokens is not None else "",
                                    short_cost(cost) + (f" for {known} of {count} runs" if known < count else "") if cost is not None else "")))


def times_overview(times, runs):
    """How long the workers worked today and this week, by the clock of this computer, and what they used."""
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    ended = [seconds for _, seconds, active in times.values() if not active]
    tiles = [("Running now", str(sum(active for *_, active in times.values())), "", "")]
    for label, days in (("Today", 0), ("Last 7 days", 6)):
        since = (midnight - timedelta(days=days)).timestamp()
        recent = {key: seconds for key, (started, seconds, _) in times.items() if started >= since}
        tiles.append((label, worked(sum(recent.values())) if recent else "—", f"{len(recent)} run{'' if len(recent) == 1 else 's'}",
                      usage_text([runs[key] for key in recent if key in runs], len(recent))))
    tiles.append(("Usual run", worked(median(ended)) if ended else "—", "median", ""))
    return "<dl class='perf-totals worker-totals'>" + "".join(
        f"<div><dt>{label}</dt><dd>{html_text(value)}{f' <small>{note}</small>' if note else ''}</dd>{f"<dd class='worker-usage'>{html_text(used)}</dd>" if used else ''}</div>"
        for label, value, note, used in tiles) + "</dl>"


def render_monitors(root, attempts, control_token=None, tickets=None, runs=None):
    """Workers that need the user, workers that are running, then finished ones."""
    if runs is None:
        try:
            runs = load_telemetry(root, attempts)
        except (OSError, sqlite3.Error, ValueError):
            runs = {}
    waiting, running, finished = [], [], []
    times = worker_times(root, attempts)
    for identifier, handoffs in attempts.items():
        if not handoffs:
            continue
        attempt, _ = handoffs[-1]
        sequence = attempt["attempt"]
        handoff = attempt_path(root, identifier, sequence)
        ticket = (tickets or {}).get(identifier) or {}
        hidden = {"ticket": identifier, "attempt": sequence}
        detail = question_html = controls = ""
        runtime, active, attention, asked = None, False, False, None
        try:
            runtime = read_runtime(handoff)
            active = runtime is not None and runtime["phase"] not in TERMINAL_HEALTH and monitor_active(runtime)
            if active:
                stopping, question, alive, question_html, stop = live_worker(identifier, sequence, handoff, runtime, control_token)
                label = "Stopping" if stopping else "Starting" if runtime["phase"] == "starting" else "Running"
                if question and not alive:
                    label, detail, attention = "Question interrupted", "The worker does not wait for an answer now. Make sure that it continues to work.", True
                elif question and not stopping:
                    attention = question["status"] == "waiting"
                    asked = question.get("asked_at") if attention else None
                    label = "Waiting for your answer" if attention else "Answer sent"
                elif not stopping:
                    notices = [item for item in health_notices(attempt, runtime) if item[0] != "Long-running session"]
                    if notices:
                        (label, detail), attention = notices[0], True
                if attempt["result"] is None:
                    controls = stop
            elif attempt["result"] is not None:
                label = ("Closed" if ticket["merge"].get("no_changes") else "Merged") if ticket.get("merge") else "Changes requested" if attempt.get("review") else attempt["result"]
            elif runtime is None:
                label, detail, attention = "Not monitored", "This assignment has no worker monitor.", True
            elif runtime["phase"] in TERMINAL_HEALTH:
                (label, detail), attention = health_notices(attempt, runtime)[0], True
            else:
                label, detail, attention = "Monitor offline", "The worker can continue to run. Its status is unknown.", True
                follow = {}
                try:
                    follow = json.loads((trace_dir(root, identifier, sequence) / "follow.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
                following = (isinstance(follow, dict) and follow.get("phase") == "following"
                             and type(follow.get("heartbeat_at")) in (int, float)
                             and 0 <= time() - follow["heartbeat_at"] < 10)
                if following:
                    detail = "A recovery monitor follows its output. The status of the worker is unknown."
                elif isinstance(follow, dict) and follow.get("phase") == "failed":
                    detail = "bb_mini could not recover its output. The status of the worker is unknown."
                if control_token and not following and runtime.get("phase") in ("starting", "running"):
                    controls = control_form("recover", control_token, "Recover output", hidden)
        except (OSError, ValueError, KeyError, TypeError, WorkflowError):
            label, detail, attention = "Monitoring data unavailable", "The Board could not read this attempt's monitoring data.", True
        row = {"id": identifier, "attempt": attempt, "title": ticket.get("title", ""), "label": label, "detail": detail, "controls": controls,
               "question": question_html, "runtime": runtime or {}, "active": active, "asked": asked,
               "runs": [times[key] for item, _ in handoffs if (key := (identifier, item["attempt"])) in times]}
        (waiting if attention else running if active else finished).append(row)

    try:
        steps = latest_steps(root, [(row["id"], row["attempt"]["attempt"]) for row in (*waiting, *running) if row["active"]])
    except (OSError, sqlite3.Error):
        steps = {}

    def link(row):
        return (f"<a href='#attempt-{html_text(row['id'])}-{row['attempt']['attempt']}'>"
                f"<span class='ticket-id'>{html_text(row['id'])}</span> {html_text(row['title'] or 'Open ticket')}</a>")

    def telemetry(row):
        return runs.get((row["id"], row["attempt"]["attempt"]))

    def all_runs(row):
        """The time of all attempts together, if there is more than one."""
        return f"{len(row['runs'])} runs: {worked(sum(seconds for _, seconds, _ in row['runs']))}" if len(row["runs"]) > 1 else ""

    def used(row):
        """What the last attempt used, and what all attempts used if there is more than one."""
        own = telemetry(row)
        tokens, cost, _ = usage_totals([own] if own else [])
        every = [runs[key] for item, _ in attempts[row["id"]] if (key := (row["id"], item["attempt"])) in runs]
        all_tokens, all_cost, known = usage_totals(every)
        many = len(every) > 1
        estimate = "estimate" if cost is not None and "reported_cost_usd" not in own["usage"] else ""
        costs = [estimate, f"{known} runs: {short_cost(all_cost)}" if many and known > 1 else ""]
        own_tokens = f"{short_count(tokens)}<span class='unit'> tokens</span>" if tokens is not None else "—"
        return (f"<span class='worker-time'>{own_tokens}"
                f"{f'<small>{len(every)} runs: {short_count(all_tokens)}</small>' if many and all_tokens is not None else ''}</span>"
                f"<span class='worker-time'>{short_cost(cost) if cost is not None else '—'}{''.join(f'<small>{note}</small>' for note in costs if note)}</span>")

    def card(row, group):
        model, at, kind, step = steps.get((row["id"], row["attempt"]["attempt"])) or (None,) * 4
        who = [html_text(row["attempt"]["worker"]), html_text(model) if model else "", f"H-{row['attempt']['attempt']}"]
        started = row["runtime"].get("started_at")
        if type(started) in (int, float):
            who.append(f"started {epoch_html(started, 'data-short')}")
        own = times.get((row["id"], row["attempt"]["attempt"]))
        if row["active"] and type(started) in (int, float):
            who.append(f"running for {epoch_html(started, 'data-elapsed')}")
        elif own:
            who.append(f"ran for {html_text(worked(own[1]))}")
        who += [usage_text(filter(None, [telemetry(row)]), 1), all_runs(row)]
        if type(row["asked"]) in (int, float):
            who.append(f"<strong>waiting for you for {epoch_html(row['asked'], 'data-elapsed')}</strong>")
        latest = (f"<p class='worker-now'>{html_text(kind)}{f' <code>{html_text(step)}</code>' if step else ''} · {epoch_html(at, 'data-relative')}</p>"
                  if kind and row["active"] and not row["question"] else "")
        detail = f"<p>{html_text(row['detail'])}</p>" if row["detail"] else ""
        return (f"<article class='worker-card surface'{' data-attention' if group == 'attention' else ''}><div class='worker-head'><h3>{link(row)}</h3>"
                f"<span class='badge monitor-{group}'>{html_text(row['label'])}</span></div>"
                f"<p class='panel-note'>{' · '.join(filter(None, who))}</p>"
                f"{detail}{latest}{row['question']}{row['controls']}</article>")

    def ended(row):
        finished_at = row["runtime"].get("finished_at")
        if type(finished_at) in (int, float):
            return finished_at
        _, updated, _ = ticket_times({}, [(row["attempt"], "")])
        return updated.timestamp() if updated else 0

    def line(row):
        tone = "done" if row["label"] == "Merged" else "needs-work" if row["label"] == "Changes requested" else STATE_STYLES[RESULT_STATES[row["attempt"]["result"]]]
        started, seconds, _ = times.get((row["id"], row["attempt"]["attempt"])) or (None,) * 3
        together = all_runs(row)
        return (f"<li>{link(row)}<span class='panel-note'>{html_text(row['attempt']['worker'])} · H-{row['attempt']['attempt']}</span>"
                f"<span class='badge {tone}'>{html_text(row['label'])}</span>"
                f"<span class='panel-note'>{epoch_html(started, 'data-short') if started else '—'}</span>"
                f"<span class='worker-time'>{html_text(worked(seconds)) if started else '—'}{f'<small>{html_text(together)}</small>' if together else ''}</span>{used(row)}"
                f"<span class='panel-note'>{epoch_html(ended(row), 'data-relative') if ended(row) else ''}</span></li>")

    if not (waiting or running or finished):
        return "<p class='empty-message'>There are no workers. Open a ticket and select Run, or use <code>bb run</code>.</p>"
    finished.sort(key=ended, reverse=True)
    heads = "<li class='worker-list-head' aria-hidden='true'>" + "".join(
        f"<span>{name}</span>" for name in ("Ticket", "Worker", "Result", "Started", "Time", "Tokens", "Cost", "Finished")) + "</li>"
    output = times_overview(times, runs) + "".join(f"<h2>{title}</h2><div class='worker-cards'>{''.join(card(row, group) for row in rows)}</div>"
                     for title, group, rows in (("Needs attention", "attention", waiting), ("Running", "live", running)) if rows)
    if not (waiting or running):
        output += "<p class='empty-message'>No worker is running.</p>"
    if finished:
        output += f"<h2>Finished</h2><ul class='worker-list surface'>{heads}{''.join(map(line, finished[:8]))}</ul>"
        if len(finished) > 8:
            output += (f"<details data-detail='finished'><summary>Show {len(finished) - 8} more</summary>"
                       f"<ul class='worker-list surface'>{''.join(map(line, finished[8:]))}</ul></details>")
    return output


def command_html(command):
    return (f"<div class='command'><code>{html_text(command)}</code>"
            f"<button type='button' data-copy='{html_text(command)}'>Copy</button></div>")


def run_button(identifier):
    return f"<button type='button' class='run-button' data-run='{html_text(identifier)}' aria-label='Run {html_text(identifier)}'>Run</button>"


def ticket_button(action, identifier, label, needed="", *, primary=False):
    return (f"<button type='button' class='ticket-action{' primary' if primary else ''}' data-ticket-action='{action}' data-ticket-id='{html_text(identifier)}'"
            f" data-needed='{html_text(needed)}'>{label}</button>")


def waiting_step(cli, identifier, needed, option, tickets, merged, goal, *, live=False):
    """What holds a ticket back, and the way out when waiting alone will not help."""
    link = f"<a href='#ticket-{html_text(needed)}'>{html_text(needed)}</a>"
    if needed in merged:
        return (f"<p>{link} is already in the target branch, but its merge was not recorded.</p>"
                + step_actions(ticket_button("check", needed, f"Record the merge of {html_text(needed)}", primary=True)) if live else
                f"<p>{link} is already in the target branch, but its merge was not recorded. Record it:</p>"
                + command_html(f"{cli} done {needed} --merge-ref {merged[needed][:12]}"))
    if needed in tickets and not tickets[needed].get("cancelled"):
        return f"<p>Waiting for {link} to {goal}.</p>"
    gone = f"{link} was cancelled." if needed in tickets else f"{html_text(needed)} no longer exists."
    return f"<p>{gone} If this ticket does not need that work, remove the dependency:</p>" + (
        ticket_button("release", identifier, f"Stop waiting for {html_text(needed)}", needed) if live else command_html(f"{cli} touch {identifier} {option}"))


def waiting_note(needed, tickets, merged, text):
    if needed in merged:
        return f"{needed} is merged but not recorded"
    if needed not in tickets:
        return f"{needed} no longer exists"
    return f"{needed} was cancelled" if tickets[needed].get("cancelled") else text


def step_actions(*buttons):
    return f"<div class='step-actions'>{''.join(filter(None, buttons))}</div>"


def next_step(root, identifier, state, latest, waiting, notices, tickets, merged, *, live=False, waiting_start=None, worker=None):
    """What the user can do now. The live Board has buttons for it, and a snapshot has the commands."""
    cli = "./.bb/bb" if root.name == ".bb" else "./bb"
    start = command_html(f"{cli} run {identifier} MODEL-EFFORT -- COMMAND")
    sequence = str(latest.get("attempt", ""))
    if state == "Done":
        return ""
    tree = root / latest["worktree"] if live and latest.get("worktree") and not latest.get("worktree_removed") else None
    copy = f"<button type='button' data-copy='{html_text(tree)}'>Copy worktree path</button>" if tree and tree.is_dir() else ""
    if state == "In Progress":
        question, stop = worker or ("", "")
        shown = notices[1:] if question else notices
        content = "".join(f"<p><strong>{html_text(title)}.</strong> {html_text(detail)}</p>" for title, detail in shown)
        if not notices:
            content = "<p>The worker is running. No action is necessary.</p>"
        elif not live and notices[0][0] in {title for title, _ in TERMINAL_HEALTH.values()} | {"Worker worktree issue"}:
            content += command_html(f"{cli} result {identifier} {sequence} PASS|FAIL|BLOCKED --summary \"SUMMARY\"")
        if live and worker is None:
            content += ("<p>Make sure that the worker does not run. Then record the result, and you can run the ticket again.</p>"
                        + step_actions(ticket_button("result", identifier, "Record result", sequence, primary=True)))
        more = f"<div class='more-actions'>{stop}{copy}</div>" if stop or copy else ""
        return content + question + "<p class='panel-note' role='status' data-worker-status></p>" + more
    if live:
        more = f"{ticket_button('cancel', identifier, 'Cancel ticket')}{copy}"
        if state == "In Review" and not made_no_commits(latest) and identifier not in merged:
            more = ticket_button("check", identifier, "Check for a merge now") + more
        drop = f"<div class='more-actions'>{more}</div>"
    else:
        drop = "<p>If this ticket is no longer necessary, cancel it:</p>" + command_html(f"{cli} cancel {identifier} --reason \"REASON\"")
    if waiting:
        return "".join(waiting_step(cli, identifier, item, f"--drop-dependency {item}", tickets, merged, "be merged", live=live) for item in waiting) + drop
    if waiting_start and state == "Blocked":
        return waiting_step(cli, identifier, waiting_start, "--starts-from none", tickets, merged, "pass. This ticket uses its work", live=live) + drop
    if state == "In Review" and identifier in merged:
        refusal = merge_refusals(root).get(identifier) if live else None
        record = command_html(f"{cli} done {identifier} --merge-ref {merged[identifier][:12]}")
        if not live:
            return "<p>This work is already in the target branch. Record the merge to complete the ticket:</p>" + record
        now = step_actions(ticket_button("check", identifier, "Record the merge now", primary=True))
        if refusal and refusal.startswith(CHECKS_FAILED):
            names = refusal.removeprefix(CHECKS_FAILED).partition(". The user must")[0]
            return (f"<p>This work is already in the target branch, but these GitHub checks failed:</p><p class='callout needs-work'>{html_text(names)}</p>"
                    f"<p>To complete the ticket, accept the failures.</p>{step_actions(ticket_button('accept', identifier, 'Record with failed checks', primary=True))}{drop}")
        if refusal:
            return (f"<p>This work is already in the target branch, but bb_mini could not record the merge:</p>"
                    f"<p class='callout needs-work'>{html_text(refusal)}</p><p>Correct the problem. Then record the merge.</p>{now}{drop}")
        return f"<p>This work is already in the target branch. The Board records the merge in a few minutes.</p>{now}{drop}"
    if state == "In Review":
        empty = made_no_commits(latest)
        if not live:
            accept = ("<p>Examine the checks and the evidence. The worker made no commits, so there is nothing to merge. Close the ticket:</p>"
                      if empty else "<p>Examine the checks and the evidence. Merge the change. Then record the merge:</p>")
            return (accept + command_html(f"{cli} done {identifier} {'--no-merge' if empty else '--merge-ref COMMIT'}")
                    + "<p>Or send your feedback to the next worker:</p>"
                    + command_html(f"{cli} request-changes {identifier} --attempt {sequence} --notes \"FEEDBACK\""))
        changes = ticket_button("request-changes", identifier, "Request changes", sequence)
        if empty:
            return ("<p>Examine the checks and the evidence. The worker made no commits, so there is nothing to merge.</p>"
                    + step_actions(ticket_button("close", identifier, "Close ticket", sequence, primary=True), changes) + drop)
        pull = latest.get("reference") if PR.fullmatch(latest.get("reference") or "") else None
        if pull:
            return ("<p>Examine the checks and the evidence. Then make your decision.</p>" + step_actions(
                ticket_button("merge", identifier, "Merge pull request", sequence, primary=True), changes,
                f"<a class='button' href='{html_text(pull)}' target='_blank' rel='noopener noreferrer'>Open pull request</a>") + drop)
        branch = (latest.get("base_ref") or "").removeprefix("refs/heads/")
        target = f" into <code>{html_text(branch)}</code>" if branch else ""
        return (f"<p>Examine the checks and the evidence. To accept the work, merge <code>{html_text(latest.get('branch') or 'its branch')}</code>{target} "
                f"with Git. Then the Board records the merge.</p>{step_actions(changes)}{drop}")
    if state == "Ready":
        if live:
            return f"<p>Ready to start. Select a model and run a worker:</p>{step_actions(run_button(identifier))}<p>Or use the command:</p>{start}{drop}"
        return "<p>Ready to start. Tell your AI agent to do the work, or run a worker:</p>" + start
    again = "<p>Remove the blocker. Then run the ticket again:</p>" if state == "Blocked" else "<p>Run the ticket again:</p>"
    return again + (f"{step_actions(run_button(identifier))}<p>Or use the command:</p>" if live else "") + start + drop


def render_attempt(root, ticket, attempt, handoff_body, run, *, live, activity, newest, outdated=None):
    """One attempt, from its outcome down to its raw record. Returns the HTML and its open notices."""
    identifier = html_text(ticket["id"])
    handoff = attempt_path(root, ticket["id"], attempt["attempt"])
    key = f"{identifier}-{handoff.stem}"
    questions = []
    try:
        runtime = read_runtime(handoff)
        notices = health_notices(attempt, runtime)
        if monitor_active(runtime):
            question, alive = pending_question(handoff, runtime)
            if alive:
                notices = [item for item in notices if item[0] != "Worker may be stalled"]
                notices.insert(0, ("Waiting for your answer", question["question"]) if question["status"] == "waiting" else
                               ("Answer sent", "The worker has not received it yet."))
    except (OSError, ValueError, KeyError, TypeError, OverflowError, WorkflowError):
        runtime = None
        notices = [("Monitoring data unavailable", "The Board could not read this attempt's monitoring data.")]
    result, tone = (attempt["result"], STATE_STYLES[RESULT_STATES[attempt["result"]]]) if attempt["result"] else ("In progress", "in-progress")
    review = attempt.get("review")
    if review:
        result, tone = "Changes requested", "needs-work"
    parts = [f"<p class='attempt-summary'>{html_text(attempt['summary'])}</p>" if attempt.get("summary") else ""]
    if isinstance(review, dict) and review.get("notes"):
        parts.append(f"<p class='callout needs-work'><strong>Your feedback</strong> {html_text(review['notes'])}</p>")
    if attempt.get("blocker"):
        parts.append(f"<p class='callout blocked'><strong>Blocker</strong> {html_text(attempt['blocker'])}</p>")
    parts += [f"<p class='callout needs-work'><strong>Review warning</strong> {html_text(item)}</p>" for item in [*(attempt.get("warnings") or []), *filter(None, (outdated, attempt.get("cleanup_note")))]]
    if not newest:  # The newest attempt's notices are in the next step.
        parts += [f"<p class='callout needs-work'><strong>{html_text(title)}</strong> {html_text(detail)}</p>" for title, detail in notices]
    if attempt.get("result") is None:
        try:
            staged = json.loads(handoff.with_suffix(".result.runtime.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            staged = None
        if isinstance(staged, dict):
            error = (runtime or {}).get("result_error") or (runtime or {}).get("worktree_error")
            if error:
                guidance = f"{html_text(redact(str(error)))} Review the evidence, resolve the issue, then use <code>bb result</code>."
            elif monitor_active(runtime):
                guidance = "The monitor applies the report after the worker exits."
            elif runtime and runtime.get("phase") in ("starting", "running"):
                guidance = "The monitor is offline. Verify the worker state before recording the result with <code>bb result</code>."
            else:
                guidance = "Review the staged report and the worker output before recording the result with <code>bb result</code>."
            parts.append(f"<details data-detail='{key}-staged'><summary>Worker report staged · not applied</summary>"
                         f"<p><strong>{html_text(staged.get('result', ''))}</strong> {guidance}</p>"
                         f"<pre>{syntax_text(json.dumps(redact(staged), ensure_ascii=False, indent=2), 'json')}</pre></details>")
    parts.append(render_criteria(attempt))
    try:
        checks = attempt.get("verified_checks") or (read_checks(handoff) if attempt.get("result") is None else [])
    except (OSError, WorkflowError):
        checks = []
        parts.append("<p class='panel-note'>Worker checks could not be read.</p>")
    parts.append(render_checks(root, ticket["id"], attempt, checks, live=live))
    if attempt.get("reference"):
        parts.append(f"<h4>Change</h4><p>{evidence_link(attempt['reference'])}</p>")
    parts.append(render_evidence(root, ticket["id"], attempt, live=live))
    incomplete = bool(runtime and (runtime.get("telemetry_error") or runtime.get("telemetry_truncated")))
    model = " · ".join(attempt[name] for name in ("model", "provider", "effort") if attempt.get(name))
    if run is not None:
        parts.append(render_run(run, attempt, incomplete=incomplete))
    elif model:
        parts.append(f"<p class='panel-note'>{html_text(model)}</p>")
    try:
        # The next step already shows a question that still waits for an answer.
        questions = [item for item in read_questions(handoff)
                     if isinstance(item, dict) and not (newest and notices and notices[0] == ("Waiting for your answer", item.get("question")))]
    except (OSError, ValueError, WorkflowError):
        parts.append("<p class='panel-note'>Worker questions could not be read.</p>")
    if questions:
        parts.append("<h4>Questions</h4><dl class='exchange'>" + "".join(
            f"<dt>{html_text(item.get('question', ''))}</dt><dd>{html_text(item['answer']) if item.get('answer') else 'No answer yet.'}"
            + (f"<small>Options: {html_text(' · '.join(option.partition(': ')[0] for option in item['options']))}</small>" if item.get("options") else "")
            + "</dd>"
            for item in questions) + "</dl>")
    if live and (run is not None or trace_dir(root, ticket["id"], attempt["attempt"]).is_dir()):
        parts.append(activity_placeholder(ticket["id"], attempt["attempt"]))
    elif activity and not live:
        content = render_activity(root, ticket["id"], attempt, run, runtime)
        if content:
            parts.append(f"<details class='worker-activity' data-detail='{key}-activity'><summary>Worker activity</summary>{content}</details>")
    checkout = ""
    if attempt.get("worktree"):
        built_on = attempt.get("built_on")
        origin = "the previous attempt" if attempt.get("start_from") == "previous" else f"{built_on['ticket']} H-{built_on['attempt']}" if built_on else ""
        removed = attempt.get("worktree_removed")
        branch = "" if removed and not attempt.get("kept_branch") else f"Branch <code>{html_text(attempt.get('branch'))}</code><br>"
        place = "Worktree removed when a later attempt started" if removed else f"Worktree <code>{html_text(root / attempt['worktree'])}</code>"
        checkout = f"<p>{f'Started from {html_text(origin)}<br>' if origin else ''}{branch}{place}</p>"
    parts.append(f"<details data-detail='{key}-record'><summary>Handoff record</summary>{checkout}{markdown_html(handoff_body)}</details>")
    return (
        f"<details class='handoff' id='attempt-{identifier}-{attempt['attempt']}' data-detail='{key}'{' open' if newest else ''}>"
        f"<summary><span>{handoff.stem} · {html_text(attempt['worker'])}</span><span class='badge {tone}'>{html_text(result)}</span></summary>"
        f"<div class='attempt-body'>{''.join(parts)}</div></details>"
    ), notices


def ticket_worker(root, identifier, latest, control_token):
    """The question form and the stop button of a ticket's worker, or None if no monitor follows it."""
    handoff = attempt_path(root, identifier, latest["attempt"])
    try:
        runtime = read_runtime(handoff)
        return live_worker(identifier, latest["attempt"], handoff, runtime, control_token)[3:] if monitor_active(runtime) else None
    except (OSError, ValueError, KeyError, TypeError, WorkflowError):
        return None


def related_tickets(root, ticket, body, state, tickets, all_attempts, needed_by):
    """The tickets that this one needs, and those that need it, each with a link and its state."""
    def links(identifiers):
        items = []
        for identifier in identifiers:
            other = tickets.get(identifier)
            now = ("Deleted" if not other else "Cancelled" if other.get("cancelled") else
                   ticket_state(other, all_attempts.get(identifier, []), tickets, all_attempts))
            name = f"<a href='#ticket-{html_text(identifier)}'>{html_text(identifier)}</a>" if other else html_text(identifier)
            items.append(f"<li>{name} · {now}</li>")
        return f"<ul>{''.join(items)}</ul>"
    rows = "".join(f"<dt>{label}</dt><dd>{links(identifiers)}</dd>" for label, identifiers in (
        ("Starts from", [ticket["starts_from"]] if ticket.get("starts_from") else []),
        ("Depends on", ticket.get("dependencies", [])), ("Needed by", needed_by)) if identifiers)
    named = []
    if state in ("Ready", "Needs Work", "Blocked"):
        with suppress(OSError, WorkflowError):  # A different ticket that cannot be read must not hide this one.
            named = undeclared_tickets(root, ticket, body)
    hint = (f"<p class='callout needs-work'>The description names {html_text(', '.join(named))}, but the ticket does not declare it. "
            "If this ticket needs that work, select it in Start from when you run this ticket. "
            "To wait until that work passes, tell your AI agent to declare it.</p>" if named else "")
    return (f"<dl class='ticket-links'>{rows}</dl>" if rows else "") + hint


def size_text(value):
    return f"{value / 1e9:.0f} GB" if value >= 1e10 else f"{value / 1e9:.1f} GB" if value >= 1e9 else f"{max(1, round(value / 1e6))} MB"


def cleanup_button(root, tickets, attempts, branches):
    """Opens the list of all that finished tickets left. Without anything to delete, there is no button."""
    trees = [(ticket.get("merge") or ticket.get("cancelled")).get("kept_bytes") for identifier, ticket in tickets.items()
             if (ticket.get("merge") or {}).get("cleanup") != "pending" and kept_worktrees(root, ticket, attempts.get(identifier, ()))]
    if not trees and not branches:
        return ""
    # A size that leaves out a worktree would mislead.
    size = f" · {size_text(sum(trees))}" if trees and all(trees) else ""
    return f"<button type='button' data-ticket-action='clean' data-ticket-id=''>Clean up{size}</button>"


def short_list(identifiers, limit=3):
    more = len(identifiers) - limit
    return ", ".join(identifiers[:limit]) + (f" +{more}" if more > 0 else "")


def render_ticket(root, ticket, body, attempts, tickets, runs, all_attempts, merged, *, needed_by=(), branches=None, live=False, activity=True, control_token=None):
    identifier = html_text(ticket["id"])
    created, updated, completed = ticket_times(ticket, attempts)
    state = ticket_state(ticket, attempts, tickets, all_attempts)
    waiting = pending_dependencies(ticket, tickets)
    waiting_start = pending_start(ticket, tickets, all_attempts)
    rendered = [render_attempt(root, ticket, attempt, handoff_body, runs.get((ticket["id"], attempt["attempt"])),
                               live=live, activity=activity, newest=index == 0,
                               outdated=outdated_start(attempt, tickets, all_attempts) if index == 0 and state != "Done" else None)
                for index, (attempt, handoff_body) in enumerate(reversed(attempts))]
    latest = attempts[-1][0] if attempts else {}
    notices = rendered[0][1] if rendered else []
    review = latest.get("review")
    notes = {
        "In Progress": notices[0][0] if notices else "",
        "Blocked": " · ".join(waiting_note(item, tickets, merged, f"Waiting for {item} to merge") for item in waiting) if waiting else
                   waiting_note(waiting_start, tickets, merged, f"Waiting for {waiting_start} to pass") if waiting_start else latest.get("blocker"),
        "In Review": "Merged, but not recorded." if ticket["id"] in merged else "",
        "Needs Work": review.get("notes") if isinstance(review, dict) else latest.get("summary"),
    }
    note = f"<p class='card-note'>{html_text(notes[state])}</p>" if notes.get(state) else ""
    # Its work goes into the target branch after that of the ticket it starts from. A note already names a ticket that must pass first.
    base = ticket.get("starts_from")
    links = [f"Starts from {base}"] if base and state != "Done" and not waiting_start and not tickets.get(base, {}).get("merge") else []
    if needed_by and state != "Done":
        links.append(f"Needed by {short_list(needed_by)}")
    links_html = f"<p class='card-links'>{html_text(' · '.join(links))}</p>" if links else ""
    cancelled = ticket.get("cancelled")
    if cancelled:
        note = f"<p class='card-note'><span class='badge cancelled'>Cancelled</span> {html_text(cancelled['reason'])}</p>"
    merge = ticket.get("merge")
    merge_html = ("" if not merge else "<p>Closed without a merge · no code changes</p>" if merge.get("no_changes")
                  else f"<p>Merged · {evidence_link(merge['reference'])}</p>")
    if cancelled:
        merge_html = (f"<p><strong>Cancelled.</strong> {html_text(cancelled['reason'])}</p>"
                      + (ticket_button("reopen", ticket["id"], "Reopen ticket") if live else ""))
    if merge and merge.get("github"):
        proof = merge["github"]
        checks = ", ".join(f"{check['name']} ({check['outcome']})" for check in proof["checks"])
        failed = dict.fromkeys(check["name"] for check in proof["checks"] if check["outcome"] in FAILED)
        merge_html += (
            f"<p>Verified GitHub pull request · {evidence_link(proof['pr'])}</p>"
            + (f"<p>CI on <code>{html_text(proof['head'])}</code> · {html_text(checks)}</p>" if checks else
               f"<p>No CI ran on <code>{html_text(proof['head'])}</code>.</p>")
            + (f"<p class='callout needs-work'>Merged with failed checks: {html_text(', '.join(failed))}</p>" if failed else "")
        )
    kept = kept_worktrees(root, ticket, attempts)
    pending = kept and merge and merge["cleanup"] == "pending"
    size = (merge or cancelled or {}).get("kept_bytes")
    left = (["Deleting the worktree…"] if pending else [f"Worktree kept{f' · {size_text(size)}' if size else ''}"] if kept else [])
    branches = branches or {"github": [], "local": {}}
    for names, place in ((branches["github"], "on GitHub"), (branches["local"], "on this computer")):
        if names:
            left.append(f"Branch kept {place}" if len(names) == 1 else f"{len(names)} branches kept {place}")
    if left:
        note += f"<p class='card-note'>{' · '.join(left)}</p>"
    if merge and merge.get("cleanup_error") and not merge.get("only_ignored_files"):
        merge_html += f"<p class='callout needs-work'>{html_text(merge['cleanup_error'])}</p>"
    if ticket.get("cleanup_note"):
        merge_html += f"<p class='callout needs-work'>{html_text(ticket['cleanup_note'])}</p>"
    if left:
        merge_html += ("<p>bb_mini deletes the worktree now. If it is still here after some minutes, clean up again.</p>" if pending else
                       "<p>bb_mini kept the worktree, because it contains files that Git ignores.</p>" if kept and merge and merge.get("only_ignored_files") else
                       "<p>bb_mini kept the worktree.</p>" if kept else "")
        merge_html += "".join(f"<p>On GitHub: <code>{html_text(name)}</code></p>" for name in branches["github"])
        merge_html += "".join(f"<p>On this computer: <code>{html_text(name)}</code>. {html_text(reason)}</p>" for name, reason in branches["local"].items())
        merge_html += ticket_button("clean", ticket["id"], "Clean up") if live else ""
    tags = [ticket_label(ticket, key) if key == "difficulty" else ticket[key] for key in ("type", "domain", "difficulty") if ticket.get(key)]
    tags_html = html_text(" · ".join(tags))
    worker = f"{html_text(latest['worker'])} · H-{latest['attempt']}" if latest else ""
    tone = STATE_STYLES[state]
    title = html_text(ticket["title"])
    dates = "".join(f"<dt>{label}</dt><dd>{time_html(value)}</dd>" for label, value in
                    (("Created", created), ("Updated", updated), ("Cancelled" if cancelled else "Completed", completed)) if value or label not in ("Completed", "Cancelled"))
    step = next_step(root, ticket["id"], state, latest, waiting, notices, tickets, merged, live=live, waiting_start=waiting_start,
                     worker=ticket_worker(root, ticket["id"], latest, control_token) if live and state == "In Progress" else None)
    totals = render_ticket_totals([runs[key] for attempt, _ in attempts if (key := (ticket["id"], attempt["attempt"])) in runs], attempts)
    # The drawer already shows the title, which bb writes as the first heading.
    description = markdown_html(re.sub(r"\A\s*# [^\n]*\n", "", body))
    main = ((f"<section class='next-step'><h3>Next step</h3>{step}</section>" if step else "") + merge_html +
            (f"<h3>Attempts</h3>{totals}" if rendered else "") + "".join(item for item, _ in rendered))
    search = " ".join([ticket["title"], ticket["id"], latest.get("worker", ""), state, *tags])
    return state, updated, (
        f"<article class='ticket-card {tone}' data-ticket='{identifier}' data-state='{tone}' data-search='{html_text(search)}'>"
        f"<div class='card-main'><p class='card-top'><span class='ticket-id'>{identifier}</span>{time_html(updated, relative=True) if updated else ''}</p>"
        f"<h3><a href='#ticket-{identifier}'>{title}</a></h3>{note}{links_html}"
        f"<p class='card-foot'><span>{tags_html}</span><span>{worker}</span></p><span class='badge card-state{' cancelled' if cancelled else ''}' hidden>{'Cancelled' if cancelled else state}</span></div>"
        f"<details class='ticket-record' id='ticket-{identifier}'>"
        f"<summary>Ticket details</summary><div class='ticket-content'><div class='ticket-main'>{main}</div>"
        f"<aside class='ticket-about'><h3>Ticket</h3>{related_tickets(root, ticket, body, state, tickets, all_attempts, needed_by)}{description}<dl class='ticket-dates'>"
        f"{f'<dt>Kind</dt><dd>{tags_html}</dd>' if tags else ''}{dates}</dl></aside></div></details></article>"
    )


def run_form(root, control_token):
    """The fields of the run dialog, or how to get models when there are none to choose."""
    choices = worker_choices(load_catalog(root))
    close = "<button type='button' data-run-cancel>Cancel</button>"
    if not choices or not control_token:
        cli = "./.bb/bb" if root.name == ".bb" else "./bb"
        return ("<p>No models to choose from. Install Codex, Claude Code, or Antigravity. Then sync the models, or use the command:</p>"
                f"{command_html(f'{cli} models')}<p id='run-error' class='notice' role='alert' hidden></p>"
                f"<div class='confirm-actions'>{close}<button type='button' class='primary' data-sync-models>Sync models</button></div>")
    return (f"<form id='run-form' action='/workers/run' method='post' data-choices='{html_text(json.dumps(choices))}'>"
            f"<input type='hidden' name='token' value='{html_text(control_token)}'><input type='hidden' name='ticket'>"
            "<label>CLI <select name='provider' required></select></label><label>Model <select name='model' required></select></label>"
            "<label>Effort <select name='effort' required></select></label>"
            "<p class='panel-note sync-note'>Is a model not in the list? <button type='button' class='quiet' data-sync-models>Sync models</button></p>"
            "<label>Start from <select name='start' required></select></label>"
            "<p id='run-start-note' class='callout needs-work' hidden></p>"
            "<div id='run-cleanup' class='cleanup' hidden><label class='run-check'><input type='checkbox' name='clean' value='1'> <span></span></label>"
            "<p class='panel-note'></p></div>"
            "<label>Note for the worker (optional) <textarea name='note' rows='2' maxlength='4000'></textarea></label>"
            "<p class='panel-note'>The worker gets full permission, which is not limited to this project. It uses your CLI account.</p>"
            "<p id='run-error' class='notice' role='alert' hidden></p>"
            f"<div class='confirm-actions'>{close}<button type='submit' class='primary'>Run worker</button></div></form>")


def ticket_dialog(control_token):
    """Confirms a change to a ticket. The script shows only the fields that the change needs."""
    return ("<dialog id='ticket-dialog' class='confirm-dialog' aria-labelledby='ticket-dialog-title'><h2 id='ticket-dialog-title'></h2>"
            "<p id='ticket-dialog-message'></p><form id='ticket-form' method='post'>"
            f"<input type='hidden' name='token' value='{html_text(control_token or '')}'>"
            "<input type='hidden' name='ticket'><input type='hidden' name='needed'>"
            "<label>Result <select name='result'><option value='BLOCKED'>Blocked: something prevented the work</option>"
            "<option value='FAIL'>Failed: the work is not correct</option></select></label>"
            "<label>Merge method <select name='method'></select></label>"
            "<label><span></span><textarea name='reason' rows='3'></textarea></label>"
            "<p class='callout needs-work' data-warning hidden></p><input type='hidden' name='failed'>"
            "<label class='run-check'><input type='checkbox' name='accept' value='1'> <span></span></label>"
            "<div class='leftovers' hidden></div><p class='notice' role='alert' hidden></p>"
            "<div class='confirm-actions'><button type='button' data-ticket-close>Keep as is</button>"
            "<button type='submit' data-accept></button><button type='submit' name='next' value='run' hidden>Save and run again</button></div></form></dialog>")


def load_catalog(root):
    try:
        catalog = json.loads((root / "provider_models.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return catalog if isinstance(catalog, dict) else {}


def render_attempt_activity(root, identifier, sequence):
    """Render the deferred worker activity of one attempt, or None if the attempt is unknown."""
    handoff = next((attempt for attempt, _ in load_attempts(root, identifier) if attempt["attempt"] == sequence), None)
    if handoff is None:
        return None
    runs = load_telemetry(root, {identifier: [(handoff, "")]}, activity=True)
    try:
        runtime = read_runtime(attempt_path(root, identifier, sequence))
    except (OSError, ValueError):
        runtime = None
    return render_activity(root, identifier, handoff, runs.get((identifier, sequence)), runtime, live=True)


def render_board(root, *, live=False, activity=True, control_token=None):
    records, attempts, skipped = load_project_records(root)
    tickets = {identifier: pair[0] for identifier, pair in records.items()}
    telemetry_unavailable = False
    try:
        runs = load_telemetry(root, attempts, activity=activity and not live)
    except (OSError, sqlite3.Error, ValueError):
        runs = {}
        telemetry_unavailable = True
    groups = {state: [] for state in STATES}
    merged = unrecorded_merges(root, tickets, attempts)
    needed_by, followers = waiting_tickets(tickets)
    branches = remembered_branches(root, tickets, attempts)
    for identifier, handoffs in attempts.items():
        ticket, body = records[identifier]
        try:
            state, updated, card = render_ticket(root, ticket, body, handoffs, tickets, runs, attempts, merged, needed_by=needed_by[identifier],
                                                 branches=branches.get(identifier), live=live, activity=activity, control_token=control_token)
        except (OSError, WorkflowError, KeyError, TypeError, ValueError):
            skipped.append(identifier)
            continue
        # Where the user acts next, the ticket that holds back the most others is first. Equal Ready tickets stay in the sequence of their IDs.
        groups[state].append((followers[identifier] if state in ("Ready", "In Review", "Needs Work") else 0,
                              updated.timestamp() if updated and state != "Ready" else 0, card))

    columns = []
    for state, cards in groups.items():
        slug = STATE_STYLES[state]
        cards.sort(key=lambda item: item[:2], reverse=True)
        content = "".join(card for *_, card in cards)
        more = "<button type='button' class='text-button' data-more hidden></button>" if state == "Done" else ""
        columns.append(
            f"<section class='column {slug}' data-lane='{slug}'>"
            f"<h2>{state} <span>{len(cards)}</span></h2><div class='lane-cards'>{content}</div>"
            f"<p class='lane-empty'>No tickets</p>{more}</section>"
        )
    empty = "" if tickets else "There are no tickets. Tell your AI agent to create one, or run bb new."
    if skipped:
        empty = f"Could not read the ticket or handoffs for {', '.join(skipped)}. Correct the Markdown records."
    mode = (
        '<button id="refresh-board" class="icon-button" type="button" aria-label="Refresh" title="Refresh"><span aria-hidden="true">↻</span></button>'
        if live else ""
    )
    template = (ASSETS / "board_template.html").read_text(encoding="utf-8")
    try:
        policy = load_policy(root)
    except WorkflowError as error:
        comparison = f"<p class='notice' role='status'>Performance unavailable. {html_text(error)}</p>"
    else:
        comparison = render_comparison(
            tickets, attempts, runs, unavailable=telemetry_unavailable, policy=policy, catalog=load_catalog(root),
        )
    cancelled = sum(bool(ticket.get("cancelled")) for ticket in tickets.values())
    total, done = sum(map(len, groups.values())) - cancelled, len(groups["Done"]) - cancelled
    progress = (f"{done} of {total} done<span class='progress-track' aria-hidden='true'><span style='width:{100 * done / total:.1f}%'></span></span>"
                if total else "")
    values = {
        "UPDATED": timestamp(),
        "PROGRESS": progress,
        "CLEANUP": cleanup_button(root, tickets, attempts, branches) if live else "",
        "MODE": mode,
        "LIVE": "true" if live else "false",
        "RUN_DIALOG": ("<dialog id='run-dialog' class='confirm-dialog' aria-labelledby='run-title'><h2 id='run-title'>Run</h2>"
                       f"{run_form(root, control_token)}</dialog>{ticket_dialog(control_token)}" if live else ""),
        "MODE_LABEL": "Live" if live else "Snapshot",
        "MODE_CLASS": "live" if live else "snapshot",
        "HIGHLIGHT_SCRIPT": highlight_script(),
        "DESIGN_CSS": design_css(),
        "THEME_CONTROL": THEME_CONTROL,
        "THEME_SCRIPT": theme_script(),
        "BOARD_CSS": (ASSETS / "board.css").read_text(encoding="utf-8"),
        "SYNTAX_CSS": SYNTAX_CSS + HIGHLIGHT_CSS,
        "PERFORMANCE_SCRIPT": (ASSETS / "board_performance.js").read_text(encoding="utf-8"),
        "PROJECT": html_text(project_name(root)),
        "BRAND": board_brand(root, live),
        "REFRESH_INTERVAL_MS": str(BOARD_REFRESH_SECONDS * 1000),
        "EMPTY": empty,
        "COMPARISON": comparison,
        "MONITORS": render_monitors(root, attempts, control_token, tickets, runs),
        "COLUMNS": "".join(columns),
    }
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda match: values[match[1]], template).replace("<pre>", "<pre tabindex='0'>")


def project_name(root):
    return root.parent.name if root.name == ".bb" else root.name


def board_brand(root, live):
    name = (f"<span class='brand-text'><span class='project'>{html_text(project_name(root))}</span>"
            f"<span class='version'>bb_mini {__version__}</span></span>")
    if not live:
        return f"<span class='board-switch'>{name}</span>"
    return (f"<button type='button' id='board-switch' class='board-switch' popovertarget='board-menu' title='Switch project'>{name}"
            "<span id='boards-count' class='count' hidden></span><span class='chevron' aria-hidden='true'>▾</span></button>"
            "<div id='board-menu' class='surface' popover><h2>Open Boards</h2><div id='board-list'><p class='panel-note'>Loading…</p></div></div>")


def attention_count(root):
    records, attempts, _ = load_project_records(root)
    # Text from records is escaped, so only the cards themselves can contain this markup.
    return render_monitors(root, attempts, None, {key: ticket for key, (ticket, _) in records.items()}).count("<article class='worker-card surface' data-attention>")


def board_status(root):
    return {"id": board_id(root), "project": project_name(root), "version": __version__, "attention": attention_count(root)}


def render_board_list(root, port):
    current = {**board_status(root), "root": str(root.resolve()), "port": port}
    others = other_boards(root)
    rows = []
    for board in (current, *others):
        path = Path(board["root"])
        folder = str(path.parent if path.name == ".bb" else path)
        home = str(Path.home())
        folder = "~" + folder[len(home):] if folder.startswith(home + os.sep) else folder
        count = board["attention"]
        waiting = f"<span class='count'>{count} need{'s' if count == 1 else ''} you</span>" if count else ""
        body = (f"<span class='brand-text'><span class='project'>{html_text(board['project'])}</span>"
                f"<span class='version'>bb_mini {html_text(board['version'])} · {html_text(folder)}</span></span>{waiting}")
        view = "#monitors" if count else ""
        rows.append(f"<li><span class='board-row' aria-current='true'>{body}</span></li>" if board is current else
                    f"<li><a class='board-row' href='http://127.0.0.1:{board['port']}/{view}' data-attention-count='{count}'>{body}</a></li>")
    hint = "" if others else "<p class='panel-note'>Other projects appear here while their Board is open.</p>"
    return f"<ul>{''.join(rows)}</ul>{hint}"


DEFAULT_PORT = 8765


class BoardServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer also looks up the machine's name, which can hang for 30 seconds or more on slow DNS.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def board_record(root):
    """The process and port of the Board that holds, or last held, this project's lock."""
    try:
        record = json.loads((root / ".monitor-locks/board-server.json").read_text(encoding="utf-8"))
        return record if type(record["pid"]) is int and type(record["port"]) is int and record["marker"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def open_board_server(port, handler):
    """Bind the requested port, or the first free one from the default."""
    for candidate in range(DEFAULT_PORT, DEFAULT_PORT + 50) if port is None else (port,):
        try:
            return BoardServer(("127.0.0.1", candidate), handler)
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
    if port is None:
        raise WorkflowError(f"Ports {DEFAULT_PORT} to {DEFAULT_PORT + 49} are in use. Choose another with --port.")
    raise WorkflowError(f"Port {port} is in use. Choose another, or leave out --port to use a free one.")


def stop_board(root):
    """Stop this project's Board and return what happened. The lock, not the record, says whether one is running."""
    def running():
        try:
            with monitor_lock(root, "board-server"):
                return False
        except WorkflowError:
            return True

    if not running():
        return "The Board is not running."
    record = board_record(root)
    if not record or process_start_marker(record["pid"]) != record["marker"]:
        raise WorkflowError("Cannot identify the Board's process. Press Ctrl+C in the terminal that runs it.")
    os.kill(record["pid"], signal.SIGTERM)
    deadline = monotonic() + 10
    while running():
        if monotonic() > deadline:
            raise WorkflowError("The Board did not stop within 10 seconds. Press Ctrl+C in the terminal that runs it.")
        sleep(0.1)
    return "Board stopped."


def serve_board(root, port=None):
    control_token = token_urlsafe(32)
    recovery_closed = Event()

    def recover_offline_monitors():
        attempted = set()
        while not recovery_closed.wait(5):
            for path in ticket_paths(root):
                try:
                    attempts = load_attempts(root, path.stem)
                    if not attempts:
                        continue
                    attempt = attempts[-1][0]
                    handoff = attempt_path(root, path.stem, attempt["attempt"])
                    runtime = read_runtime(handoff)
                    if not runtime or runtime.get("phase") not in ("starting", "running") or monitor_active(runtime):
                        continue
                    identity = (path.stem, attempt["attempt"], runtime.get("monitor_id"))
                    if identity in attempted:
                        continue
                    pid, marker = runtime.get("worker_pid"), runtime.get("worker_start_marker")
                    if type(pid) is not int or not isinstance(marker, str) or not marker:
                        continue
                    if process_start_marker(pid) != marker:
                        continue
                    follow_path = trace_dir(root, path.stem, attempt["attempt"]) / "follow.json"
                    try:
                        follow = json.loads(follow_path.read_text(encoding="utf-8"))
                    except FileNotFoundError:
                        follow = {}
                    if follow:
                        continue
                    attempted.add(identity)
                    try:
                        recover_trace(root, path.stem, attempt["attempt"])
                        subprocess.Popen([ROOT / "bb", "--root", root, "recover-trace", path.stem,
                                          str(attempt["attempt"]), "--follow"], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    except (OSError, ValueError, WorkflowError) as error:
                        atomic_write(follow_path, json.dumps({"phase": "failed", "error": str(error),
                                     "heartbeat_at": time(), "worker_status": "unknown"}) + "\n", mode=0o600)
                except (OSError, ValueError, KeyError, TypeError, WorkflowError):
                    continue

    def watch_merges():
        """Record merges made elsewhere, such as on GitHub. The user's merge is the approval; bb done verifies it."""
        while True:
            with suppress(OSError, WorkflowError, KeyError, TypeError, ValueError):
                record_merges(root, max_age=MERGE_CHECK_SECONDS // 2)
            if recovery_closed.wait(MERGE_CHECK_SECONDS):
                return

    class BoardHandler(BaseHTTPRequestHandler):
        def local_host(self):
            port = self.server.server_port
            allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if port == 80:
                allowed.update(("127.0.0.1", "localhost"))
            return self.headers.get("Host", "").lower() in allowed

        def send_content(self, content, status=200, mime="text/html"):
            payload = content.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", f"{mime}; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def send_evidence(self, params):
            identifier = ticket_id(params["ticket"][0])
            sequence, index = int(params["attempt"][0]), int(params["index"][0])
            if sequence < 1 or index < 0:
                raise ValueError
            attempts = load_attempts(root, identifier)
            record = next((attempt for attempt, _ in attempts if attempt["attempt"] == sequence), None)
            if not record or record.get("evidence_cleaned_at"):
                self.send_error(404)
                return
            entries = record.get("evidence") or []
            if index >= len(entries) or not isinstance(entries[index], str) or not entries[index].startswith(PREFIX):
                self.send_error(404)
                return
            try:
                path, source = open_evidence(root, identifier, sequence, entries[index][len(PREFIX):])
            except (OSError, WorkflowError):
                self.send_error(404)
                return
            with source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode):
                    self.send_error(404)
                    return
                size = info.st_size
                start, end = 0, size - 1
                requested = self.headers.get("Range")
                if requested:
                    match = re.fullmatch(r"bytes=(\d*)-(\d*)", requested)
                    if not match or not any(match.groups()) or size == 0:
                        self.send_error(416)
                        return
                    if match[1]:
                        start = int(match[1])
                        end = min(int(match[2]), size - 1) if match[2] else size - 1
                    else:
                        amount = int(match[2])
                        if amount < 1:
                            self.send_error(416)
                            return
                        start = max(0, size - amount)
                    if start >= size or end < start:
                        self.send_error(416)
                        return
                mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
                        ".webp": "image/webp", ".mp4": "video/mp4", ".webm": "video/webm",
                        ".txt": "text/plain; charset=utf-8", ".log": "text/plain; charset=utf-8"}.get(path.suffix.casefold(), "application/octet-stream")
                self.send_response(206 if requested else 200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(max(0, end - start + 1)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                if mime == "application/octet-stream":
                    self.send_header("Content-Disposition", "attachment")
                if requested:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                source.seek(start)
                remaining = max(0, end - start + 1)
                while remaining:
                    chunk = source.read(min(remaining, 65536))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    remaining -= len(chunk)

        def do_POST(self):
            if not self.local_host():
                self.send_error(403)
                return
            if (self.path not in ("/worker-monitors/stop", "/worker-monitors/recover", "/worker-monitors/answer", "/workers/run", "/models/sync")
                    and self.path not in {f"/tickets/{action}" for action in TICKET_ACTIONS}):
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                limit = 65536 if self.path in ("/worker-monitors/answer", "/workers/run") or self.path.startswith("/tickets/") else 4096
                if not 0 < length <= limit or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    raise ValueError
                fields = parse_qs(self.rfile.read(length).decode("ascii"), max_num_fields=512 if self.path in ("/worker-monitors/answer", "/tickets/clean") else 50)
                token = fields["token"][0].encode("ascii")
                if not compare_digest(token, control_token.encode("ascii")):
                    self.send_error(403)
                    return
                if self.path == "/models/sync":
                    self.send_content(json.dumps(sync_models(root)), mime="application/json")
                    return
                # Each selected branch is its ticket, its name, and the commit that the user saw.
                branches, local = {}, {}
                for field, chosen in (("branch", branches), ("local", local)):
                    for value in fields.get(field, []) if self.path.startswith("/tickets/") else []:
                        owner, name, commit = value.split(" ")
                        chosen.setdefault(ticket_id(owner), {})[name] = commit
                if self.path == "/tickets/clean":
                    notes = clean_up(root, [ticket_id(value) for value in fields.get("clean", [])], branches, local)
                    if notes:
                        raise WorkflowError(" ".join(notes))
                    self.send_content("Cleaned.", 202, "text/plain")
                    return
                identifier = ticket_id(fields["ticket"][0])
                if self.path == "/workers/run":
                    note = fields.get("note", [""])[0].replace("\r\n", "\n").strip()
                    if len(note) > 4000:
                        raise WorkflowError("Write a note of 4000 characters or less.")
                    sequence = launch_worker(root, identifier, load_catalog(root), fields["provider"][0], fields["model"][0],
                                             fields.get("effort", [""])[0], fields["start"][0], clean_previous="clean" in fields, note=note)
                    self.send_content(f"Started {identifier} H-{sequence}.", 202, "text/plain")
                    return
                if self.path.startswith("/tickets/"):
                    action = self.path.rpartition("/")[2]
                    reason = fields.get("reason", [""])[0].replace("\r\n", "\n").strip()
                    if action == "cancel":
                        reason = " ".join(reason.split())
                    longest = TICKET_ACTIONS[action]
                    if longest and not 0 < len(reason) <= longest:
                        raise WorkflowError(f"Write a text of 1 to {longest} characters.")
                    choice = {"merge": "method", "result": "result"}.get(action)
                    choice = fields[choice][0] if choice else ""
                    if choice not in {"merge": METHODS, "result": ("FAIL", "BLOCKED")}.get(action, ("",)):
                        raise ValueError
                    accepted = json.loads(fields["failed"][0]) if "accept" in fields else []
                    if not isinstance(accepted, list) or not all(isinstance(name, str) for name in accepted):
                        raise ValueError
                    needed = (ticket_id(fields["needed"][0]) if action == "release" else
                              str(int(fields["needed"][0])) if action in ("close", "merge", "request-changes", "result") else "")
                    change_ticket(root, identifier, action, reason=reason, clean="clean" in fields, needed=needed, choice=choice, accepted=accepted,
                                  branches=branches.get(identifier))
                    self.send_content(f"Changed {identifier}.", 202, "text/plain")
                    return
                sequence = int(fields["attempt"][0])
                if self.path == "/worker-monitors/recover":
                    recover_trace(root, identifier, sequence)
                    runtime = read_runtime(attempt_path(root, identifier, sequence))
                    if runtime.get("worker_start_marker") and type(runtime.get("worker_pid")) is int:
                        subprocess.Popen([ROOT / "bb", "--root", root, "recover-trace", identifier, str(sequence), "--follow"],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
                    self.send_content("Available trace recovered; worker status remains unknown.", 202, "text/plain")
                    return
                monitor_id = fields["monitor"][0]
                if self.path == "/worker-monitors/answer":
                    question = fields["question"][0]
                    if sequence < 1 or not re.fullmatch(r"[0-9a-f]{32}", monitor_id) or not re.fullmatch(r"[0-9a-f]{32}", question):
                        raise ValueError
                    answer_worker(root, identifier, sequence, monitor_id, question, fields.get("answer", [""])[0],
                                  int(fields["option"][0]) if "option" in fields else None)
                    self.send_content("Answer saved; waiting for the worker to receive it.", 202, "text/plain")
                    return
                if sequence < 1 or not re.fullmatch(r"[0-9a-f]{32}", monitor_id):
                    raise ValueError
            except WorkflowError as error:
                self.send_content(str(error), 409, "text/plain")
                return
            except (KeyError, ValueError, OSError, subprocess.SubprocessError):
                self.send_error(400, "Invalid worker control request")
                return
            try:
                handoffs = load_attempts(root, identifier)
                if not handoffs or handoffs[-1][0]["attempt"] != sequence or handoffs[-1][0]["result"] is not None:
                    self.send_error(409, "This handoff is no longer active")
                    return
                if not request_monitor_stop(attempt_path(root, identifier, sequence), monitor_id):
                    self.send_error(409, "This monitor is no longer available")
                    return
            except (OSError, ValueError, WorkflowError):
                self.send_error(409, "Could not request monitor stop")
                return
            self.send_content("Stop requested", 202, "text/plain")

        def do_GET(self):
            if not self.local_host():
                self.send_error(403)
                return
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if url.path not in ("/", "/worker-events", "/worker-monitors", "/worker-evidence", "/worker-activity", "/boards", "/board-status", "/run-options", "/cleanup-options",
                                "/merge-options"):
                self.send_error(404)
                return
            try:
                if url.path == "/worker-evidence":
                    self.send_evidence(params)
                    return
                if url.path == "/board-status":
                    self.send_content(json.dumps(board_status(root)), mime="application/json")
                    return
                if url.path in ("/run-options", "/cleanup-options", "/merge-options"):
                    options = {"/run-options": start_options, "/cleanup-options": cleanup_options, "/merge-options": merge_options}[url.path]
                    try:
                        self.send_content(json.dumps(options(root, *map(ticket_id, params.get("ticket", []) if options is cleanup_options else params["ticket"][:1]))), mime="application/json")
                    except WorkflowError as error:
                        self.send_content(str(error), 409, "text/plain")
                    return
                if url.path == "/boards":
                    content = render_board_list(root, self.server.server_port)
                elif url.path == "/worker-events":
                    run = int(params["run"][0])
                    page = int(params.get("page", ["1"])[0])
                    if not 0 < run < 2**63 or not 0 < page < 2**50:
                        raise ValueError
                    content = render_timeline(root, run, page)
                    if content is None:
                        self.send_error(404)
                        return
                elif url.path == "/worker-activity":
                    sequence = int(params["attempt"][0])
                    if sequence < 1 or not TICKET_ID.fullmatch(params["ticket"][0]):
                        raise ValueError
                    content = render_attempt_activity(root, params["ticket"][0], sequence)
                    if content is None:
                        self.send_error(404)
                        return
                elif url.path == "/worker-monitors":
                    records, attempts, _ = load_project_records(root)
                    content = render_monitors(root, attempts, control_token, {key: ticket for key, (ticket, _) in records.items()})
                else:
                    content = render_board(root, live=True, control_token=control_token)
                status = 200
            except (KeyError, ValueError):
                self.send_error(400, "Invalid Board request")
                return
            except (OSError, WorkflowError, TypeError, sqlite3.Error) as error:
                content = (f"<!doctype html><html lang='en'><meta name='viewport' content='width=device-width, initial-scale=1'><title>Board error</title>"
                           f"<style>{design_css()}</style><body class='timeline'><main><h1>The Board could not load</h1>"
                           f"<p class='notice'>{html_text(error)}</p><p><a href='/'>Try again</a></p></main></body></html>")
                status = 500
            self.send_content(content, status)

    def stop(_signal, _frame):
        raise KeyboardInterrupt

    record = board_record(root)
    address = f" at http://127.0.0.1:{record['port']}" if record else ""
    busy = f"This project's Board is already open{address}. To stop it, run bb serve --stop."
    with monitor_lock(root, "board-server", busy=busy), open_board_server(port, BoardHandler) as server:
        signal.signal(signal.SIGTERM, stop)
        atomic_write(root / ".monitor-locks/board-server.json", json.dumps(
            {"pid": os.getpid(), "marker": process_start_marker(os.getpid()), "port": server.server_port}) + "\n")
        recovery_thread = Thread(target=recover_offline_monitors, daemon=True)
        recovery_thread.start()
        Thread(target=watch_merges, daemon=True).start()
        try:
            register(root, server.server_port)
        except OSError as error:
            print(f"Other Boards cannot list this one: {error}", file=sys.stderr)
        print(f"Board available at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            recovery_closed.set()
            try:
                unregister(root)
            except OSError:
                pass  # A closed Board does not answer, so its entry is ignored.
