"""Render ticket records and serve the local HTML board."""

from datetime import date, datetime, timezone
from html import escape
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from secrets import compare_digest, token_urlsafe
import sqlite3
import stat
import subprocess
from time import time
from threading import Event, Thread, Lock
from urllib.parse import parse_qs, urlencode, urlsplit

from worker_health import (
    TERMINAL_HEALTH, health_notices, monitor_active, process_start_marker, read_runtime, request_monitor_stop, stop_requested,
)
from worker_questions import answer_worker, question_alive, read_questions
from workflow_queue import PROVIDERS, BoardQueue
from worker_trace import recover_trace, redact, trace_dir
from workflow_evidence import PREFIX, local_evidence, open_evidence
from workflow_store import (
    ROOT, STATES, WorkflowError, atomic_write, attempt_path, load_attempts, load_ticket, monitor_lock, pending_dependencies,
    ticket_id, ticket_path, ticket_paths, ticket_state, timestamp, write_lock, write_record,
)
from workflow_telemetry_view import (
    evidence_link, load_telemetry, read_trace, render_comparison, render_run, render_ticket_totals, render_timeline, trace_evidence,
    ticket_label, syntax_text, highlight_script, VIEWER_CSS,
)

BOARD_REFRESH_SECONDS = 60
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

    merge = ticket.get("merge") or {}
    completed = valid(merge.get("recorded_at"))
    candidates = [valid(ticket.get("updated_at")), completed]
    for attempt, _ in attempts:
        candidates.extend((valid(attempt.get("started_at")), valid(attempt.get("finished_at"))))
        review = attempt.get("review")
        if isinstance(review, dict):
            candidates.append(valid(review.get("recorded_at")))
    updated = max((item for item in candidates if item is not None), default=None)
    return valid(ticket.get("created_at")), updated, completed


def time_html(value):
    if value is None:
        return "Not recorded"
    stamp = value.astimezone(timezone.utc).isoformat(timespec="seconds")
    return f"<time class='ticket-time' datetime='{html_text(stamp)}'>{html_text(stamp)}</time>"


def html_text(value):
    return escape(str(value))


def render_evidence(root, identifier, attempt, *, live=False):
    entries = attempt.get("evidence") or []
    if not entries:
        return "<p class='panel-note'>No evidence recorded for this attempt.</p>"
    items = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, str):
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
            items.append(f"<li>{html_text(name)} · local evidence is available on the live Board, not embedded in this snapshot</li>")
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


