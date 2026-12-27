#!/usr/bin/env python3
"""Track tickets, worker attempts, verification and merge decisions in Markdown."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.parse import urlsplit

from worker_health import health_notices, monitor_command, new_runtime, read_runtime, runtime_path

ROOT = Path(__file__).resolve().parent
BOARD_REFRESH_SECONDS = 60
INSTALL_FILES = ("bb", "AI.md", "workflow.py", "worker_health.py", "sync_models.py", "board_template.html", "README.md")
TICKET_ID = re.compile(r"[A-Z][A-Z0-9]*-\d+")
ATTEMPT_FILE = re.compile(r"\d{3,}\.md")
STATES = ("Ready", "In Progress", "In Review", "Needs Work", "Blocked", "Done")
RESULT_STATES = {"PASS": "In Review", "FAIL": "Needs Work", "BLOCKED": "Blocked"}


class WorkflowError(Exception):
    """An invalid workflow operation or record."""


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ticket_id(value):
    if not TICKET_ID.fullmatch(value):
        raise WorkflowError(f"Invalid ticket ID {value!r}. Use a format such as T-001.")
    return value


def read_record(path):
    try:
        opening, metadata, closing, body = path.read_text(encoding="utf-8").split("\n", 3)
        data = json.loads(metadata)
        if opening != "---" or closing != "---" or not isinstance(data, dict):
            raise ValueError
    except (UnicodeError, ValueError) as error:
        raise WorkflowError(f"Invalid Markdown record: {path}") from error
    return data, body


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as output:
            temporary = Path(output.name)
            output.write(content)
        if path.exists():
            temporary.chmod(path.stat().st_mode & 0o777)
        else:
            temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_record(path, data, body):
    metadata = json.dumps(data, ensure_ascii=False, separators=(", ", ": "))
    atomic_write(path, f"---\n{metadata}\n---\n{body.strip()}\n")


@contextmanager
def write_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".workflow.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def ticket_path(root, identifier):
    return root / "tickets" / f"{ticket_id(identifier)}.md"


def attempt_path(root, identifier, sequence):
    return root / "handoffs" / ticket_id(identifier) / f"{sequence:03d}.md"


def load_ticket(root, identifier):
    path = ticket_path(root, identifier)
    if not path.is_file():
        raise WorkflowError(f"Ticket {identifier} does not exist.")
    ticket, body = read_record(path)
    if ticket.get("id") != identifier or not isinstance(ticket.get("title"), str):
        raise WorkflowError(f"Ticket ID or title is invalid in {path}.")
    dependencies = ticket.get("dependencies", [])
    if not isinstance(dependencies, list) or any(
        not isinstance(item, str) or not TICKET_ID.fullmatch(item) for item in dependencies
    ):
        raise WorkflowError(f"Invalid dependencies in {path}.")
    return ticket, body


def load_attempts(root, identifier):
    attempts = []
    for path in (root / "handoffs" / identifier).glob("*.md"):
        if not ATTEMPT_FILE.fullmatch(path.name):
            continue
        attempt, body = read_record(path)
        if (
            attempt.get("ticket_id") != identifier
            or attempt.get("attempt") != int(path.stem)
            or attempt.get("result") not in (*RESULT_STATES, None)
            or not isinstance(attempt.get("worker"), str)
        ):
            raise WorkflowError(f"Invalid handoff metadata in {path}.")
        attempts.append((attempt, body))
    return sorted(attempts, key=lambda item: item[0]["attempt"])


def pending_dependencies(ticket, tickets):
    return [
        dependency for dependency in ticket.get("dependencies", [])
        if not tickets.get(dependency, {}).get("merge")
    ]


def ticket_state(ticket, attempts, tickets):
    if ticket.get("merge"):
        return "Done"
    latest = attempts[-1][0] if attempts else None
    if latest and latest["result"] is None:
        return "In Progress"
    if pending_dependencies(ticket, tickets):
        return "Blocked"
    if latest:
        if latest.get("review"):
            return "Needs Work"
        return RESULT_STATES[latest["result"]]
    return "Ready"


def ticket_records(root):
    return {
        path.stem: load_ticket(root, path.stem)
        for path in sorted((root / "tickets").glob("*.md"))
        if TICKET_ID.fullmatch(path.stem)
    }


def list_section(title, items):
    if not items:
        return ""
    return f"\n\n## {title}\n\n" + "\n".join(f"- {item}" for item in items)


def create_ticket(root, args):
    path = ticket_path(root, args.ticket)
    if path.exists():
        raise WorkflowError(f"Ticket {args.ticket} already exists.")
    dependencies = list(dict.fromkeys(args.depends_on))
    for dependency in dependencies:
        load_ticket(root, dependency)
    ticket = {
        "id": args.ticket,
        "title": args.title,
        "created_at": timestamp(),
        "dependencies": dependencies,
        "merge": None,
    }
    body = f"# {args.title}\n\n## Description\n\n{args.description}"
    body += list_section("Acceptance Criteria", args.acceptance)
    body += list_section("Verification Plan", args.check)
    body += list_section("Allowed Files", args.allowed_file)
    body += list_section("Attachments", args.attach)
    body += list_section("Specification", [args.spec] if args.spec else [])
    write_record(path, ticket, body)
    print(f"Created {path.relative_to(root)}")


def start_attempt(root, args):
    ticket, _ = load_ticket(root, args.ticket)
    attempts = load_attempts(root, args.ticket)
    if ticket.get("merge"):
        raise WorkflowError(f"Ticket {args.ticket} is already done.")
    if attempts:
        latest = attempts[-1][0]
        if latest["result"] is None or (latest["result"] == "PASS" and not latest.get("review")):
            raise WorkflowError(f"Ticket {args.ticket} already has an active attempt or awaits review.")
    waiting = [
        dependency for dependency in ticket.get("dependencies", [])
        if not load_ticket(root, dependency)[0].get("merge")
    ]
    if waiting:
        raise WorkflowError(f"Waiting for dependencies: {', '.join(waiting)}.")
    previous = attempts[-1][0]["attempt"] if attempts else None
    sequence = previous + 1 if previous is not None else 1
    data = {
        "ticket_id": args.ticket,
        "attempt": sequence,
        "worker": args.worker,
        "provider": args.provider,
        "model": args.model,
        "effort": args.effort,
        "started_at": timestamp(),
        "finished_at": None,
        "result": None,
        "summary": None,
        "checks": [],
        "branch": args.branch,
        "reference": None,
        "blocker": None,
    }
    body = f"# {args.ticket} Handoff {sequence:03d}\n\n"
    body += f"[Read the ticket](../../tickets/{args.ticket}.md)"
    if previous is not None:
        body += f"\n\n[Read the previous handoff]({previous:03d}.md)"
    if args.note:
        body += f"\n\n## Assignment Notes\n\n{args.note}"
    body += list_section("Additional Attachments", args.attach)
    path = attempt_path(root, args.ticket, sequence)
    write_record(path, data, body)
    print(f"Started {path.relative_to(root)}")


def finish_attempt(root, args):
    ticket, _ = load_ticket(root, args.ticket)
    attempts = load_attempts(root, args.ticket)
    if ticket.get("merge") or not attempts:
        raise WorkflowError(f"Ticket {args.ticket} has no active attempt.")
    attempt, body = attempts[-1]
    if attempt["attempt"] != args.attempt or attempt["result"] is not None:
        raise WorkflowError(f"Attempt {args.attempt} is not the active attempt for {args.ticket}.")
    if args.result == "PASS" and (not args.check or not args.reference):
        raise WorkflowError("PASS requires a recorded check and a PR or commit reference.")
    if args.result == "BLOCKED" and not args.blocker:
        raise WorkflowError("BLOCKED requires a description of the blocker.")
    if args.result != "BLOCKED" and args.blocker:
        raise WorkflowError("Use a blocker description with the BLOCKED result.")
    attempt.update(
        finished_at=timestamp(), result=args.result, summary=args.summary,
        checks=args.check, reference=args.reference, blocker=args.blocker,
        branch=args.branch or attempt.get("branch"),
    )
    body += f"\n\n## Result\n\n**{args.result}**\n\n{args.summary}"
    body += list_section("Checks Run", args.check)
    body += list_section("Branch", [attempt["branch"]] if attempt["branch"] else [])
    body += list_section("PR or Commit", [args.reference] if args.reference else [])
    body += list_section("Blocker", [args.blocker] if args.blocker else [])
    body += list_section("Evidence", args.evidence)
    body += list_section("Next Step", [args.next_step] if args.next_step else [])
    path = attempt_path(root, args.ticket, args.attempt)
    write_record(path, attempt, body)
    print(f"Recorded {args.result} in {path.relative_to(root)}")


def request_changes(root, args):
    ticket, _ = load_ticket(root, args.ticket)
    attempts = load_attempts(root, args.ticket)
    if ticket.get("merge") or not attempts:
        raise WorkflowError(f"Ticket {args.ticket} is not awaiting review.")
    attempt, body = attempts[-1]
    if attempt["attempt"] != args.attempt or attempt["result"] != "PASS" or attempt.get("review"):
        raise WorkflowError(f"Attempt {args.attempt} is not awaiting review for {args.ticket}.")
    attempt["review"] = {"decision": "changes_requested", "notes": args.notes, "recorded_at": timestamp()}
    body += f"\n\n## Review — Changes Requested\n\n{args.notes}"
    path = attempt_path(root, args.ticket, args.attempt)
    write_record(path, attempt, body)
    print(f"Recorded review feedback in {path.relative_to(root)}")


def mark_done(root, args):
    ticket, body = load_ticket(root, args.ticket)
    if ticket.get("merge"):
        raise WorkflowError(f"Ticket {args.ticket} is already done.")
    attempts = load_attempts(root, args.ticket)
    tickets = {identifier: item[0] for identifier, item in ticket_records(root).items()}
    if ticket_state(ticket, attempts, tickets) != "In Review":
        raise WorkflowError(f"Ticket {args.ticket} needs a passing attempt before it can be marked done.")
    ticket["merge"] = {
        "reference": args.merge_ref,
        "attempt": attempts[-1][0]["attempt"],
        "recorded_at": timestamp(),
    }
    body += f"\n\n## Merge\n\n{args.merge_ref}"
    write_record(ticket_path(root, args.ticket), ticket, body)
    print(f"Marked {args.ticket} done.")


def monitor_attempt(root, args):
    if not args.argv:
        raise WorkflowError("Provide a headless worker command after --.")
    path = attempt_path(root, args.ticket, args.attempt)
    runtime = runtime_path(path)

    def save(state):
        atomic_write(runtime, json.dumps(state, indent=2) + "\n")

    with write_lock(root):
        ticket, _ = load_ticket(root, args.ticket)
        attempts = load_attempts(root, args.ticket)
        latest = attempts[-1][0] if attempts else None
        if ticket.get("merge") or not latest or latest["attempt"] != args.attempt or latest["result"] is not None:
            raise WorkflowError(f"Attempt {args.attempt} is not the active attempt for {args.ticket}.")
        if runtime.exists():
            raise WorkflowError(f"Attempt {args.attempt} already has a monitor record. Use a new attempt to rerun.")
        state = new_runtime()
        save(state)
    return monitor_command(args.argv, state, save)


def html_text(value):
    return escape(str(value))


def render_ticket(root, ticket, body, attempts, tickets):
    identifier = html_text(ticket["id"])
    state = ticket_state(ticket, attempts, tickets)
    waiting = pending_dependencies(ticket, tickets)
    history = []
    for attempt, handoff_body in reversed(attempts):
        sequence = f"{attempt['attempt']:03d}"
        result = html_text(attempt["result"] or "Active attempt")
        if attempt.get("review"):
            result += " · Changes requested"
        worker = html_text(attempt["worker"])
        summary = f"<p>{html_text(attempt['summary'])}</p>" if attempt.get("summary") else ""
        model = " / ".join(attempt.get(key) or "" for key in ("provider", "model", "effort")).strip(" /")
        model_html = f"<p>{html_text(model)}</p>" if model else ""
        try:
            runtime = read_runtime(attempt_path(root, ticket["id"], attempt["attempt"]))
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
            f"<details class='handoff' data-detail='{identifier}-attempt-{sequence}'>"
            f"<summary>Attempt {sequence} · {worker} · {result}</summary>"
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
    records = ticket_records(root)
    tickets = {identifier: pair[0] for identifier, pair in records.items()}
    groups = {state: [] for state in STATES}
    for identifier, (ticket, body) in records.items():
        state, card = render_ticket(root, ticket, body, load_attempts(root, identifier), tickets)
        groups[state].append(card)

    columns = []
    for state, cards in groups.items():
        slug = state.lower().replace(" ", "-")
        content = "".join(cards) if cards else ""
        columns.append(
            f"<section class='column {slug}'><h2>{state} <span>{len(cards)}</span></h2>{content}</section>"
        )
    empty = "" if tickets else "No tickets yet. Create a ticket to add it to the board."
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


def init_project(project):
    project = project.resolve()
    if not project.is_dir():
        raise WorkflowError(f"Project directory does not exist: {project}")
    destination = project / ".workflow"
    if destination.exists() or destination.is_symlink():
        raise WorkflowError(f"{destination} already exists. The existing workflow was left intact.")
    with tempfile.TemporaryDirectory(prefix=".workflow-init-", dir=project) as staging:
        prepared = Path(staging) / ".workflow"
        prepared.mkdir()
        for filename in INSTALL_FILES:
            shutil.copy2(ROOT / filename, prepared / filename)
        for folder in ("tickets", "handoffs"):
            (prepared / folder).mkdir()
        atomic_write(prepared / "board.html", render_board(prepared))
        try:
            destination.mkdir()
        except FileExistsError as error:
            raise WorkflowError(f"{destination} already exists. The existing workflow was left intact.") from error
        try:
            prepared.replace(destination)
        except OSError:
            try:
                destination.rmdir()
            except OSError:
                pass
            raise
    print(f"Initialized {destination}")


def update_project(project):
    destination = project.resolve() / ".workflow"
    if destination.is_symlink() or not (destination / "workflow.py").is_file():
        raise WorkflowError(f"No installed workflow found in {destination}. Run init first.")
    if destination == ROOT:
        raise WorkflowError("Run update from a newer checkout or use install.sh --update.")

    with write_lock(destination):
        changes = []
        for name in INSTALL_FILES:
            source = ROOT / name
            target = destination / name
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise WorkflowError(f"Cannot update a managed file at {target}. Expected a regular file.")
            existed = target.exists()
            if (
                not existed
                or source.read_bytes() != target.read_bytes()
                or (source.stat().st_mode & 0o111) != (target.stat().st_mode & 0o111)
            ):
                changes.append((name, existed))
        if not changes:
            print(f"Workflow is already up to date in {destination}")
            return

        backups = destination / "backups"
        if backups.is_symlink():
            raise WorkflowError(f"Expected a local backup directory at {backups}.")
        backups.mkdir(exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix="update-", dir=backups))
        with tempfile.TemporaryDirectory(prefix=".update-", dir=destination) as staging:
            prepared = Path(staging)
            for name, existed in changes:
                shutil.copy2(ROOT / name, prepared / name)
                if existed:
                    shutil.copy2(destination / name, backup / name)

            installed = []
            try:
                for name, existed in changes:
                    installed.append((name, existed))
                    (prepared / name).replace(destination / name)
            except (OSError, KeyboardInterrupt):
                for name, existed in reversed(installed):
                    target = destination / name
                    if existed:
                        shutil.copy2(backup / name, prepared / name)
                        (prepared / name).replace(target)
                    else:
                        target.unlink(missing_ok=True)
                raise
    print(f"Updated {destination}")
    print(f"Previous tool files were saved in {backup}")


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


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("Use non-empty text.")
    return value.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Directory containing ticket and handoff files.")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="Install a clean workflow into an existing project.")
    init.add_argument("project", type=Path, nargs="?", default=Path.cwd())

    update = commands.add_parser("update", help="Update an installed workflow from this checkout.")
    update.add_argument("project", type=Path, nargs="?", default=Path.cwd())

    new = commands.add_parser("new", help="Create a ticket.")
    new.add_argument("ticket")
    new.add_argument("--title", required=True, type=nonempty)
    new.add_argument("--description", required=True, type=nonempty)
    new.add_argument("--acceptance", action="append", required=True, type=nonempty)
    new.add_argument("--check", action="append", default=[], type=nonempty)
    new.add_argument("--depends-on", action="append", default=[])
    new.add_argument("--allowed-file", action="append", default=[], type=nonempty)
    new.add_argument("--attach", action="append", default=[], type=nonempty)
    new.add_argument("--spec", type=nonempty)

    start = commands.add_parser("start", help="Record an assignment and create its handoff.")
    start.add_argument("ticket")
    start.add_argument("--worker", required=True, type=nonempty)
    for option in ("provider", "model", "effort", "branch", "note"):
        start.add_argument(f"--{option}", type=nonempty)
    start.add_argument("--attach", action="append", default=[], type=nonempty)

    monitor = commands.add_parser("monitor", help="Run and monitor one headless worker command.")
    monitor.add_argument("ticket")
    monitor.add_argument("attempt", type=int)
    monitor.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- COMMAND")

    finish = commands.add_parser("finish", help="Record the result of a worker attempt.")
    finish.add_argument("ticket")
    finish.add_argument("--attempt", type=int, required=True)
    finish.add_argument("--result", choices=RESULT_STATES, required=True)
    finish.add_argument("--summary", required=True, type=nonempty)
    for option in ("branch", "reference", "blocker", "next-step"):
        finish.add_argument(f"--{option}", type=nonempty)
    finish.add_argument("--check", action="append", default=[], type=nonempty)
    finish.add_argument("--evidence", action="append", default=[], type=nonempty)

    review = commands.add_parser("request-changes", help="Record review feedback and reopen the ticket for work.")
    review.add_argument("ticket")
    review.add_argument("--attempt", type=int, required=True)
    review.add_argument("--notes", required=True, type=nonempty)

    done = commands.add_parser("done", help="Record that a reviewed ticket has been merged.")
    done.add_argument("ticket")
    done.add_argument("--merge-ref", required=True, type=nonempty)

    board = commands.add_parser("board", help="Export a standalone HTML board.")
    board.add_argument("--output", type=Path, help="Destination. Defaults to board.html under the workflow root.")
    serve = commands.add_parser("serve", help="Serve the board on localhost.")
    serve.add_argument("--port", type=int, choices=range(0, 65536), metavar="PORT", default=8765)

    args = parser.parse_args()
    root = args.root.resolve()
    actions = {
        "new": create_ticket, "start": start_attempt, "finish": finish_attempt,
        "request-changes": request_changes, "done": mark_done,
    }
    try:
        if args.command in actions:
            ticket_id(args.ticket)
            with write_lock(root):
                actions[args.command](root, args)
        elif args.command == "init":
            init_project(args.project)
        elif args.command == "update":
            update_project(args.project)
        elif args.command == "monitor":
            ticket_id(args.ticket)
            return monitor_attempt(root, args)
        elif args.command == "board":
            path = args.output or root / "board.html"
            atomic_write(path, render_board(root))
            print(f"Board written to {path}")
        else:
            serve_board(root, args.port)
    except (OSError, WorkflowError, KeyError, TypeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
