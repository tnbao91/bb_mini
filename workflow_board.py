"""Render ticket records and serve the local HTML board."""

from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from worker_health import health_notices, read_runtime
from workflow_store import (
    ROOT, STATES, WorkflowError, attempt_path, load_attempts, load_ticket, pending_dependencies,
    ticket_paths, ticket_state, timestamp,
)

BOARD_REFRESH_SECONDS = 60


def html_text(value):
    return escape(str(value))


def render_ticket(root, ticket, body, attempts, tickets):
    identifier = html_text(ticket["id"])
    state = ticket_state(ticket, attempts, tickets)
    waiting = pending_dependencies(ticket, tickets)
    history = []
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
            notices = [("Monitoring data unavailable", "The board could not read this attempt's monitoring data.")]
        health_html = "".join(
            f"<p class='worker-health'><strong>{html_text(title)}</strong> · {html_text(detail)}</p>"
            for title, detail in notices
        )
        latest = not history
        history.append(
            (health_html if latest else "") +
            f"<details class='handoff' data-detail='{identifier}-{handoff.stem}'>"
            f"<summary>Handoff {handoff.stem} · {worker} · {result}</summary>"
            f"{'' if latest else health_html}{model_html}{summary}"
            f"<pre>{html_text(handoff_body.strip())}</pre></details>"
        )
    waiting_html = f"<p>Waiting for {html_text(', '.join(waiting))}</p>" if waiting else ""
    merge = ticket.get("merge")
    merge_html = f"<p>Merged · {html_text(merge['reference'])}</p>" if merge else ""
    history_html = "".join(history) if history else "<p>No handoffs yet.</p>"
    return state, (
        f"<article><div class='ticket-id'>{identifier}</div><h3>{html_text(ticket['title'])}</h3>"
        f"{waiting_html}{merge_html}<details data-detail='{identifier}-ticket'>"
        f"<summary>Ticket details</summary><pre>{html_text(body.strip())}</pre>"
        f"</details><div class='history'>{history_html}</div></article>"
    )


def render_board(root, *, live=False):
    records = {}
    skipped = []
    for path in ticket_paths(root):
        try:
            records[path.stem] = load_ticket(root, path.stem)
        except (OSError, WorkflowError):
            skipped.append(path.stem)
    tickets = {identifier: pair[0] for identifier, pair in records.items()}
    groups = {state: [] for state in STATES}
    for identifier, (ticket, body) in records.items():
        try:
            state, card = render_ticket(root, ticket, body, load_attempts(root, identifier), tickets)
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
    return (
        template.replace("{{UPDATED}}", timestamp()).replace("{{MODE}}", mode)
        .replace("{{SCHEDULE}}", f" · Auto-refresh every {BOARD_REFRESH_SECONDS} seconds" if live else "")
        .replace("{{REFRESH_INTERVAL_MS}}", str(BOARD_REFRESH_SECONDS * 1000))
        .replace("{{EMPTY}}", empty).replace("{{COLUMNS}}", "".join(columns))
    )


def serve_board(root, port):
    class BoardHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if urlsplit(self.path).path != "/":
                self.send_error(404)
                return
            try:
                content = render_board(root, live=True)
                status = 200
            except (OSError, WorkflowError, KeyError, TypeError) as error:
                content = f"<!doctype html><title>Board error</title><p>{html_text(error)}</p>"
                status = 500
            payload = content.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", port), BoardHandler) as server:
        print(f"Board available at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
