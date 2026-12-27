"""Render ticket records and serve the local HTML board."""

from datetime import date
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
from secrets import compare_digest, token_urlsafe
import sqlite3
from urllib.parse import parse_qs, urlsplit

from worker_health import (
    TERMINAL_HEALTH, health_notices, monitor_active, read_runtime, request_monitor_stop, stop_requested,
)
from workflow_queue import PROVIDERS, BoardQueue
from workflow_store import (
    ROOT, STATES, WorkflowError, attempt_path, load_attempts, load_ticket, monitor_lock, pending_dependencies,
    ticket_id, ticket_paths, ticket_state, timestamp,
)
from workflow_telemetry_view import (
    evidence_link, load_telemetry, render_comparison, render_run, render_ticket_totals, render_timeline,
    ticket_label,
)

BOARD_REFRESH_SECONDS = 60
STATE_STYLES = {state: state.lower().replace(" ", "-") for state in STATES}


def html_text(value):
    return escape(str(value))


def render_queue_status(queue, token):
    revision, position, provider, worker, items = queue.snapshot()
    if not items:
        return "<p>No tickets queued.</p>"
    paused = position < len(items) and items[position][1] == "Paused"
    awaiting = position < len(items) and items[position][1] == "Awaiting merge"
    changes = position < len(items) and items[position][1] == "Awaiting changes"
    status = "Queue finished" if position == len(items) else (
        "Queue paused" if paused else "Queue awaiting merge" if awaiting
        else "Queue awaiting changes" if changes else "Queue running"
    )
    rows = []
    for identifier, state, sequence, detail, _ in items:
        destination = f"attempt-{identifier}-{sequence}" if sequence else f"ticket-{identifier}"
        label = f"{identifier} H-{sequence}" if sequence else identifier
        reason = f"<p>{html_text(detail)}</p>" if detail else ""
        rows.append(
            f"<li><a href='#{html_text(destination)}'>{html_text(label)}</a>"
            f" <span class='badge'>{html_text(state)}</span>{reason}</li>"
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
    return (
        f"<p data-queue-active='{str(position < len(items)).lower()}'><strong>{status}</strong>"
        f" · {html_text(worker)} · {PROVIDERS[provider][0]}</p>"
        f"<ol class='queue-items'>{''.join(rows)}</ol>{controls}"
    )


def render_queue(queue, token, tickets):
    if queue is None:
        return ""
    choices = "".join(
        f"<option value='{html_text(identifier)}'>{html_text(identifier)} · {html_text(ticket['title'])}</option>"
        for identifier, ticket in tickets.items() if not ticket.get("merge")
    )
    providers = "".join(f"<option value='{key}'>{name}</option>" for key, (name, _, _) in PROVIDERS.items())
    return (
        "<section id='worker-queue' aria-labelledby='queue-heading'>"
        "<h3 id='queue-heading'>Ticket queue</h3>"
        "<div id='queue-state'>" + render_queue_status(queue, token) + "</div>"
        "<form id='queue-draft' action='/worker-queue/start' method='post'>"
        f"<input type='hidden' name='token' value='{html_text(token)}'>"
        "<div class='worker-filters'>"
        f"<label>Ticket <select id='queue-ticket'><option value=''>Select a ticket</option>{choices}</select></label>"
        "<button type='button' id='queue-add' disabled>Add ticket</button></div>"
        "<ol id='queue-order' class='queue-items'></ol>"
        "<div class='worker-filters'>"
        f"<label>Provider <select name='provider'>{providers}</select></label>"
        "<label>Worker <input name='worker' required maxlength='100'></label>"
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
                label = "Monitor offline"
            else:
                priority = 0
                monitor_id = runtime.get("monitor_id")
                stopping = runtime.get("interrupt_requested") or stop_requested(handoff, monitor_id)
                label = "Stopping" if stopping else ("Starting" if runtime["phase"] == "starting" else "Running")
                if control_token and monitor_id and not stopping and attempt["result"] is None:
                    control = (
                        "<form action='/worker-monitors/stop' method='post'>"
                        f"<input type='hidden' name='token' value='{html_text(control_token)}'>"
                        f"<input type='hidden' name='ticket' value='{html_text(identifier)}'>"
                        f"<input type='hidden' name='attempt' value='{sequence}'>"
                        f"<input type='hidden' name='monitor' value='{html_text(monitor_id)}'>"
                        "<button type='submit'>Stop monitor</button></form>"
                    )
        except (OSError, ValueError, KeyError, TypeError):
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


def render_ticket(root, ticket, body, attempts, tickets, runs, *, live=False):
    identifier = html_text(ticket["id"])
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
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            runtime = None
            notices = [("Monitoring data unavailable", "The board could not read this attempt's monitoring data.")]
        run = runs.get((ticket["id"], attempt["attempt"]))
        incomplete = runtime and (runtime.get("telemetry_error") or runtime.get("telemetry_truncated"))
        if run is not None:
            ticket_runs.append(run)
            telemetry_html = render_run(run, attempt, live=live, incomplete=incomplete)
            model_html = ""
        else:
            telemetry_html = "<p>Worker telemetry unavailable for this attempt.</p>" if incomplete else ""
        reference = attempt.get("reference")
        evidence = f"<p>Verification reference · {evidence_link(reference)}</p>" if reference else ""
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
        history.append(
            f"<details class='handoff' id='attempt-{identifier}-{attempt['attempt']}' "
            f"data-detail='{identifier}-{handoff.stem}'{' open' if not history else ''}>"
            f"<summary><span>Handoff {handoff.stem} · {worker}</span><span class='badge'>{result}</span></summary>"
            f"<div class='attempt-body'>{summary}{blocker}{checkout}{checks_html}{evidence}{health_html}{model_html}{telemetry_html}"
            f"<details data-detail='{identifier}-{handoff.stem}-record'><summary>Handoff record</summary>"
            f"<pre>{html_text(handoff_body.strip())}</pre></details></div></details>"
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
    tags = "".join(f"<span class='badge'>{html_text(ticket[key])}</span>"
                   for key in ("type", "difficulty") if ticket.get(key))
    current = (
        f"H-{latest['attempt']} · {html_text(latest['worker'])}" if latest is not None else "No handoff"
    )
    tone = STATE_STYLES[state]
    title = html_text(ticket["title"])
    return state, (
        f"<article class='ticket-card {tone}' data-ticket='{identifier}' data-state='{tone}' "
        f"data-type='{html_text(ticket_label(ticket, 'type'))}' "
        f"data-search='{title} {identifier} {html_text((latest or {}).get('worker', ''))}'>"
        f"<div class='card-main'><div class='card-top'><span class='ticket-id'>{identifier}</span>"
        f"<span class='badge card-state'>{state}</span></div>"
        f"<h3><a href='#ticket-{identifier}'>{title}</a></h3>"
        f"{waiting_html}<div class='card-tags'>{tags}</div>"
        f"<div class='card-foot'><span>{current}</span><a href='#ticket-{identifier}' "
        f"aria-label='Open {identifier}'>↗</a></div></div>"
        f"<details class='ticket-record' id='ticket-{identifier}' data-detail='{identifier}-ticket'>"
        f"<summary>Ticket details</summary><div class='ticket-content'>"
        f"<div class='ticket-overview'>{merge_html}{render_ticket_totals(ticket_runs, attempts)}"
        f"<details data-detail='{identifier}-description'><summary>Ticket record</summary>"
        f"<pre>{html_text(body.strip())}</pre></details></div>"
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
            state, card = render_ticket(root, ticket, body, handoffs, tickets, runs, live=live)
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
    comparison = render_comparison(
        tickets, attempts, runs, unavailable=telemetry_unavailable, live=live, since=since, until=until,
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
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda match: values[match[1]], template)


def serve_board(root, port):
    control_token = token_urlsafe(32)
    queue = BoardQueue(root)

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

        def do_POST(self):
            if not self.local_host():
                self.send_error(403)
                return
            queue_request = self.path in ("/worker-queue/start", "/worker-queue/resolve", "/worker-queue/merge")
            if self.path != "/worker-monitors/stop" and not queue_request:
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                limit = 16384 if queue_request else 4096
                if not 0 < length <= limit or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    raise ValueError
                fields = parse_qs(self.rfile.read(length).decode("ascii"), max_num_fields=103 if queue_request else 4)
                token = fields["token"][0].encode("ascii")
                if not compare_digest(token, control_token.encode("ascii")):
                    self.send_error(403)
                    return
                if queue_request:
                    self.update_queue(fields)
                    return
                identifier = ticket_id(fields["ticket"][0])
                sequence = int(fields["attempt"][0])
                monitor_id = fields["monitor"][0]
                if sequence < 1 or not re.fullmatch(r"[0-9a-f]{32}", monitor_id):
                    raise ValueError
            except (KeyError, ValueError, WorkflowError):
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
                    queue.start(fields["provider"][0], fields["worker"][0], fields.get("ticket", []))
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
            if url.path not in ("/", "/worker-events", "/worker-monitors", "/worker-queue"):
                self.send_error(404)
                return
            try:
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
        print(f"Board available at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            queue.close()
