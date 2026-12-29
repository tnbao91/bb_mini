"""Observe local worker processes and summarize health without querying models."""

from datetime import datetime
import json
import os
import re
import signal
import subprocess
import sys
from time import monotonic, sleep, time
from uuid import uuid4

from bb_mini.store import atomic_write
from bb_mini.workers.audit import record_launch

HEARTBEAT_SECONDS = 5
STALE_SECONDS = 30
QUIET_SECONDS = 180
LONG_SECONDS = 1800
STOP_GRACE_SECONDS = 10
MAX_EVENT_BYTES = 1024 * 1024
RATE_CODES = {"rate_limit", "rate_limit_error", "rate_limit_exceeded", "rate_limited", "usage_limit_reached",
              "insufficient_quota", "quota_exhausted", "resource_exhausted", "too_many_requests"}
# Applied only to provider error messages. Wording comes from the Codex and Antigravity CLIs.
RATE_MESSAGE = re.compile(
    r"^(?:error:\s*)?(?:rate limit(?: exceeded| reached| hit)\b|usage limit reached\b"
    r"|you(?:['\u2019]ve| have) (?:hit|reached) (?:your|the) (?:usage|rate|quota) limit\b"
    r"|you hit your spend cap\b|(?:you['\u2019]re|your workspace is) out of credits\b"
    r"|quota exceeded\b|(?:(?:individual|third-party|model) )?quota reached\b"
    r"|exceeded retry limit, last status: 429\b"
    r"|resource_exhausted\b|(?:http(?: status)?\s+)?429\b|too many requests\b)"
    r"|\berror 429\b|\bstatus: resource_exhausted\b|\bresource_exhausted \(code 429\)",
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
        "monitor_pid": os.getpid(),
        "monitor_start_marker": process_start_marker(os.getpid()),
        "started_at": now,
        "last_heartbeat_at": now,
        "last_output_at": None,
        "issue": None,
        "exit_code": None,
        "finished_at": None,
    }


def process_start_marker(pid):
    """Return the OS-reported process start marker, or None if unavailable."""
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
                                text=True, timeout=3, check=False)
        return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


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
               for key in ("type", "code", "status", "status_code", "statusCode", "error_code", "api_error_status")):
            return True
        return rate_limited(value.get("message")) or rate_limited(value.get("error"))
    return isinstance(value, str) and bool(RATE_MESSAGE.search(value.strip()))


def decode_worker_event(line):
    # agy prints `AGY_ERROR: {...}` on stderr.
    prefix = b"AGY_ERROR"
    marked_error = line.startswith((prefix + b":", prefix + b" "))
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


def read_files(process, streams, command_state, publish, recorder, check_stop, times=None):
    """Tail regular files owned by the worker; they survive a monitor crash."""
    next_publish = monotonic() + HEARTBEAT_SECONDS
    finished_at = None
    pending = {name: b"" for name in streams}
    discarded = {name: False for name in streams}
    lines = dict.fromkeys(streams, 0)

    def consume(name, data, end):
        event, marked_error = decode_worker_event(data.strip())
        if event is None:
            return
        issue = worker_event(event, marked_error)
        if issue:
            command_state["issue"] = None if issue == "clear" else issue
        if recorder is not None:
            if name == "stdout":
                recorder.observe(event, stdout_range=(end - len(data), end))
            if issue and issue != "clear":
                recorder.log("Worker reported an issue", issue)

    while True:
        check_stop()
        changed = False
        for name, (source, sink) in streams.items():
            chunk = source.read(65536)
            if not chunk:
                continue
            changed = True
            if sink is not None:
                try:
                    sink.write(chunk)
                    sink.flush()
                except BrokenPipeError:
                    streams[name] = (source, None)
            command_state["last_output_at"] = time()
            end = source.tell() - len(chunk)
            for part in chunk.splitlines(keepends=True):
                end += len(part)
                complete = part.endswith(b"\n")
                if complete:
                    lines[name] += 1
                    if times is not None and name == "stdout":
                        times.write(f"{lines[name]} {command_state['last_output_at']:.3f}\n")
                if not discarded[name]:
                    if len(pending[name]) + len(part) <= MAX_EVENT_BYTES:
                        pending[name] += part
                    else:
                        pending[name] = b""
                        discarded[name] = True
                        command_state["telemetry_truncated"] = True
                if complete:
                    if not discarded[name]:
                        consume(name, pending[name], end)
                    pending[name] = b""
                    discarded[name] = False
            command_state[name + "_read_offset"] = source.tell() - len(pending[name])
        if monotonic() >= next_publish or (recorder is not None and len(recorder.events) >= 64):
            publish()
            next_publish = monotonic() + HEARTBEAT_SECONDS
        if process.poll() is not None:
            finished_at = monotonic() if finished_at is None else finished_at
        if finished_at is not None and (not changed or monotonic() - finished_at >= 1):
            if changed:
                command_state["telemetry_truncated"] = True
            for name in streams:
                if times is not None and name == "stdout" and (pending[name] or discarded[name]):
                    times.write(f"{lines[name] + 1} {command_state['last_output_at']:.3f}\n")
                if pending[name] and not discarded[name]:
                    consume(name, pending[name], streams[name][0].tell())
                    command_state[name + "_read_offset"] = streams[name][0].tell()
                if discarded[name]:
                    command_state["telemetry_truncated"] = True
            return
        if not changed:
            sleep(min(0.1, max(0, next_publish - monotonic())))


def monitor_command(argv, state, save, *, lock_fd, recorder=None, env=None, handoff=None, cwd=None):
    """Run one caller-selected headless command and return its shell exit status.

    Standard input is closed because Codex and Claude Code read it until EOF,
    so an inherited open pipe would keep the worker from ever starting its turn.
    """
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
        directory = handoff.parents[2] / ".telemetry" / "streams" / handoff.parent.name / handoff.stem
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        stdout_path, stderr_path = (directory / f"{name}.log" for name in ("stdout", "stderr"))
        stdout_fd = os.open(stdout_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        try:
            stderr_fd = os.open(stderr_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        except BaseException:
            os.close(stdout_fd)
            raise
        record_launch(directory, argv, cwd or os.getcwd(), os.environ if env is None else env, state["started_at"])
        times_fd = os.open(directory / "stdout.times", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(times_fd, "w", encoding="ascii", buffering=1) as times, os.fdopen(stdout_fd, "wb") as out, os.fdopen(stderr_fd, "wb") as err, \
             stdout_path.open("rb") as out_reader, stderr_path.open("rb") as err_reader, \
             subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True,
                              pass_fds=(lock_fd,), env=env, cwd=cwd) as process:
            state.update(worker_pid=process.pid, stream_stdout=str(stdout_path), stream_stderr=str(stderr_path),
                         worker_start_marker=process_start_marker(process.pid),
                         stdout_read_offset=0, stderr_read_offset=0)
            if interrupted_by is not None:
                forward_signal(interrupted_by, None)
            state["phase"] = "running"
            publish()
            read_files(process, {"stdout": (out_reader, sys.stdout.buffer), "stderr": (err_reader, sys.stderr.buffer)},
                       state, publish, recorder, check_stop, times)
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
    "failed": ("Worker exited with an error", "Examine the output. Then record the result."),
    "launch_failed": ("Worker could not start", "Examine the worker command."),
    "interrupted": ("Interrupted", "Examine the session. Then record the result."),
    "rate_limited": ("Rate limit reported", "Wait until the provider is available. Then try again."),
    "waiting": ("Waiting for input", "Find what the session needs before you continue."),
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
