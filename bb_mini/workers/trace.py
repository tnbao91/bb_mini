"""Persist bounded, redacted worker events and Git evidence for local review."""

import json
import os
import re
import subprocess
import tempfile
from time import time

from bb_mini.store import atomic_write

MAX_TRACE_BYTES = 4 * 1024 * 1024
MAX_EVENT_BYTES = 32 * 1024
MAX_GIT_BYTES = 512 * 1024
SECRET_NAMES = (r"(?:password|passwd|passphrase|secret|token|authorization|credentials?|cookie"
                r"|api[_-]?key|access[_-]?key(?:[_-]?id)?|private[_-]?key|secret[_-]?key)")
SECRET_KEY = re.compile(rf"(?i)(?:^|[_\-. ]){SECRET_NAMES}$")
CAMEL_CASE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
SECRET_VALUE = re.compile(
    rf"(?i)(?P<name>{SECRET_NAMES}(?:\\?[\"'])?\s*[:=](?!=)\s*)"
    r"(?:(?P<quote>\\?[\"'])[^\n]*?(?P=quote)|\\?[\"']?(?:(?:bearer|basic|digest|token)\s+)?[^\s'\",;]+)"
)
SECRET_FLAG = re.compile(rf"(?i)(--[a-z0-9-]{{0,40}}{SECRET_NAMES}\s+)(?!-)[^\s'\",;]+")
URL_PASSWORD = re.compile(r"(://[^\s/:@]{0,256}:)[^\s/@]{1,512}(?=@)")
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----.*?(?:-----END [A-Z ]{0,40}PRIVATE KEY-----|\Z)", re.S)
TOKEN_VALUE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,}|glpat-[A-Za-z0-9_-]{12,}"
    r"|npm_[A-Za-z0-9]{20,}|xox[abeprs]-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+|(?i:Bearer)\s+[A-Za-z0-9._~+/=-]{8,})"
)


def redact_text(value):
    value = PRIVATE_KEY.sub("[redacted]", value)
    value = SECRET_VALUE.sub(lambda match: f"{match['name']}{match['quote'] or ''}[redacted]{match['quote'] or ''}", value)
    value = SECRET_FLAG.sub(r"\1[redacted]", value)
    return TOKEN_VALUE.sub("[redacted]", URL_PASSWORD.sub(r"\1[redacted]", value))