def render_queue_status(queue, token):
    revision, position, provider, worker, items, configs, held, cancelled = queue.snapshot()
    if not items:
        return "<p>No tickets queued.</p>"
    paused = position < len(items) and items[position][1] == "Paused"
    awaiting = position < len(items) and items[position][1] == "Awaiting merge"
    changes = position < len(items) and items[position][1] == "Awaiting changes"
    status = ("Queue cancelled" if cancelled else "Queue finished") if position == len(items) else (
        "Queue cancelling after current worker" if cancelled else "Queue paused after current worker" if held else
        "Queue paused" if paused else "Queue awaiting merge" if awaiting
        else "Queue awaiting changes" if changes else "Queue running"
    )
    rows = []
    for index, (identifier, state, sequence, detail, _) in enumerate(items):
        destination = f"attempt-{identifier}-{sequence}" if sequence else f"ticket-{identifier}"
        label = f"{identifier} H-{sequence}" if sequence else identifier
        reason = f"<p>{html_text(detail)}</p>" if detail else ""
        config = configs[index]
        label_config = " / ".join(part for part in (config.get("provider") or provider,
                                config.get("model") or "default model", config.get("effort") or "default effort") if part)
        edit = ""
        if index > position or (index == position and not config.get("dispatch") and not sequence and not config.get("awaiting_review")):
            options = "".join(f"<option value='{key}'{' selected' if key == (config.get('provider') or provider) else ''}>{name}</option>"
                              for key, (name, _, _) in PROVIDERS.items())
            edit = (f"<form action='/worker-queue/edit' method='post' class='worker-filters'>"
                    f"<input type='hidden' name='token' value='{html_text(token)}'><input type='hidden' name='revision' value='{revision}'>"
                    f"<input type='hidden' name='ticket' value='{html_text(identifier)}'>"
                    f"<select name='provider' data-catalog-provider aria-label='Provider for {html_text(identifier)}'>{options}</select>"
                    f"<select name='model' data-catalog-model data-selected='{html_text(config.get('model') or '')}' aria-label='Model for {html_text(identifier)}'></select>"
                    f"<select name='effort' data-catalog-effort data-selected='{html_text(config.get('effort') or '')}' aria-label='Effort for {html_text(identifier)}'></select>"
                    "<button name='action' value='configure'>Save</button><button name='action' value='up'>Move up</button>"
                    "<button name='action' value='down'>Move down</button><button name='action' value='remove'>Remove</button></form>")
        rows.append(
            f"<li><a href='#{html_text(destination)}'>{html_text(label)}</a>"
            f" <span class='badge'>{html_text(state)}</span><p>{html_text(label_config)}</p>{reason}{edit}</li>"
        )
    controls = ""
    if paused or awaiting or changes:
        action = "merge" if awaiting else "resolve"
        fields = (
            "<label>Merge commit <input name='reference' required maxlength='64' autocomplete='off'></label>"
            "<button type='submit'>Record merge</button>" if awaiting else
            "<button name='action' value='retry' type='submit'>Retry ticket</button>"
        )
        if paused and not items[position][4]:
            fields += "<button name='action' value='skip' type='submit'>Skip ticket</button>"
        controls = (
            f"<form action='/worker-queue/{action}' method='post' class='worker-filters'>"
            f"<input type='hidden' name='token' value='{html_text(token)}'>"
            f"<input type='hidden' name='revision' value='{revision}'>{fields}</form>"
        )
    if position < len(items) and not cancelled:
        action = "continue" if held else "pause"
        controls += (f"<form action='/worker-queue/control' method='post' class='worker-filters'>"
                     f"<input type='hidden' name='token' value='{html_text(token)}'><input type='hidden' name='revision' value='{revision}'>"
                     f"<button name='action' value='{action}'>{action.title()} queue</button>"
                     "<button name='action' value='cancel'>Cancel queue</button></form>")
        choices = []
        for path in ticket_paths(queue.root):
            if path.stem not in {entry[0] for entry in items}:
                choices.append(f"<option value='{html_text(path.stem)}'>{html_text(path.stem)}</option>")
        controls += (f"<form action='/worker-queue/edit' method='post' class='worker-filters'>"
                     f"<input type='hidden' name='token' value='{html_text(token)}'><input type='hidden' name='revision' value='{revision}'>"
                     f"<select name='ticket' required><option value=''>Select ticket</option>{''.join(choices)}</select>"
                     "<button name='action' value='add'>Add waiting ticket</button></form>")
    return (
        f"<p data-queue-active='{str(position < len(items)).lower()}'><strong>{status}</strong>"
        f" · {html_text(worker)} · {PROVIDERS[provider][0]}</p>"
        f"<ol class='queue-items'>{''.join(rows)}</ol>{controls}"
    )


def render_queue(queue, token, tickets):
    if queue is None:
        return ""
    choices = "".join(
        f"<option value='{html_text(identifier)}' data-dependencies='{html_text(json.dumps([d for d in ticket.get('dependencies', []) if not tickets.get(d, {}).get('merge') or tickets[d]['merge'].get('cleanup') in ('pending', 'blocked')]))}'>{html_text(identifier)} · {html_text(ticket['title'])}</option>"
        for identifier, ticket in tickets.items() if not ticket.get("merge")
    )
    providers = "".join(f"<option value='{key}'>{name}</option>" for key, (name, _, _) in PROVIDERS.items())
    try:
        catalog = json.loads((queue.root / "provider_models.json").read_text(encoding="utf-8"))
        catalog_options = {}
        for provider in PROVIDERS:
            entries = catalog.get("providers", {}).get(provider, {}).get("models", [])
            catalog_options[provider] = [
                {"id": model["id"], "alias": model.get("cli_alias") or "", "efforts": model.get("effort_levels") or []}
                for model in entries if isinstance(model, dict) and isinstance(model.get("id"), str)
                and (model.get("effort_levels") is None or isinstance(model.get("effort_levels"), list))
            ]
    except (OSError, ValueError, TypeError, AttributeError):
        catalog_options = {}
    return (
        f"<section id='worker-queue' aria-labelledby='queue-heading' data-catalog='{html_text(json.dumps(catalog_options, ensure_ascii=False))}'>"
        "<h3 id='queue-heading'>Ticket queue</h3>"
        "<button type='button' id='sync-models'>Sync models for selected provider</button>"
        "<div id='queue-state'>" + render_queue_status(queue, token) + "</div>"
        "<form id='queue-draft' action='/worker-queue/start' method='post'>"
        f"<input type='hidden' name='token' value='{html_text(token)}'>"
        "<div class='worker-filters'>"
        f"<label>Ticket <select id='queue-ticket'><option value=''>Select a ticket</option>{choices}</select></label>"
        "<button type='button' id='queue-add' disabled>Add ticket</button></div>"
        "<ol id='queue-order' class='queue-items'></ol>"
        "<p id='queue-dependencies' class='panel-note' role='status'></p>"
        "<p class='panel-note'>Defaults apply to tickets without overrides. Model and effort suggestions follow the selected provider.</p>"
        "<div class='worker-filters'>"
        f"<label>Provider <select name='provider' data-catalog-provider>{providers}</select></label>"
        "<label>Model <select name='model' data-catalog-model><option value=''>CLI default</option></select></label>"
        "<label>Effort <select name='effort' data-catalog-effort><option value=''>CLI default</option></select></label>"
        "<input type='hidden' name='worker' value='__auto__'><p>Worker name is generated from the ticket ID and attempt.</p>"
        "<button type='submit' id='queue-start' disabled>Start queue</button></div></form>"
        "<p id='queue-message' class='panel-note' role='status'></p></section>"
    )


