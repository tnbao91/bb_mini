"""Observe local worker processes and summarize health without querying models."""

from datetime import datetime
import json
import os
import re
from selectors import DefaultSelector, EVENT_READ
import signal
import subprocess
import sys
from time import monotonic, time
from uuid import uuid4

from workflow_store import atomic_write

HEARTBEAT_SECONDS = 5
STALE_SECONDS = 30
QUIET_SECONDS = 180
LONG_SECONDS = 1800
STOP_GRACE_SECONDS = 10
MAX_EVENT_BYTES = 1024 * 1024
RATE_CODES = {"rate_limit_error", "rate_limit_exceeded", "rate_limited", "usage_limit_reached",
              "insufficient_quota", "quota_exhausted", "resource_exhausted", "too_many_requests"}
RATE_MESSAGE = re.compile(
    r"^(?:error:\s*)?(?:rate limit(?: exceeded| reached| hit)\b|usage limit reached\b"
    r"|you(?:'ve| have) (?:hit|reached) (?:your|the) (?:usage|rate|quota) limit\b"
    r"|resource_exhausted\b|(?:http(?: status)?\s+)?429\b|too many requests\b)",
    re.IGNORECASE,
)


def runtime_path(handoff):
    return handoff.with_suffix(".runtime.json")


def read_runtime(handoff):
    try:
        data = json.loads(runtime_path(handoff).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError("Worker runtime must be a JSON object.")
    return data


def new_runtime():
    now = time()
    return {
        "phase": "starting",
        "monitor_id": uuid4().hex,
        "started_at": now,
        "last_heartbeat_at": now,
        "last_output_at": None,
        "issue": None,
        "exit_code": None,
        "finished_at": None,
    }


def worktree_setup_failed(runtime):
    return runtime and runtime.get("phase") == "launch_failed" and runtime.get("worktree_error")


def monitor_active(runtime, *, now=None):
    if not runtime or runtime.get("phase") not in ("starting", "running"):
        return False
    heartbeat = runtime.get("last_heartbeat_at")
    now = time() if now is None else now
    return type(heartbeat) in (int, float) and 0 <= now - heartbeat < STALE_SECONDS


def stop_request_path(handoff):
    return handoff.with_suffix(".stop.runtime.json")


def stop_requested(handoff, monitor_id):
    if not monitor_id:
        return False
    try:
        return stop_request_path(handoff).read_text(encoding="utf-8").strip() == monitor_id
    except (OSError, UnicodeError):
        return False


def request_monitor_stop(handoff, monitor_id):
    runtime = read_runtime(handoff)
    if not monitor_id or not monitor_active(runtime) or runtime.get("monitor_id") != monitor_id:
        return False
    atomic_write(stop_request_path(handoff), monitor_id + "\n", mode=0o600)
    return True


def rate_limited(value):
    if isinstance(value, dict):
        if any(str(value.get(key, "")).lower() in RATE_CODES | {"429"}
               for key in ("type", "code", "status", "status_code", "statusCode")):
            return True
        return rate_limited(value.get("message")) or rate_limited(value.get("error"))
    return isinstance(value, str) and bool(RATE_MESSAGE.match(value.strip()))


def decode_worker_event(line):
    prefix = b"AGY_ERROR "
    marked_error = line.startswith(prefix)
    if marked_error:
        line = line[len(prefix):].lstrip(b": ")
    if not line.startswith(b"{"):
        return None, marked_error
    try:
        event = json.loads(line)
    except (ValueError, UnicodeError):
        return None, marked_error
    return (event if isinstance(event, dict) else None), marked_error


def worker_event(event, marked_error):
    """Read provider metadata only. Tool and assistant text is not diagnostic evidence."""

    if event.get("event") == "result":
        event = event.get("result")
        if not isinstance(event, dict):
            return None
    event_type = event.get("type")
    status = event.get("status")
    if event_type == "rate_limit_event":
        info = event.get("rate_limit_info")
        if isinstance(info, dict):
            rate_status = info.get("status")
            if rate_status == "rejected":
                return "rate_limited"
            if rate_status in ("allowed", "allowed_warning"):
                return "clear"
    if status in ("CANCELED", "INTERRUPTED") and "conversation_id" in event:
        return "interrupted"
    if status == "WAITING" and "conversation_id" in event:
        return "waiting"
    if status == "SUCCESS" and "conversation_id" in event:
        return "clear"
    if event_type == "turn.completed" or (event_type == "result" and event.get("is_error") is False):
        return "clear"
    if event_type == "assistant" and rate_limited({"code": event.get("error")}):
        return "rate_limited"
    if (marked_error or event_type in ("error", "turn.failed")
            or (status == "ERROR" and "conversation_id" in event)
            or (event_type == "result" and event.get("is_error") is True)):
        errors = event.get("errors")
        if rate_limited(event) or (
            isinstance(errors, list) and any(rate_limited(detail) for detail in errors)
        ):
            return "rate_limited"
    return None


def read_output(process, command_state, publish, recorder, check_stop):
    with DefaultSelector() as selector:
        selector.register(process.stdout, EVENT_READ, sys.stdout.buffer)
        selector.register(process.stderr, EVENT_READ, sys.stderr.buffer)
        pending = {process.stdout: b"", process.stderr: b""}
        finished_at = None
        next_publish = monotonic() + HEARTBEAT_SECONDS
        while selector.get_map() or process.poll() is None:
            check_stop()
            if process.poll() is not None:
                # A detached child may keep a pipe open after the monitored process exits.
                finished_at = monotonic() if finished_at is None else finished_at
                if monotonic() - finished_at >= 1:
                    break
            dirty = False
            for key, _ in selector.select(timeout=0.25):
                chunk = os.read(key.fd, 65536)
                if chunk:
                    if key.data is not None:
                        try:
                            key.data.write(chunk)
                            key.data.flush()
                        except BrokenPipeError:
                            selector.modify(key.fileobj, EVENT_READ, None)
                    command_state["last_output_at"] = time()
                    lines = chunk.split(b"\n")
                else:
                    selector.unregister(key.fileobj)
                    lines = [b"", b""]
                stream = key.fileobj
                for part in lines[:-1]:
                    previous = pending[stream]
                    if previous is not None and len(previous) + len(part) <= MAX_EVENT_BYTES:
                        event, marked_error = decode_worker_event((previous + part).strip())
                        if event is not None:
                            issue = worker_event(event, marked_error)
                            if issue:
                                command_state["issue"] = None if issue == "clear" else issue
                                dirty = True
                            if recorder is not None:
                                if stream is process.stdout:
                                    recorder.observe(event)
                                if issue and issue != "clear":
                                    recorder.log("Worker reported an issue", issue)
                    elif recorder is not None and recorder.cli and stream is process.stdout:
                        command_state["telemetry_truncated"] = True
                    pending[stream] = b""
                previous = pending[stream]
                tail = lines[-1]
                pending[stream] = (
                    previous + tail
                    if previous is not None and len(previous) + len(tail) <= MAX_EVENT_BYTES
                    else None
                )
                if pending[stream] is None and recorder is not None and recorder.cli and stream is process.stdout:
                    command_state["telemetry_truncated"] = True
            if dirty or monotonic() >= next_publish or (recorder is not None and len(recorder.events) >= 64):
                publish()
                next_publish = monotonic() + HEARTBEAT_SECONDS


def monitor_command(argv, state, save, *, lock_fd, recorder=None, env=None, handoff=None, cwd=None):
    """Run one caller-selected headless command and return its shell exit status."""
    def publish():
        state["last_heartbeat_at"] = time()
        save(state)

    process = None
    interrupted_by = None
    stop_deadline = None

    def forward_signal(signum, _frame):
        nonlocal interrupted_by
        interrupted_by = signum
        state["interrupt_requested"] = True
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signum)
            except ProcessLookupError:
                pass

    def check_stop():
        nonlocal stop_deadline
        if handoff is None or process.poll() is not None:
            return
        if stop_deadline is None:
            if not stop_requested(handoff, state["monitor_id"]):
                return
            forward_signal(signal.SIGTERM, None)
            stop_deadline = monotonic() + STOP_GRACE_SECONDS
            state["stop_source"] = "board"
            if recorder is not None:
                recorder.log("Worker stop requested", "Board")
            publish()
        elif monotonic() >= stop_deadline:
            forward_signal(signal.SIGKILL, None)
            stop_deadline = float("inf")

    previous_handlers = {
        signum: signal.signal(signum, forward_signal) for signum in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        with subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            pass_fds=(lock_fd,), env=env, cwd=cwd,
        ) as process:
            if interrupted_by is not None:
                forward_signal(interrupted_by, None)
            state["phase"] = "running"
            publish()
            read_output(process, state, publish, recorder, check_stop)
            status = process.wait()
    except OSError:
        if process is None:
            state.update(phase="launch_failed", finished_at=time())
            publish()
        raise
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)

    issue = state["issue"]
    if status < 0 or status in (130, 143) or interrupted_by is not None or issue == "interrupted":
        phase = "interrupted"
    elif issue == "rate_limited":
        phase = "rate_limited"
    elif issue == "waiting":
        phase = issue
    else:
        phase = "failed" if status else "exited"
    state.update(phase=phase, exit_code=status, finished_at=time())
    publish()
    return 128 - status if status < 0 else status