def redact(value, key=""):
    if key.lower() in {"thinking", "reasoning", "reasoning_content", "thinking_delta"}:
        return "[omitted]"
    if SECRET_KEY.search(CAMEL_CASE.sub("_", key)):
        return "[redacted]"
    if isinstance(value, dict):
        # Reasoning is not part of the user-facing trace.
        if value.get("type") in ("reasoning", "thinking", "redacted_thinking", "thinking_delta"):
            return {"type": value["type"], "content": "[omitted]"}
        return {k: redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def trace_dir(root, ticket, attempt):
    return root / ".telemetry" / "traces" / ticket / f"H-{attempt}"


def read_trace(root, ticket, attempt):
    directory = trace_dir(root, ticket, attempt)
    if not directory.is_dir():
        return None
    try:
        events = []
        malformed = False
        try:
            with (directory / "events.jsonl").open(encoding="utf-8") as source:
                for line in source:
                    try:
                        entry = json.loads(line)
                        if not isinstance(entry, dict) or not isinstance(entry.get("event", {}), dict):
                            raise ValueError
                        events.append(entry)
                    except ValueError:
                        malformed = True
        except FileNotFoundError:
            malformed = True
        try:
            status = json.loads((directory / "status.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            status = {"running": True}
        if not isinstance(status, dict):
            status = {"error": True}
        if malformed:
            status["error"] = True
        try:
            git = json.loads((directory / "git.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            git = None
        try:
            recovery = json.loads((directory / "recovery.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            recovery = None
        try:
            follow = json.loads((directory / "follow.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            follow = None
        if git is not None and (not isinstance(git, dict) or not isinstance(git.get("sections"), dict)):
            status["error"] = True
            git = None
        return {"events": events, "status": status, "git": git, "recovery": recovery, "follow": follow}
    except (OSError, ValueError, TypeError):
        return {"events": [], "status": {"error": True}, "git": None}


def recover_trace(root, ticket, attempt):
    """Rebuild a bounded trace snapshot without relaunching or signalling a worker."""
    from bb_mini.workers.monitor import monitor_active, read_runtime
    from bb_mini.store import WorkflowError, attempt_path, monitor_lock

    if type(attempt) is not int or attempt < 1:
        raise WorkflowError("Use a positive attempt number.")
    handoff = attempt_path(root, ticket, attempt)
    with monitor_lock(root, f"recover-{ticket}-{attempt}"):
        runtime = read_runtime(handoff)
        if not runtime or runtime.get("phase") not in ("starting", "running") or monitor_active(runtime):
            raise WorkflowError("Recovery requires an offline monitor with a saved running attempt.")
        source = root / ".telemetry" / "streams" / ticket / f"H-{attempt}" / "stdout.log"
        stderr = source.with_name("stderr.log")
        if source.is_symlink() or not source.is_file():
            raise WorkflowError("No recoverable stdout stream exists for this attempt.")
        size = source.stat().st_size
        with source.open("rb") as stream:
            data = stream.read(min(size, MAX_TRACE_BYTES))
        stderr_size = stderr.stat().st_size if stderr.is_file() and not stderr.is_symlink() else None
        stderr_data = b""
        if stderr_size is not None:
            with stderr.open("rb") as stream:
                stderr_data = stream.read(min(stderr_size, 256 * 1024))
        last_newline = data.rfind(b"\n")
        complete = data[:last_newline + 1] if last_newline >= 0 else b""
        events, invalid, truncated, offset, gaps = [], 0, 0, 0, []
        for line in complete.splitlines(keepends=True):
            start, offset = offset, offset + len(line)
            try:
                value = json.loads(line)
            except (ValueError, UnicodeError):
                invalid += 1
                if len(gaps) < 100:
                    gaps.append({"start": start, "end": offset, "reason": "unparsed line; bytes remain in raw stream"})
                continue
            if isinstance(value, dict):
                if value.get("type") == "stream_event":
                    continue
                value = redact(value)
                encoded = json.dumps(value, ensure_ascii=False)
                if len(encoded.encode("utf-8")) > MAX_EVENT_BYTES:
                    value = {"type": value.get("type") or value.get("event"), "truncated": True}
                    truncated += 1
                    if len(gaps) < 100:
                        gaps.append({"start": start, "end": offset, "reason": "event detail truncated in replay"})
                events.append(value)
            else:
                invalid += 1
                if len(gaps) < 100:
                    gaps.append({"start": start, "end": offset, "reason": "non-object JSON; bytes remain in raw stream"})
        directory = trace_dir(root, ticket, attempt)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        now = time()
        try:
            previous = json.loads((directory / "recovery.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = {}
        first_detected = previous.get("detected_at") if isinstance(previous, dict) and previous.get("monitor_id") == runtime.get("monitor_id") else None
        result = {"detected_at": first_detected if type(first_detected) in (int, float) else now,
                  "updated_at": now, "monitor_id": runtime.get("monitor_id"),
                  "monitor_pid": runtime.get("monitor_pid"), "monitor_start_marker": runtime.get("monitor_start_marker"),
                  "last_heartbeat_at": runtime.get("last_heartbeat_at"),
                  "previous_stdout_offset": runtime.get("stdout_read_offset"), "source_size": size,
                  "recovered_to": len(complete), "unread_bytes": size - len(complete),
                  "previous_stderr_offset": runtime.get("stderr_read_offset"),
                  "stderr_size": stderr_size, "stderr_recovered_to": len(stderr_data),
                  "stderr_text": redact(stderr_data.decode("utf-8", "replace")),
                  "unparsed_lines": invalid, "truncated_events": truncated,
                  "uncertain_ranges": gaps, "ranges_omitted": max(0, invalid + truncated - len(gaps)),
                  "worker_status": "unknown", "exit_code": None,
                  "events": events,
                  "limitation": "Worker status and any output not present in the saved streams are unknown."}
        atomic_write(directory / "recovery.json", json.dumps(result, ensure_ascii=False) + "\n", mode=0o600)
        return result


def follow_recovery(root, ticket, attempt):
    """Follow saved output without claiming ownership or exit status of the worker."""
    from time import sleep
    from bb_mini.workers.monitor import process_start_marker, read_runtime
    from bb_mini.store import WorkflowError, monitor_lock, attempt_path

    directory = trace_dir(root, ticket, attempt)
    with monitor_lock(root, f"recover-follow-{ticket}-{attempt}"):
        runtime = read_runtime(attempt_path(root, ticket, attempt)) or {}
        pid, marker = runtime.get("worker_pid"), runtime.get("worker_start_marker")
        started, previous = time(), None
        state_path = directory / "follow.json"
        while True:
            try:
                source = root / ".telemetry" / "streams" / ticket / f"H-{attempt}" / "stdout.log"
                stderr = source.with_name("stderr.log")
                size = (source.stat().st_size, stderr.stat().st_size if stderr.is_file() and not stderr.is_symlink() else None)
                if size != previous:
                    recover_trace(root, ticket, attempt)
                    previous = size
                status = "following"
                if type(pid) is int and isinstance(marker, str) and marker:
                    current = process_start_marker(pid)
                    if current and current != marker:
                        status = "worker_identity_changed"
                    elif current is None:
                        try:
                            os.kill(pid, 0)
                        except ProcessLookupError:
                            status = "worker_not_observed"
                        except PermissionError:
                            pass
                atomic_write(state_path, json.dumps({"monitor_pid": os.getpid(), "started_at": started,
                             "heartbeat_at": time(), "phase": status,
                             "worker_status": "unknown", "exit_code": None}) + "\n", mode=0o600)
                if status != "following":
                    recover_trace(root, ticket, attempt)
                    return
                sleep(2)
            except (OSError, ValueError, WorkflowError) as error:
                atomic_write(state_path, json.dumps({"monitor_pid": os.getpid(), "started_at": started,
                             "heartbeat_at": time(), "phase": "failed", "error": str(error),
                             "worker_status": "unknown"}) + "\n", mode=0o600)
                raise


class Trace:
    def __init__(self, root, handoff, cli):
        self.directory = trace_dir(root, handoff["ticket_id"], handoff["attempt"])
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.directory / "events.jsonl"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.output = os.fdopen(fd, "w", encoding="utf-8")
        self.bytes = 0
        self.sequence = 0
        self.truncated = False
        self.cli = cli
        self.terminal = False

    def observe(self, event, *, stdout_range=None):
        kind = event.get("type") or event.get("event")
        if kind == "stream_event":
            return  # Text fragments repeat the complete message that follows. The raw log keeps them.
        if self.cli == "codex" and kind == "turn.started":
            self.terminal = False
        if (self.cli == "codex" and kind in ("turn.completed", "turn.failed")) or (
            self.cli in ("claude", "agy") and kind == "result"
        ):
            self.terminal = True
        self.sequence += 1
        metadata = {"sequence": self.sequence, "received_at": time()}
        if stdout_range is not None:
            metadata["stdout_range"] = stdout_range
        payload = json.dumps({**metadata, "event": redact(event)},
                             ensure_ascii=False, separators=(",", ":")) + "\n"
        encoded = payload.encode("utf-8")
        if len(encoded) > MAX_EVENT_BYTES:
            payload = json.dumps({**metadata,
                                  "event_type": kind, "truncated": True,
                                  "preview": payload[:8192]}, ensure_ascii=False) + "\n"
            encoded = payload.encode("utf-8")
            self.truncated = True
        if self.bytes + len(encoded) > MAX_TRACE_BYTES:
            self.truncated = True
            return
        self.output.write(payload)
        self.output.flush()
        self.bytes += len(encoded)

    def close(self, state):
        self.output.close()
        atomic_write(self.directory / "status.json", json.dumps({
            "event_count": self.sequence, "truncated": self.truncated or bool(state.get("telemetry_truncated")),
            "terminal_seen": self.terminal, "telemetry_error": bool(state.get("telemetry_error")),
            "cli": self.cli,
        }, indent=2) + "\n", mode=0o600)


def git_capture(worktree, env, *args):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            result = subprocess.run(["git", "-C", str(worktree), *args], env=env, stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=err, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            return {"error": str(error)}
        out.seek(0)
        content = out.read(MAX_GIT_BYTES + 1)
        err.seek(0)
        error = err.read(4096).decode("utf-8", "replace")
    return {"text": redact(content[:MAX_GIT_BYTES].decode("utf-8", "replace")),
            "truncated": len(content) > MAX_GIT_BYTES, "exit_code": result.returncode,
            **({"error": redact(error)} if result.returncode else {})}


def snapshot(trace, worktree, env, base):
    captures = {
        "status": git_capture(worktree, env, "status", "--short", "--untracked-files=all"),
        "committed": git_capture(worktree, env, "diff", "--no-ext-diff", "--no-color", base, "HEAD", "--"),
        "staged": git_capture(worktree, env, "diff", "--no-ext-diff", "--no-color", "--cached", "--"),
        "unstaged": git_capture(worktree, env, "diff", "--no-ext-diff", "--no-color", "--"),
        "untracked": git_capture(worktree, env, "ls-files", "--others", "--exclude-standard", "-z"),
    }
    names = captures["untracked"].get("text", "").split("\0")[:-1]
    paths = git_capture(worktree, env, "diff", "--name-only", "--no-renames", "-z", base, "--")
    changed = paths.get("text", "").split("\0")[:-1]
    staged = git_capture(worktree, env, "diff", "--name-only", "--no-renames", "-z", "--cached", base, "--")
    changed.extend(staged.get("text", "").split("\0")[:-1])
    captures["untracked"]["text"] = "\n".join(name for name in names if name)
    files, total = [], 0
    for name in (name for name in names if name):
        if len(files) >= 100 or total >= MAX_GIT_BYTES:
            files.append({"path": "[remaining files omitted]", "truncated": True})
            break
        path = worktree / name
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(worktree.resolve()) or not path.is_file():
                files.append({"path": name, "note": "not a regular in-worktree file"})
                continue
            with path.open("rb") as source:
                content = source.read(min(16384, MAX_GIT_BYTES - total) + 1)
            if b"\0" in content:
                files.append({"path": name, "note": "binary contents omitted"})
                continue
            total += min(len(content), 16384)
            files.append({"path": name, "text": redact(content[:16384].decode("utf-8", "replace")),
                          "truncated": len(content) > 16384})
        except OSError as error:
            files.append({"path": name, "error": str(error)})
    atomic_write(trace.directory / "git.json", json.dumps({"base": base, "captured_at": time(),
                 "sections": captures, "untracked_files": files, "changed_paths": sorted(set(changed + names) - {""}),
                 "paths_partial": any(part.get("truncated") or part.get("error") for part in (paths, staged, captures["untracked"]))},
                 ensure_ascii=False, indent=2) + "\n", mode=0o600)