def render_monitors(root, attempts, control_token=None):
    rows = []
    for identifier, handoffs in attempts.items():
        if not handoffs:
            continue
        attempt, _ = handoffs[-1]
        sequence = attempt["attempt"]
        handoff = attempt_path(root, identifier, sequence)
        control = ""
        priority = 1
        try:
            runtime = read_runtime(handoff)
            if runtime is None:
                label = "Not monitored"
            elif runtime["phase"] in TERMINAL_HEALTH:
                label = TERMINAL_HEALTH[runtime["phase"]][0]
                priority = 2
            elif not monitor_active(runtime):
                label = "Monitor offline · Worker status unknown"
                follow = {}
                try:
                    follow = json.loads((trace_dir(root, identifier, sequence) / "follow.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
                following = (isinstance(follow, dict) and follow.get("phase") == "following"
                             and type(follow.get("heartbeat_at")) in (int, float)
                             and 0 <= time() - follow["heartbeat_at"] < 10)
                if following:
                    label = "Recovery monitor active · Worker status unknown"
                elif isinstance(follow, dict) and follow.get("phase") == "failed":
                    label = "Trace recovery failed · Worker status unknown"
                if control_token and not following and runtime.get("phase") in ("starting", "running"):
                    control = ("<form action='/worker-monitors/recover' method='post'>"
                               f"<input type='hidden' name='token' value='{html_text(control_token)}'>"
                               f"<input type='hidden' name='ticket' value='{html_text(identifier)}'>"
                               f"<input type='hidden' name='attempt' value='{sequence}'>"
                               "<button type='submit'>Recover available trace</button></form>")
            else:
                priority = 0
                monitor_id = runtime.get("monitor_id")
                stopping = runtime.get("interrupt_requested") or stop_requested(handoff, monitor_id)
                label = "Stopping" if stopping else ("Starting" if runtime["phase"] == "starting" else "Running")
                questions = read_questions(handoff)
                pending = next((q for q in reversed(questions) if q.get("status") in ("waiting", "answered") and q.get("monitor") == monitor_id), None)
                if pending and not question_alive(pending):
                    label = "Question interrupted · worker status unknown"
                    pending = None
                if pending and not stopping:
                    label = "Waiting for input" if pending["status"] == "waiting" else "Answer sent · awaiting worker"
                    control += f"<p>{html_text(pending['question'])}</p>"
                    if pending["status"] == "waiting" and control_token:
                        control += ("<form action='/worker-monitors/answer' method='post'>"
                                    f"<input type='hidden' name='token' value='{html_text(control_token)}'>"
                                    f"<input type='hidden' name='ticket' value='{html_text(identifier)}'>"
                                    f"<input type='hidden' name='attempt' value='{sequence}'>"
                                    f"<input type='hidden' name='monitor' value='{html_text(monitor_id)}'>"
                                    f"<input type='hidden' name='question' value='{html_text(pending['id'])}'>"
                                    "<label>Answer <textarea name='answer' maxlength='4000' required></textarea></label>"
                                    "<button type='submit'>Send answer</button></form>")
                if control_token and monitor_id and not stopping and attempt["result"] is None:
                    control += (
                        "<form action='/worker-monitors/stop' method='post'>"
                        f"<input type='hidden' name='token' value='{html_text(control_token)}'>"
                        f"<input type='hidden' name='ticket' value='{html_text(identifier)}'>"
                        f"<input type='hidden' name='attempt' value='{sequence}'>"
                        f"<input type='hidden' name='monitor' value='{html_text(monitor_id)}'>"
                        "<button type='submit'>Stop worker</button></form>"
                    )
        except (OSError, ValueError, KeyError, TypeError, WorkflowError):
            label = "Monitoring data unavailable"
        if attempt["result"] is not None and priority != 0:
            priority = 2
        identifier = html_text(identifier)
        group = ("live", "attention", "ended")[priority]
        rows.append((priority,
            f"<tr data-monitor-group='{group}'><th scope='row'>{html_text(attempt['worker'])}</th>"
            f"<td><a href='#attempt-{identifier}-{sequence}'>{identifier} H-{sequence}</a></td>"
            f"<td><span class='badge monitor-{group}'>{label}</span></td><td>{control}</td></tr>"
        ))
    if not rows:
        return "<p>No worker handoffs yet.</p>"
    rows.sort(key=lambda row: row[0])
    return (
        "<div class='worker-table'><table><thead><tr><th scope='col'>Worker</th><th scope='col'>Handoff</th>"
        "<th scope='col'>Monitor status</th><th scope='col'>Action</th></tr></thead><tbody>"
        + "".join(row for _, row in rows) + "</tbody></table></div>"
    )


def ticket_revision(ticket, body):
    payload = json.dumps([ticket, body], ensure_ascii=False, sort_keys=True).encode("utf-8")
    return sha256(payload).hexdigest()


def render_ticket(root, ticket, body, attempts, tickets, runs, *, live=False, control_token=None):
    identifier = html_text(ticket["id"])
    created, updated, completed = ticket_times(ticket, attempts)
    updated_sort = str(int(updated.timestamp() * 1000)) if updated else ""
    state = ticket_state(ticket, attempts, tickets)
    waiting = pending_dependencies(ticket, tickets)
    history = []
    ticket_runs = []
    for attempt, handoff_body in reversed(attempts):
        handoff = attempt_path(root, ticket["id"], attempt["attempt"])
        result = html_text(attempt["result"] or "Active attempt")
        if attempt.get("review"):
            result += " · Changes requested"
        worker = html_text(attempt["worker"])
        summary = f"<p class='attempt-summary'>{html_text(attempt['summary'])}</p>" if attempt.get("summary") else ""
        model = " / ".join(attempt.get(key) or "" for key in ("provider", "model", "effort")).strip(" /")
        model_html = f"<p>{html_text(model)}</p>" if model else ""
        try:
            runtime = read_runtime(handoff)
            notices = health_notices(attempt, runtime)
            if monitor_active(runtime):
                pending = next((q for q in reversed(read_questions(handoff))
                                if q.get("status") in ("waiting", "answered")
                                and q.get("monitor") == runtime.get("monitor_id") and question_alive(q)), None)
                if pending:
                    notices = [item for item in notices if item[0] != "Worker may be stalled"]
                    notices.append(("Waiting for input" if pending["status"] == "waiting" else "Answer sent",
                                    "Open Worker monitors to respond." if pending["status"] == "waiting" else "Waiting for the worker to receive the answer."))
        except (OSError, ValueError, KeyError, TypeError, OverflowError, WorkflowError):
            runtime = None
            notices = [("Monitoring data unavailable", "The board could not read this attempt's monitoring data.")]
        run = runs.get((ticket["id"], attempt["attempt"]))
        staged_report = ""
        if attempt.get("result") is None and runtime and runtime.get("phase") in ("starting", "running") and not monitor_active(runtime):
            try:
                staged = json.loads(handoff.with_suffix(".result.runtime.json").read_text(encoding="utf-8"))
                if isinstance(staged, dict):
                    staged_report = (f"<details data-detail='{identifier}-{attempt['attempt']}-staged'><summary>Worker report staged · not applied</summary>"
                                     "<p>Monitor is offline. Review the report and verify worker state before recording a result.</p>"
                                     f"<pre>{syntax_text(json.dumps(redact(staged), ensure_ascii=False, indent=2), 'json')}</pre></details>")
            except (OSError, ValueError, TypeError):
                pass
        incomplete = runtime and (runtime.get("telemetry_error") or runtime.get("telemetry_truncated"))
        if run is not None:
            ticket_runs.append(run)
            telemetry_html = render_run(run, attempt, live=live, incomplete=incomplete, runtime=runtime)
            model_html = ""
        else:
            telemetry_html = "<p>Worker telemetry unavailable for this attempt.</p>" if incomplete else ""
            recovered = read_trace(root, ticket["id"], attempt["attempt"])
            if recovered is not None:
                prefix = f"{ticket['id']}-{attempt['attempt']}-offline"
                telemetry_html += (f"<details data-detail='{html_text(prefix)}-trace'><summary>Detailed worker trace</summary>"
                                   f"{trace_evidence(recovered, prefix=prefix)}</details>")
        reference = attempt.get("reference")
        evidence = (f"<p>Verification reference · {evidence_link(reference)}</p>" if reference else "") + render_evidence(root, ticket["id"], attempt, live=live)
        checkout = ""
        if attempt.get("worktree"):
            checkout = (
                f"<p>Branch <code>{html_text(attempt.get('branch'))}</code> · "
                f"Worktree <code>{html_text(root / attempt['worktree'])}</code></p>"
            )
        checks = "".join(f"<li>{html_text(check)}</li>" for check in attempt.get("checks") or [])
        checks_html = f"<h4>Verification checks</h4><ul class='checks'>{checks}</ul>" if checks else ""
        blocker = f"<p class='worker-health'>{html_text(attempt['blocker'])}</p>" if attempt.get("blocker") else ""
        health_html = "".join(
            f"<p class='worker-health'><strong>{html_text(title)}</strong> · {html_text(detail)}</p>"
            for title, detail in notices
        )
        try:
            exchanges = read_questions(handoff)
            exchange_rows = "".join(
                f"<p><strong>Worker:</strong> {html_text(q.get('question', ''))}</p>"
                + (f"<p><strong>You:</strong> {html_text(q['answer'])} · {html_text(q.get('status', ''))}</p>" if q.get('answer') else "<p>Waiting for an answer.</p>")
                for q in exchanges if isinstance(q, dict)
            )
        except (OSError, ValueError, WorkflowError):
            exchange_rows = "<p>Questions unavailable.</p>"
        questions_html = f"<details><summary>Worker questions</summary>{exchange_rows}</details>" if exchange_rows else ""
        history.append(
            f"<details class='handoff' id='attempt-{identifier}-{attempt['attempt']}' "
            f"data-detail='{identifier}-{handoff.stem}'{' open' if not history else ''}>"
            f"<summary><span>Handoff {handoff.stem} · {worker}</span><span class='badge'>{result}</span></summary>"
            f"<div class='attempt-body'>{summary}{blocker}{checkout}{checks_html}{evidence}{health_html}{model_html}{staged_report}{questions_html}{telemetry_html}"
            f"<details data-detail='{identifier}-{handoff.stem}-record'><summary>Handoff record</summary>"
            f"<pre>{syntax_text(handoff_body.strip(), 'markdown')}</pre></details></div></details>"
        )
    latest = attempts[-1][0] if attempts else None
    blocker = f"Waiting for {', '.join(waiting)}" if waiting else (latest or {}).get("blocker")
    waiting_html = f"<p class='card-blocker'>{html_text(blocker)}</p>" if blocker else ""
    merge = ticket.get("merge")
    merge_html = f"<p>Merged · {html_text(merge['reference'])}</p>" if merge else ""
    if merge and merge.get("github"):
        proof = merge["github"]
        checks = ", ".join(f"{check['name']} ({check['outcome']})" for check in proof["checks"])
        merge_html += (
            f"<p>Verified GitHub pull request · {evidence_link(proof['pr'])}</p>"
            f"<p>CI on <code>{html_text(proof['head'])}</code> · {html_text(checks)}</p>"
        )
    if merge and merge.get("cleanup_error"):
        merge_html += f"<p class='worker-health'>{html_text(merge['cleanup_error'])}</p>"
    history_html = "".join(history) if history else "<p>No handoffs yet.</p>"
    tags = "".join(f"<span class='badge'>{html_text(ticket_label(ticket, key) if key == 'difficulty' else ticket[key])}</span>"
                   for key in ("type", "domain", "difficulty") if ticket.get(key))
    current = (
        f"H-{latest['attempt']} · {html_text(latest['worker'])}" if latest is not None else "No handoff"
    )
    tone = STATE_STYLES[state]
    title = html_text(ticket["title"])
    return state, (
        f"<article class='ticket-card {tone}' data-ticket='{identifier}' data-state='{tone}' "
        f"data-type='{html_text(ticket_label(ticket, 'type'))}' data-updated='{updated_sort}' "
        f"data-search='{title} {identifier} {html_text((latest or {}).get('worker', ''))}'>"
        f"<div class='card-main'><div class='card-top'><span class='ticket-id'>{identifier}</span>"
        f"<span class='badge card-state'>{state}</span></div>"
        f"<h3><a href='#ticket-{identifier}'>{title}</a></h3>"
        f"{waiting_html}<div class='card-tags'>{tags}</div><p class='card-date'>Updated {time_html(updated)}</p>"
        f"<div class='card-foot'><span>{current}</span><a href='#ticket-{identifier}' "
        f"aria-label='Open {identifier}'>↗</a></div></div>"
        f"<details class='ticket-record' id='ticket-{identifier}' data-detail='{identifier}-ticket'>"
        f"<summary>Ticket details</summary><div class='ticket-content'>"
        f"<div class='ticket-overview'><p>Created: {time_html(created)}</p><p>Last recorded update: {time_html(updated)}</p><p>Completed: {time_html(completed)}</p>{merge_html}{render_ticket_totals(ticket_runs, attempts)}"
        f"<details data-detail='{identifier}-description'><summary>Ticket record</summary>"
        f"<pre>{syntax_text(body.strip(), 'markdown')}</pre></details></div>"
        f"<h3 class='detail-heading'>Handoffs</h3><div class='history'>{history_html}</div>"
        f"</div></details></article>"
    )


def render_board(root, *, live=False, since=None, until=None, control_token=None, queue=None):
    records = {}
    skipped = []
    for path in ticket_paths(root):
        try:
            records[path.stem] = load_ticket(root, path.stem)
        except (OSError, WorkflowError):
            skipped.append(path.stem)
    tickets = {identifier: pair[0] for identifier, pair in records.items()}
    attempts = {}
    for identifier in records:
        try:
            attempts[identifier] = load_attempts(root, identifier)
        except (OSError, WorkflowError, KeyError, TypeError, ValueError):
            skipped.append(identifier)
    telemetry_unavailable = False
    try:
        runs = load_telemetry(root, attempts)
    except (OSError, sqlite3.Error, ValueError):
        runs = {}
        telemetry_unavailable = True
    groups = {state: [] for state in STATES}
    types = set()
    for identifier, handoffs in attempts.items():
        ticket, body = records[identifier]
        try:
            state, card = render_ticket(root, ticket, body, handoffs, tickets, runs, live=live, control_token=control_token)
        except (OSError, WorkflowError, KeyError, TypeError, ValueError):
            skipped.append(identifier)
            continue
        groups[state].append(card)
        types.add(ticket_label(ticket, "type"))

    columns = []
    for state, cards in groups.items():
        slug = STATE_STYLES[state]
        content = "".join(cards) if cards else ""
        columns.append(
            f"<section class='column {slug}' data-lane='{slug}'>"
            f"<h2>{state} <span>{len(cards)}</span></h2><div class='lane-cards'>{content}</div>"
            "<p class='lane-empty'>No tickets</p></section>"
        )
    empty = "" if tickets else "No tickets yet. Create a ticket to add it to the board."
    if skipped:
        empty = f"Could not read the ticket or handoffs for {', '.join(skipped)}. Check the Markdown records."
    mode = (
        '<button id="refresh-board" type="button"><span aria-hidden="true">↻</span> Refresh</button>'
        if live else ""
    )
    template = (ROOT / "board_template.html").read_text(encoding="utf-8")
    from workflow_performance import load_policy
    comparison = render_comparison(
        tickets, attempts, runs, unavailable=telemetry_unavailable, live=live, since=since, until=until, policy=load_policy(root),
    )
    metrics = (
        ("open", sum(map(len, groups.values())) - len(groups["Done"]), "Open tickets"),
        ("in-progress", len(groups["In Progress"]), "In progress"),
        ("in-review", len(groups["In Review"]), "Awaiting review"),
        ("blocked", len(groups["Blocked"]), "Blocked"),
    )
    values = {
        "UPDATED": timestamp(),
        "MODE": mode,
        "MODE_LABEL": "Live board" if live else "Snapshot",
        "MODE_CLASS": "live" if live else "snapshot",
        "HIGHLIGHT_SCRIPT": highlight_script(),
        "VIEWER_CSS": VIEWER_CSS,
        "PERFORMANCE_SCRIPT": (ROOT / "board_performance.js").read_text(encoding="utf-8"),
        "PROJECT": html_text(root.parent.name if root.name == ".bb" else root.name),
        "METRICS": "".join(
            f"<button class='metric {key}' type='button' data-focus-status='{key}' aria-pressed='false'>"
            f"<span>{label}</span><strong>{count}</strong><span class='metric-arrow' aria-hidden='true'>↗</span>"
            "</button>" for key, count, label in metrics
        ),
        "STATUS_OPTIONS": "".join(
            f"<option value='{STATE_STYLES[state]}'>{state}</option>" for state in STATES
        ),
        "TYPE_OPTIONS": "".join(f"<option>{html_text(kind)}</option>" for kind in sorted(types)),
        "REFRESH_INTERVAL_MS": str(BOARD_REFRESH_SECONDS * 1000),
        "EMPTY": empty,
        "COMPARISON": comparison,
        "MONITORS": render_monitors(root, attempts, control_token),
        "QUEUE": render_queue(queue, control_token, tickets),
        "COLUMNS": "".join(columns),
    }
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda match: values[match[1]], template).replace("<pre>", "<pre tabindex='0'>")


def serve_board(root, port):
    control_token = token_urlsafe(32)
    queue = BoardQueue(root)
    recovery_closed = Event()
    ticket_creation_lock = Lock()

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
            queue_request = self.path in ("/worker-queue/start", "/worker-queue/resolve", "/worker-queue/merge",
                                          "/worker-queue/control", "/worker-queue/edit")
            if self.path not in ("/worker-monitors/stop", "/worker-monitors/recover", "/worker-monitors/answer") and not queue_request and self.path not in ("/tickets/create", "/tickets/edit", "/models/sync"):
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                limit = 65536 if queue_request or self.path in ("/tickets/create", "/tickets/edit", "/models/sync", "/worker-monitors/answer") else 4096
                if not 0 < length <= limit or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    raise ValueError
                fields = parse_qs(self.rfile.read(length).decode("ascii"), max_num_fields=512 if queue_request or self.path in ("/tickets/create", "/tickets/edit", "/models/sync", "/worker-monitors/answer") else 4)
                token = fields["token"][0].encode("ascii")
                if not compare_digest(token, control_token.encode("ascii")):
                    self.send_error(403)
                    return
                if self.path == "/tickets/edit":
                    identifier = ticket_id(fields["ticket"][0])
                    title, body = fields["title"][0].strip(), fields["body"][0].strip()
                    revision = fields["revision"][0]
                    if not title or not body or "\n" in title or "\r" in title:
                        raise ValueError
                    with write_lock(root):
                        ticket, old_body = load_ticket(root, identifier)
                        if not compare_digest(ticket_revision(ticket, old_body), revision):
                            raise WorkflowError("Ticket changed since you opened it. Reload and review the latest version before saving.")
                        old_heading = "# " + ticket["title"]
                        if title != ticket["title"] and body.split("\n", 1)[0] == old_heading:
                            body = "# " + title + body[len(old_heading):]
                        ticket["title"] = title
                        for key in ("type", "domain", "difficulty"):
                            value = fields.get(key, [""])[0].strip()
                            if value:
                                if len(value) > 100 or not value.isprintable():
                                    raise ValueError
                                ticket[key] = value
                            else:
                                ticket.pop(key, None)
                        ticket["updated_at"] = timestamp()
                        write_record(ticket_path(root, identifier), ticket, body)
                    self.send_content("Ticket saved.", 200, "text/plain")
                    return
                if self.path == "/models/sync":
                    provider = fields["provider"][0]
                    if provider not in PROVIDERS:
                        raise ValueError
                    try:
                        result = subprocess.run([str(ROOT / "bb"), "models", "--provider", provider,
                                                 "--output", str(root / "provider_models.json")],
                                                capture_output=True, text=True, timeout=90)
                    except subprocess.TimeoutExpired:
                        self.send_content("Model sync timed out.", 504, "text/plain")
                        return
                    self.send_content((result.stdout + result.stderr).strip() or "Model sync finished.",
                                      200 if result.returncode == 0 else 409, "text/plain")
                    return
                if self.path == "/tickets/create":
                    command = [str(ROOT / "bb"), "--root", str(root), "new"]
                    for key in ("title", "description", "acceptance", "check", "type", "domain", "difficulty"):
                        value = fields.get(key, [""])[0].strip()
                        if key in ("title", "description", "acceptance") and not value:
                            raise ValueError
                        if value:
                            command.extend(["--" + key, value])
                    with ticket_creation_lock:
                        numbers = [int(path.stem[2:]) for path in ticket_paths(root)
                                   if re.fullmatch(r"T-[1-9][0-9]*", path.stem)]
                        identifier = f"T-{max(numbers, default=0) + 1}"
                        command.insert(4, identifier)
                        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
                    self.send_content((result.stdout if result.returncode == 0 else result.stderr) or "Could not create ticket.",
                                      201 if result.returncode == 0 else 409, "text/plain")
                    return
                if queue_request:
                    self.update_queue(fields)
                    return
                identifier = ticket_id(fields["ticket"][0])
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
                    answer_worker(root, identifier, sequence, monitor_id, question, fields["answer"][0])
                    self.send_content("Answer saved; waiting for the worker to receive it.", 202, "text/plain")
                    return
                if sequence < 1 or not re.fullmatch(r"[0-9a-f]{32}", monitor_id):
                    raise ValueError
            except WorkflowError as error:
                self.send_content(str(error), 409, "text/plain")
                return
            except (KeyError, ValueError, OSError):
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

        def update_queue(self, fields):
            try:
                if self.path == "/worker-queue/start":
                    tickets = fields.get("ticket", [])
                    overrides = {identifier: {key: fields.get(f"config_{identifier}_{key}", [""])[0]
                                              for key in ("provider", "model", "effort")} for identifier in tickets}
                    queue.start(fields["provider"][0], fields["worker"][0], tickets,
                                fields.get("model", [""])[0], fields.get("effort", [""])[0], overrides)
                elif self.path == "/worker-queue/control":
                    queue.control(fields["action"][0], fields["revision"][0])
                elif self.path == "/worker-queue/edit":
                    queue.edit(fields["revision"][0], fields["action"][0], fields["ticket"][0],
                               fields.get("provider", [""])[0], fields.get("model", [""])[0], fields.get("effort", [""])[0])
                elif self.path == "/worker-queue/merge":
                    reference = fields["reference"][0].strip()
                    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", reference):
                        raise WorkflowError("Enter the merge commit SHA.")
                    queue.record_merge(fields["revision"][0], reference)
                else:
                    action = fields["action"][0]
                    if action not in ("retry", "skip"):
                        raise ValueError
                    queue.resolve(action, fields["revision"][0])
            except (OSError, WorkflowError) as error:
                self.send_content(str(error), 409, "text/plain")
                return
            self.send_content(render_queue_status(queue, control_token), 202)

        def do_GET(self):
            if not self.local_host():
                self.send_error(403)
                return
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if url.path not in ("/", "/worker-events", "/worker-monitors", "/worker-queue", "/worker-evidence"):
                self.send_error(404)
                return
            try:
                if url.path == "/worker-evidence":
                    self.send_evidence(params)
                    return
                if url.path == "/worker-events":
                    run = int(params["run"][0])
                    page = int(params.get("page", ["1"])[0])
                    if not 0 < run < 2**63 or not 0 < page < 2**50:
                        raise ValueError
                    content = render_timeline(root, run, page)
                    if content is None:
                        self.send_error(404)
                        return
                elif url.path == "/worker-monitors":
                    attempts = {}
                    for path in ticket_paths(root):
                        try:
                            attempts[path.stem] = load_attempts(root, path.stem)
                        except (OSError, ValueError, WorkflowError):
                            continue
                    content = render_monitors(root, attempts, control_token)
                elif url.path == "/worker-queue":
                    content = render_queue_status(queue, control_token)
                else:
                    dates = {
                        key: date.fromisoformat(params[key][0]) if key in params else None
                        for key in ("since", "until")
                    }
                    content = render_board(root, live=True, control_token=control_token, queue=queue, **dates)
                status = 200
            except (KeyError, ValueError):
                self.send_error(400, "Invalid Board filter or timeline request")
                return
            except (OSError, WorkflowError, TypeError, sqlite3.Error) as error:
                content = f"<!doctype html><title>Board error</title><p>{html_text(error)}</p>"
                status = 500
            self.send_content(content, status)

    with monitor_lock(root, "board-server"), ThreadingHTTPServer(("127.0.0.1", port), BoardHandler) as server:
        queue.restore()
        recovery_thread = Thread(target=recover_offline_monitors, daemon=True)
        recovery_thread.start()
        print(f"Board available at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            recovery_closed.set()
            queue.close()