TERMINAL_HEALTH = {
    "exited": ("Worker exited", "Waiting for the handoff result."),
    "failed": ("Worker exited with an error", "Review the output before recording the handoff."),
    "launch_failed": ("Worker could not start", "Check the worker command."),
    "interrupted": ("Interrupted", "Review the session and record the handoff."),
    "rate_limited": ("Rate limit reported", "Check provider availability before retrying."),
    "waiting": ("Waiting for input", "Review what the session needs before continuing."),
}


def health_notices(attempt, runtime, *, now=None):
    now = time() if now is None else now
    if runtime and runtime.get("phase") in TERMINAL_HEALTH:
        if runtime.get("worktree_error"):
            return [("Worker worktree issue", runtime["worktree_error"])]
        if runtime["phase"] == "exited" and attempt.get("result") is not None:
            return []
        return [TERMINAL_HEALTH[runtime["phase"]]]
    if attempt.get("result") is not None:
        return []

    notices = []
    if runtime is None:
        notices.append(("Not monitored", "This assignment has no worker monitor."))
    else:
        heartbeat = runtime["last_heartbeat_at"]
        activity = runtime.get("last_output_at") or runtime["started_at"]
        issue = runtime.get("issue")
        if now - heartbeat >= STALE_SECONDS:
            notices.append(("Monitor offline", "No heartbeat for 30 seconds. Worker state is unknown."))
        elif runtime.get("interrupt_requested"):
            notices.append(("Interrupt requested", "Waiting for the worker to exit."))
        elif now - activity >= QUIET_SECONDS:
            notices.append(("Worker may be stalled", "No CLI output for 3 minutes. The worker may still be active."))
        if issue in TERMINAL_HEALTH:
            notices.append(TERMINAL_HEALTH[issue])

    started = runtime["started_at"] if runtime else datetime.fromisoformat(attempt["started_at"]).timestamp()
    if now - started >= LONG_SECONDS:
        notices.append(("Long-running session", "The session has been active for at least 30 minutes."))
    return notices
