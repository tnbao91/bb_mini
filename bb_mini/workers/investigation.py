"""Analyze captured worker activity without guessing at unobserved work."""

from dataclasses import dataclass, field
import json
from pathlib import PurePosixPath
import re

from bb_mini.workers.telemetry import agy_exit_code, claude_usage, codex_turn_ended, mapping, normalized_usage


LONG_SECONDS = 30


@dataclass
class Activity:
    label: str
    start: int | None = None
    end: int | None = None
    started_at: float | None = None
    ended_at: float | None = None
    duration: float | None = None
    timing: str = ""
    command: str = ""
    target: str = ""
    outcome: str = ""
    failure: str = ""
    usage: dict = field(default_factory=dict)
    paths: tuple = ()
    turn: int | None = None


def seconds(value):
    return value if type(value) in (float, int) and 0 <= value < 10**12 else None


def command_input(payload):
    for key in ("command", "CommandLine"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def tool_target(payload):
    for key in ("file_path", "TargetFile", "Path", "path", "query"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def failure_output(value):
    if not isinstance(value, (str, list, dict)) or not value:
        return ""
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)


def analyze_trace(trace, run, allowed_files=None, workspace=None):
    activities, active, session_usage = [], {}, []
    observed = []
    turn = None
    turn_phase = None
    events = trace.get("events", [])
    for index, entry in enumerate(events):
        when = seconds(entry.get("received_at"))
        if when is not None:
            observed.append((when, index))
        event = mapping(entry.get("event"))
        kind = event.get("type") or event.get("event")
        if kind == "turn.started":
            turn = Activity("Codex turn", start=index, started_at=when)
            activities.append(turn)
            turn_phase = "running"
        elif codex_turn_ended(kind, turn_phase):
            if turn is None:
                turn = Activity("Codex turn")
                activities.append(turn)
            finish(turn, index, when)
            turn.outcome = "failed" if kind == "turn.failed" else "completed"
            turn.usage = normalized_usage(mapping(event.get("usage")), "codex")
            turn = None
            turn_phase = "done"
        elif kind in ("item.started", "item.completed"):
            read_codex_item(event, index, when, activities, active, turn)
        elif kind in ("assistant", "user"):
            read_claude_tools(event, index, when, activities, active)
        elif kind == "step_update":
            read_agy_step(event, index, when, activities, active)
        elif kind == "result":
            agy = event.get("event") == "result"
            result = mapping(event.get("result")) if agy else event
            usage = normalized_usage(mapping(result.get("usage")), "agy") if agy else claude_usage(result)
            session_usage.append((index, usage))

    activities.sort(key=lambda item: item.start if item.start is not None else item.end)
    start = seconds(run.get("started"))
    end = seconds(run.get("finished"))
    if end is None:
        end = seconds(run.get("observed_until"))
    elapsed = end - start if start is not None and end is not None and end >= start else None
    intervals = sorted((item.started_at, item.ended_at) for item in activities
                       if item.label != "Codex turn" and item.started_at is not None and item.ended_at is not None
                       and item.ended_at >= item.started_at)
    covered = None
    if elapsed is not None:
        # Overlapping observed calls count once toward elapsed wall time.
        covered, cursor = 0, start
        for first, last in intervals:
            first, last = max(first, start), min(last, end)
            if last > max(cursor, first):
                covered += last - max(cursor, first)
                cursor = last
    through = end if end is not None else max((when for when, _ in observed), default=None)
    flags = investigate(activities, observed, trace.get("git"), allowed_files, workspace, through)
    if observed:
        first, first_ref = observed[0]
        last, last_ref = observed[-1]
        for gap, ref in ((first - start if start is not None else 0, first_ref),
                         (end - last if end is not None else 0, last_ref)):
            if gap >= LONG_SECONDS:
                flags.append((f"No captured events for {gap:.1f}s at an attempt boundary", (ref,)))
    return activities, session_usage, elapsed, covered, flags


def open_activity(activities, active, key, index, when, **details):
    if key is not None and key in active:
        return
    activity = Activity(start=index, started_at=when, **details)
    activities.append(activity)
    if key is not None:
        active[key] = activity


def close_activity(activities, active, key, index, when, **details):
    activity = active.get(key) if key is not None else None
    if activity is None:
        activity = Activity(**details)
        activities.append(activity)
        if key is not None:
            active[key] = activity
    elif activity.end is not None:
        return None
    else:
        activity.command = details.get("command") or activity.command
        activity.target = details.get("target") or activity.target
    finish(activity, index, when)
    return activity


def finish(activity, index, when, duration=None):
    activity.end, activity.ended_at = index, when
    if duration is not None:
        activity.duration, activity.timing = duration, "provider duration"
    elif activity.started_at is not None and when is not None and when >= activity.started_at:
        activity.duration, activity.timing = when - activity.started_at, "between received events"


def read_codex_item(event, index, when, activities, active, turn):
    item = mapping(event.get("item"))
    category = item.get("type")
    if category not in ("command_execution", "mcp_tool_call", "dynamic_tool_call", "collab_tool_call", "web_search", "file_change"):
        return
    identity = item.get("id")
    key = ("codex", turn.start if turn else None, identity) if isinstance(identity, str) else None
    label = item.get("tool") or {"command_execution": "Command", "file_change": "File changes"}.get(category, category)
    details = {"label": str(label), "command": command_input(item), "target": tool_target(item),
               "turn": turn.start if turn else None}
    if event.get("type") == "item.started":
        open_activity(activities, active, key, index, when, **details)
        return
    activity = close_activity(activities, active, key, index, when, **details)
    if activity is None:
        return
    if (duration := seconds(item.get("duration_seconds"))) is not None:
        finish(activity, index, when, duration)
    code = item.get("exit_code")
    activity.outcome = f"exit {code}" if type(code) is int else str(item.get("status") or "")
    if type(code) is int and code != 0:
        output = failure_output(item.get("aggregated_output") or item.get("output"))
        if output:
            activity.failure = f"{code}: {output}"
    changes = item.get("changes")
    if category == "file_change" and isinstance(changes, list) and item.get("status") not in ("failed", "declined"):
        activity.paths = tuple(mapping(change).get("path") for change in changes)
        activity.target = ", ".join(path for path in activity.paths[:3] if isinstance(path, str))


def read_claude_tools(event, index, when, activities, active):
    blocks = mapping(event.get("message")).get("content")
    if not isinstance(blocks, list):
        return
    for block in blocks:
        block = mapping(block)
        if event.get("type") == "assistant" and block.get("type") == "tool_use":
            identity = block.get("id")
            key = ("claude", identity) if isinstance(identity, str) else None
            payload = mapping(block.get("input"))
            open_activity(activities, active, key, index, when, label=str(block.get("name") or "Tool"),
                          command=command_input(payload), target=tool_target(payload))
        elif event.get("type") == "user" and block.get("type") == "tool_result":
            identity = block.get("tool_use_id")
            key = ("claude", identity) if isinstance(identity, str) else None
            activity = close_activity(activities, active, key, index, when, label="Tool result")
            if activity is None:
                continue
            activity.outcome = "error reported" if block.get("is_error") is True else "result received"
            if block.get("is_error") is True:
                activity.failure = failure_output(block.get("content"))


def read_agy_step(event, index, when, activities, active):
    step = mapping(event.get("step_update"))
    if step.get("step_type") != "tool":
        return
    tool = mapping(step.get("tool_info"))
    identity = next((step[name] for name in ("step_index", "step_id", "id") if step.get(name) is not None), None)
    key = ("agy", identity) if isinstance(identity, (str, int)) else None
    payload = mapping(tool.get("parameters"))
    details = {"label": str(step.get("tool_name") or tool.get("name") or "Tool"),
               "command": command_input(payload), "target": tool_target(payload)}
    state = step.get("state")
    if state in ("ACTIVE", "RUNNING", "STARTED") and key is not None:
        open_activity(activities, active, key, index, when, **details)
    elif state in ("DONE", "FAILED", "ERROR", "CANCELED"):
        activity = close_activity(activities, active, key, index, when, **details)
        if activity is None:
            return
        if (duration := seconds(step.get("duration_seconds"))) is not None:
            finish(activity, index, when, duration)
        activity.outcome = state.lower()
        activity.failure = failure_output(tool.get("error") or step.get("error"))
        code = agy_exit_code(tool)
        if code is not None:
            activity.outcome = f"exit {code}"
            if code != 0 and not activity.failure:
                activity.failure = failure_output(tool.get("output"))


def relative_path(value, workspace=None):
    if not isinstance(value, str) or not value or "[redacted]" in value or any(ord(ch) < 32 for ch in value):
        return None
    path = PurePosixPath(value)
    if path.is_absolute() and workspace:
        try:
            path = path.relative_to(workspace)
        except ValueError:
            return None
    return path.as_posix() if path.parts and not path.is_absolute() and ".." not in path.parts else None


def allowed_paths(body):
    section = re.search(r"^## Allowed Files[ \t]*\n(.*?)(?=^#{1,2} |\Z)", body, re.MULTILINE | re.DOTALL)
    if not section:
        return []
    paths = []
    for line in section[1].splitlines():
        if not line.strip():
            continue
        if not line.startswith("- "):
            return []
        value = line[2:].strip().strip("`")
        path = relative_path(value)
        if not path or any(char in value for char in "*?[]"):
            return []
        paths.append(path + "/" if value.endswith("/") else path)
    return paths


def investigate(activities, observed, git, allowed_files, workspace, through):
    flags, seen_failures, paths = [], {}, {}
    for item in activities:
        ref = item.end if item.end is not None else item.start
        if item.label != "Codex turn":
            if item.duration is not None and item.duration >= LONG_SECONDS:
                flags.append((f"Long operation · {item.duration:.1f}s · {item.label}", (ref,)))
            elif item.end is None and through is not None and item.started_at is not None:
                age = through - item.started_at
                if age >= LONG_SECONDS:
                    flags.append((f"No finish event after {age:.1f}s · {item.label}", (item.start,)))
        if item.command and item.failure and "[redacted]" not in item.command + item.failure:
            key = item.command, item.failure
            if key in seen_failures:
                flags.append(("Repeated command with the same reported failure", (seen_failures[key], ref)))
            seen_failures[key] = ref
        for value in item.paths:
            if path := relative_path(value, workspace):
                paths[path] = ref
    changed_paths = mapping(git).get("changed_paths")
    for value in changed_paths if isinstance(changed_paths, list) else ():
        if path := relative_path(value):
            paths.setdefault(path, "git")
    if isinstance(allowed_files, list) and allowed_files and all(isinstance(value, str) for value in allowed_files):
        for path, ref in sorted(paths.items()):
            if not any(path == base.rstrip("/") or (base.endswith("/") and path.startswith(base))
                       for base in allowed_files):
                flags.append((f"Change outside Allowed Files · {path}", (ref,)))
    for (start, first), (end, last) in zip(observed, observed[1:]):
        if end - start >= LONG_SECONDS:
            flags.append((f"No captured events for {end - start:.1f}s", (first, last)))
    return flags
