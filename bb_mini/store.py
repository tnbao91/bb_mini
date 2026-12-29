"""Persist workflow records and derive ticket status from them."""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TICKET_ID = re.compile(r"[A-Z][A-Z0-9]*-[1-9][0-9]*")
HANDOFF_FILE = re.compile(r"H-([1-9][0-9]*)\.md")
STATES = ("Ready", "In Progress", "In Review", "Needs Work", "Blocked", "Done")
RESULT_STATES = {"PASS": "In Review", "FAIL": "Needs Work", "BLOCKED": "Blocked"}


class WorkflowError(Exception):
    """An invalid workflow operation or record."""


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ticket_id(value):
    if not TICKET_ID.fullmatch(value):
        raise WorkflowError(f"Invalid ticket ID {value!r}. Use T-1 format with no leading zeros.")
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


def atomic_write(path, content, *, mode=0o644, durable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as output:
            temporary = Path(output.name)
            output.write(content)
            if durable:
                output.flush()
                os.fsync(output.fileno())
        if path.exists():
            temporary.chmod(path.stat().st_mode & 0o777)
        else:
            temporary.chmod(mode)
        temporary.replace(path)
        if durable:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_record(path, data, body):
    metadata = json.dumps(data, ensure_ascii=False, separators=(", ", ": "))
    atomic_write(path, f"---\n{metadata}\n---\n{body.strip()}\n")


@contextmanager
def write_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".bb.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def monitor_lock(root, identifier, *, blocking=False, busy=None):
    directory = root / ".monitor-locks"
    ignore = directory / ".gitignore"
    if not ignore.exists():
        atomic_write(ignore, "*\n")
    with (directory / f"{identifier}.lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise WorkflowError(busy or f"Ticket {identifier} still has a worker monitor or process running.") from error
        yield lock.fileno()


def ticket_path(root, identifier):
    return root / "tickets" / f"{ticket_id(identifier)}.md"


def attempt_path(root, identifier, sequence):
    return root / "handoffs" / ticket_id(identifier) / f"H-{sequence}.md"


def load_ticket(root, identifier):
    path = ticket_path(root, identifier)
    if not path.is_file():
        raise WorkflowError(f"Ticket {identifier} does not exist.")
    ticket, body = read_record(path)
    if ticket.get("id") != identifier or not isinstance(ticket.get("title"), str):
        raise WorkflowError(f"Ticket ID or title is invalid in {path}.")
    merge = ticket.get("merge")
    if merge is not None and (not isinstance(merge, dict) or not isinstance(merge.get("reference"), str)):
        raise WorkflowError(f"Invalid merge metadata in {path}.")
    cancelled = ticket.get("cancelled")
    if cancelled is not None and (not isinstance(cancelled, dict) or not isinstance(cancelled.get("reason"), str)):
        raise WorkflowError(f"Invalid cancellation in {path}.")
    dependencies = ticket.get("dependencies", [])
    if not isinstance(dependencies, list) or any(
        not isinstance(item, str) or not TICKET_ID.fullmatch(item) for item in dependencies
    ):
        raise WorkflowError(f"Invalid dependencies in {path}.")
    base = ticket.get("starts_from")
    if base is not None and (not isinstance(base, str) or not TICKET_ID.fullmatch(base) or base == identifier):
        raise WorkflowError(f"Invalid starts_from in {path}.")
    return ticket, body


def load_attempts(root, identifier):
    attempts = []
    for path in (root / "handoffs" / identifier).glob("*.md"):
        match = HANDOFF_FILE.fullmatch(path.name)
        if not match:
            continue
        attempt, body = read_record(path)
        if (
            attempt.get("ticket_id") != identifier
            or type(attempt.get("attempt")) is not int
            or attempt["attempt"] != int(match[1])
            or "result" not in attempt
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


def passed_attempt(attempts):
    """The latest attempt if it passed and nobody asked for changes."""
    latest = attempts[-1][0] if attempts else None
    return latest if latest and latest["result"] == "PASS" and not latest.get("review") else None


def pending_start(ticket, tickets, attempts):
    """The ticket this one starts from, while that one has neither passed nor merged, or was cancelled."""
    base = ticket.get("starts_from")
    source = tickets.get(base, {})
    if not base or source.get("merge"):
        return None
    return base if source.get("cancelled") or not passed_attempt(attempts.get(base)) else None


def ticket_state(ticket, attempts, tickets, all_attempts=None):
    if ticket.get("merge") or ticket.get("cancelled"):
        return "Done"
    latest = attempts[-1][0] if attempts else None
    if latest and latest["result"] is None:
        return "In Progress"
    if pending_dependencies(ticket, tickets):
        return "Blocked"
    if passed_attempt(attempts):
        return "In Review"
    if all_attempts is not None and pending_start(ticket, tickets, all_attempts):
        return "Blocked"
    if latest:
        if latest.get("review"):
            return "Needs Work"
        return RESULT_STATES[latest["result"]]
    return "Ready"


def ticket_sort_key(path):
    prefix, number = path.stem.rsplit("-", 1)
    return prefix, int(number)


def ticket_paths(root):
    files = (path for path in (root / "tickets").glob("*.md") if TICKET_ID.fullmatch(path.stem))
    return sorted(files, key=ticket_sort_key)


def load_project_records(root):
    records, attempts, skipped = {}, {}, []
    for path in ticket_paths(root):
        identifier = path.stem
        try:
            records[identifier] = load_ticket(root, identifier)
            attempts[identifier] = load_attempts(root, identifier)
        except (OSError, WorkflowError):
            skipped.append(identifier)
    return records, attempts, skipped


def ticket_label(ticket, field):
    value = ticket.get(field)
    value = value.strip().casefold() if isinstance(value, str) and value.strip() else "unclassified"
    if field == "difficulty":
        return {"small": "easy", "normal": "medium", "large": "hard"}.get(value, value)
    return value
