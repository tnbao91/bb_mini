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
from workflow_store import (
    ROOT, STATES, WorkflowError, attempt_path, load_attempts, load_ticket, pending_dependencies,
    ticket_id, ticket_paths, ticket_state, timestamp,
)
from workflow_telemetry_view import (
    evidence_link, load_telemetry, render_comparison, render_run, render_ticket_totals, render_timeline,
)

BOARD_REFRESH_SECONDS = 60


def html_text(value):
    return escape(str(value))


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
        if attempt["result"] is not None:
            priority = 2
        identifier = html_text(identifier)
        rows.append((priority,
            f"<tr><td>{html_text(attempt['worker'])}</td>"
            f"<td><a href='#attempt-{identifier}-{sequence}'>{identifier} H-{sequence}</a></td>"
            f"<td>{label}</td><td>{control}</td></tr>"
        ))
    if not rows:
        return "<p>No worker handoffs yet.</p>"
    rows.sort(key=lambda row: row[0])
    return (
        "<div class='worker-table'><table><thead><tr><th>Worker</th><th>Handoff</th>"
        "<th>Monitor status</th><th>Action</th></tr></thead><tbody>"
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
        summary = f"<p>{html_text(attempt['summary'])}</p>" if attempt.get("summary") else ""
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
        health_html = "".join(
            f"<p class='worker-health'><strong>{html_text(title)}</strong> · {html_text(detail)}</p>"
            for title, detail in notices
        )
        latest = not history
        history.append(
            (health_html if latest else "") +
            f"<details class='handoff' id='attempt-{identifier}-{attempt['attempt']}' "
            f"data-detail='{identifier}-{handoff.stem}'>"
            f"<summary>Handoff {handoff.stem} · {worker} · {result}</summary>"
            f"{'' if latest else health_html}{model_html}{summary}{telemetry_html}{evidence}"
            f"<pre>{html_text(handoff_body.strip())}</pre></details>"
        )
    waiting_html = f"<p>Waiting for {html_text(', '.join(waiting))}</p>" if waiting else ""
    merge = ticket.get("merge")
    merge_html = f"<p>Merged · {html_text(merge['reference'])}</p>" if merge else ""
    history_html = "".join(history) if history else "<p>No handoffs yet.</p>"
    tags = " · ".join(html_text(ticket[key]) for key in ("type", "difficulty") if ticket.get(key))
    tags_html = f"<p>{tags}</p>" if tags else ""
    return state, (
        f"<article><div class='ticket-id'>{identifier}</div><h3>{html_text(ticket['title'])}</h3>"
        f"{tags_html}{render_ticket_totals(ticket_runs, attempts)}"
        f"{waiting_html}{merge_html}<details data-detail='{identifier}-ticket'>"
        f"<summary>Ticket details</summary><pre>{html_text(body.strip())}</pre>"
        f"</details><div class='history'>{history_html}</div></article>"
    )


def render_board(root, *, live=False, since=None, until=None, control_token=None):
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
    for identifier, handoffs in attempts.items():
        ticket, body = records[identifier]
        try:
            state, card = render_ticket(root, ticket, body, handoffs, tickets, runs, live=live)
        except (OSError, WorkflowError, KeyError, TypeError, ValueError):
            skipped.append(identifier)
            continue
        groups[state].append(card)

    columns = []
    for state, cards in groups.items():
        slug = state.lower().replace(" ", "-")
        content = "".join(cards) if cards else ""
        columns.append(
            f"<section class='column {slug}'><h2>{state} <span>{len(cards)}</span></h2>{content}</section>"
        )
    empty = "" if tickets else "No tickets yet. Create a ticket to add it to the board."
    if skipped:
        empty = f"Could not read the ticket or handoffs for {', '.join(skipped)}. Check the Markdown records."
    mode = (
        '<button id="refresh-board" type="button">Refresh board</button>'
        if live else ""
    )
    template = (ROOT / "board_template.html").read_text(encoding="utf-8")
    comparison = render_comparison(
        tickets, attempts, runs, unavailable=telemetry_unavailable, live=live, since=since, until=until,
    )
    values = {
        "UPDATED": timestamp(),
        "MODE": mode,
        "SCHEDULE": f" · Auto-refresh every {BOARD_REFRESH_SECONDS} seconds" if live else "",
        "REFRESH_INTERVAL_MS": str(BOARD_REFRESH_SECONDS * 1000),
        "EMPTY": empty,
        "COMPARISON": comparison,
        "MONITORS": render_monitors(root, attempts, control_token),
        "COLUMNS": "".join(columns),
    }
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda match: values[match[1]], template)


def serve_board(root, port):
    control_token = token_urlsafe(32)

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
            if self.path != "/worker-monitors/stop":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    raise ValueError
                fields = parse_qs(self.rfile.read(length).decode("ascii"), max_num_fields=4)
                token = fields["token"][0].encode("ascii")
                if not compare_digest(token, control_token.encode("ascii")):
                    self.send_error(403)
                    return
                identifier = ticket_id(fields["ticket"][0])
                sequence = int(fields["attempt"][0])
                monitor_id = fields["monitor"][0]
                if sequence < 1 or not re.fullmatch(r"[0-9a-f]{32}", monitor_id):
                    raise ValueError
            except (KeyError, ValueError, WorkflowError):
                self.send_error(400, "Invalid monitor stop request")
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
            if url.path not in ("/", "/worker-events", "/worker-monitors"):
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
                else:
                    dates = {
                        key: date.fromisoformat(params[key][0]) if key in params else None
                        for key in ("since", "until")
                    }
                    content = render_board(root, live=True, control_token=control_token, **dates)
                status = 200
            except (KeyError, ValueError):
                self.send_error(400, "Invalid Board filter or timeline request")
                return
            except (OSError, WorkflowError, TypeError, sqlite3.Error) as error:
                content = f"<!doctype html><title>Board error</title><p>{html_text(error)}</p>"
                status = 500
            self.send_content(content, status)

    with ThreadingHTTPServer(("127.0.0.1", port), BoardHandler) as server:
        print(f"Board available at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
