"""Collect everything a worker CLI recorded about an attempt and rebuild an auditable account of it.

Raw files stay unmodified under `.telemetry/streams`. Every row of the audit names the file and
line it came from, and the manifest holds a SHA-256 of each file taken when the worker ended.
"""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from time import time

from bb_mini import __version__
from bb_mini.store import atomic_write
from bb_mini.workers.telemetry import (
    PROVIDERS, TOKEN_KEYS, agy_exit_code, amount, claude_usage, count, mapping, normalized_usage, split_model,
)
from bb_mini.workers.trace import redact, trace_dir

SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}")
AGY_CHILD = re.compile(r'"conversationId":\s*"([^"]+)"')
AGY_TIMES = re.compile(r"Created At: (\S+)\s+Completed At: (\S+)")
CLAUDE_EXIT = re.compile(r"(?:Error: )?Exit code (\d{1,5})\b")
USAGE_KEYS = (*TOKEN_KEYS, "reasoning_tokens")


def stream_dir(root, ticket, attempt):
    return root / ".telemetry" / "streams" / ticket / f"H-{attempt}"


def record_launch(directory, argv, cwd, env, started):
    """Keep the exact command. The prompt can hold secrets, so this stays with the raw logs."""
    executable = shutil.which(argv[0], path=env.get("PATH")) or argv[0]
    atomic_write(directory / "launch.json", json.dumps({
        "argv": argv, "executable": os.path.realpath(executable), "cwd": str(cwd), "started_at": started,
        "bb_mini_version": __version__,
        "session_homes": {name: env[name] for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR") if env.get(name)},
    }, ensure_ascii=False, indent=2) + "\n", mode=0o600)


def read_json(path):
    try:
        return mapping(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def json_lines(path):
    """Yield (line number, object) for each JSON object in a possibly incomplete log."""
    try:
        with path.open("rb") as source:
            for number, line in enumerate(source, 1):
                if not line.lstrip().startswith(b"{"):
                    continue
                try:
                    value = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(value, dict):
                    yield number, value
    except OSError:
        return


def timestamp(value):
    if type(value) in (int, float):
        return value
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def session_ids(stdout):
    found = []
    for _, event in json_lines(stdout):
        for value in (event.get("thread_id"), event.get("session_id"), event.get("conversation_id"),
                      mapping(event.get("step_update")).get("conversation_id")):
            if isinstance(value, str) and SESSION_ID.fullmatch(value) and value not in found:
                found.append(value)
    return found


def codex_children(home, parents, since):
    """Find rollouts of subagents by their own metadata; only files changed during the run are opened."""
    for path in sorted((home / "sessions").glob("*/*/*/rollout-*.jsonl")):
        try:
            if path.stat().st_mtime < since:
                continue
        except OSError:
            continue
        meta = next((mapping(event.get("payload")) for _, event in json_lines(path) if event.get("type") == "session_meta"), {})
        spawn = mapping(mapping(mapping(meta.get("source")).get("subagent")).get("thread_spawn"))
        if meta.get("id") not in parents and (meta.get("session_id") in parents or spawn.get("parent_thread_id") in parents):
            yield path


def agy_transcripts(identifiers):
    """Follow each conversation to the subagent conversations it started."""
    pending, seen = list(identifiers), set()
    while pending:
        identifier = pending.pop(0)
        if identifier in seen:
            continue
        seen.add(identifier)
        path = Path.home() / ".gemini/antigravity-cli/brain" / identifier / ".system_generated/logs/transcript_full.jsonl"
        yield path
        for _, event in json_lines(path):
            content = event.get("content")
            if event.get("type") == "GENERIC" and isinstance(content, str) and "Created the following subagent" in content:
                pending += [value for value in AGY_CHILD.findall(content) if SESSION_ID.fullmatch(value)]


def session_files(cli, identifiers, homes, since):
    """Locate the log each CLI keeps for exactly the sessions this worker reported."""
    files = []
    for identifier in identifiers:
        if cli == "codex":
            home = Path(homes.get("CODEX_HOME") or Path.home() / ".codex")
            files += home.glob(f"sessions/*/*/*/rollout-*{identifier}.jsonl")
            files += home.glob(f"archived_sessions/rollout-*{identifier}.jsonl")
        elif cli == "claude":
            home = Path(homes.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            files += home.glob(f"projects/*/{identifier}.jsonl")
            files += home.glob(f"projects/*/{identifier}/subagents/**/*.jsonl")
    if cli == "codex" and identifiers:
        files += codex_children(Path(homes.get("CODEX_HOME") or Path.home() / ".codex"), set(identifiers), since)
    if cli == "agy":
        files += agy_transcripts(identifiers)
    return [path for path in dict.fromkeys(files) if path.is_file() and not path.is_symlink()]


def cli_version(executable):
    path = shutil.which(executable)
    if path is None:
        return None
    try:
        # Run it in an empty directory, so a wrapper that ignores --version cannot touch the project.
        with tempfile.TemporaryDirectory(prefix="bb-version-") as directory:
            result = subprocess.run([os.path.abspath(path), "--version"], cwd=directory, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    match = re.match(r"(?:\S+ )?v?(\d+\.\d+\.\d+\S*)", result.stdout)
    return match[1] if match else None


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            value.update(chunk)
    return value.hexdigest()


def raw_files(directory):
    return [path for path in sorted(directory.rglob("*"))
            if path.is_file() and not path.is_symlink() and path != directory / "manifest.json"]


def collect(root, ticket, attempt, cli):
    """Copy the CLI's own session logs next to the raw streams and fingerprint every file."""
    directory = stream_dir(root, ticket, attempt)
    launch = read_json(directory / "launch.json")
    previous = read_json(directory / "manifest.json")
    sources = dict(mapping(previous.get("session_sources")))
    started = timestamp(launch.get("started_at")) or 0
    files = session_files(cli, session_ids(directory / "stdout.log"), mapping(launch.get("session_homes")), started)
    if files:
        (directory / "session").mkdir(mode=0o700, exist_ok=True)
    for path in files:
        name = path.name if cli != "agy" else f"{path.parents[2].name}.jsonl"
        target = directory / "session" / name
        if target.exists():
            continue  # Never replace evidence that was already collected.
        temporary = target.with_name(f".{name}.partial")
        shutil.copyfile(path, temporary)
        temporary.chmod(0o600)
        temporary.replace(target)
        sources[f"session/{name}"] = str(path)
    version = previous.get("cli_version")
    if version is None and cli == "agy" and launch.get("executable"):
        version = cli_version(launch["executable"])  # The other CLIs write their version to their logs.
    # Keep earlier fingerprints, so collecting again cannot hide a changed file.
    known = mapping(previous.get("files"))
    atomic_write(directory / "manifest.json", json.dumps({
        "collected_at": time(), "cli": cli, "cli_version": version, "session_sources": sources,
        "files": {**{path.relative_to(directory).as_posix(): {"bytes": path.stat().st_size, "sha256": digest(path)}
                     for path in raw_files(directory) if path.relative_to(directory).as_posix() not in known}, **known},
    }, ensure_ascii=False, indent=2) + "\n", mode=0o600)


def usage_row(raw, cli, reasoning):
    usage = normalized_usage(mapping(raw), cli)
    reasoning = count(reasoning)
    return {**usage, **({"reasoning_tokens": reasoning} if reasoning is not None else {})}


def tool_row(ref, name, arguments, **values):
    return {"name": name, "input": arguments, "start": None, "end": None, "seconds": None, "exit_code": None,
            "failed": None, "output_bytes": None, "agent": None, "ref": ref, **values}


def size(value):
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return len(text.encode("utf-8", "replace"))


class Audit:
    def __init__(self):
        self.requests, self.tools, self.limits, self.compactions = [], [], [], []
        self.models, self.efforts = set(), set()
        self.steps = {}
        self.denials, self.retries, self.hooks = [], [], []
        self.version = self.window = self.reported = self.api_seconds = self.first_token = self.settings = self.reported_ref = None

    def configure(self, cli, model, effort):
        model, slug_effort = split_model(cli, model if isinstance(model, str) and model != "<synthetic>" else None)
        if model:
            self.models.add(model)
        if isinstance(effort or slug_effort, str):
            self.efforts.add(effort or slug_effort)
        return model

    def limit(self, at, name, used, resets, ref):
        row = {"window": name, "used_percent": used, "resets_at": resets}
        if amount(used) is not None and all({key: old[key] for key in row} != row for old in self.limits):
            self.limits.append({**row, "at": at, "ref": ref})

    def codex_session(self, name, events):
        agent = None
        for number, event in events:
            ref, at = f"{name}:{number}", timestamp(event.get("timestamp"))
            data = mapping(event.get("payload"))
            kind = data.get("type") or event.get("type")
            if event.get("type") == "session_meta":
                self.version = data.get("cli_version") or self.version
                source = mapping(mapping(data.get("source")).get("subagent"))
                agent = (mapping(source.get("thread_spawn")).get("agent_nickname") or data.get("id")) if source else None
            elif event.get("type") == "turn_context":
                self.configure("codex", data.get("model"), data.get("effort"))
                self.settings = {"approval": data.get("approval_policy"), "sandbox": mapping(data.get("sandbox_policy")).get("type")}
            elif event.get("type") == "token_usage_record":
                usage = mapping(data.get("usage"))
                self.requests.append({"at": at, "model": data.get("model"), "agent": agent, "id": data.get("response_id"), "ref": ref,
                                      **usage_row(usage, "codex", usage.get("reasoning_output_tokens"))})
            elif kind == "token_count":
                self.window = count(mapping(data.get("info")).get("model_context_window")) or self.window
                limits = mapping(data.get("rate_limits"))
                for key in ("primary", "secondary"):
                    window = mapping(limits.get(key))
                    minutes = count(window.get("window_minutes"))
                    self.limit(at, (f"{minutes // 1440}-day" if minutes % 1440 == 0 else f"{minutes // 60}-hour") if minutes else key, window.get("used_percent"), window.get("resets_at"), ref)
            elif kind == "task_complete" and agent is None:
                self.first_token = amount(data.get("time_to_first_token_ms"))
            elif event.get("type") == "compacted":
                self.compactions.append({"at": at, "ref": ref})
            elif kind == "item_completed":
                item = mapping(data.get("item"))
                if item.get("type") in (None, "UserMessage", "AgentMessage", "Reasoning", "Plan", "ContextCompaction"):
                    continue
                start, end = count(data.get("started_at_ms")), count(data.get("completed_at_ms"))
                output = item.get("aggregated_output")
                arguments = item.get("command") or {
                    key: value for key, value in item.items()
                    if key not in ("type", "id", "status", "aggregated_output", "stdout", "stderr", "result", "duration", "success")}
                if isinstance(arguments, list):
                    arguments = arguments[-1] if arguments else ""
                timed = start is not None and end is not None
                if item.get("status") == "declined":
                    self.denials.append({"tool": item["type"], "input": arguments, "ref": ref})
                self.tools.append(tool_row(
                    ref, item["type"], arguments, agent=agent, output_bytes=size(output if output is not None else item.get("result")),
                    start=start / 1000 if timed else None, end=end / 1000 if timed else at, seconds=(end - start) / 1000 if timed else None,
                    exit_code=count(item.get("exit_code")), failed=item.get("status") in ("failed", "declined") or bool(count(item.get("exit_code")))))

    def codex_stream(self, events, session):
        open_items = {}
        for number, at, event in events:
            ref, item = f"stdout.log:{number}", mapping(event.get("item"))
            if event.get("type") == "turn.completed":
                raw = mapping(event.get("usage"))
                usage = usage_row(raw, "codex", raw.get("reasoning_output_tokens"))
                self.reported = {key: self.reported[key] + value for key, value in usage.items() if key in self.reported} if self.reported else usage
                self.reported_ref = ref
            elif session or item.get("type") in (None, "agent_message", "reasoning", "tool_call", "todo_list", "error"):
                continue  # `tool_call` wraps the command items that follow it.
            elif event.get("type") == "item.started":
                open_items[item.get("id")] = at
            elif event.get("type") == "item.completed":
                start = open_items.pop(item.get("id"), None)
                arguments = item.get("command") or {key: value for key, value in item.items()
                                                    if key not in ("type", "id", "status", "aggregated_output", "result")}
                self.tools.append(tool_row(
                    ref, item["type"], arguments, start=start, end=at, output_bytes=size(item.get("aggregated_output")),
                    seconds=at - start if start is not None and at is not None else None, exit_code=count(item.get("exit_code")),
                    failed=item.get("status") == "failed" or bool(count(item.get("exit_code")))))

    def claude_messages(self, name, events, *, session):
        requests, calls = {}, {}
        for number, received, event in events:
            ref, at = f"{name}:{number}", timestamp(event.get("timestamp")) or received
            message = mapping(event.get("message"))
            agent = event.get("agentId") if event.get("isSidechain") else event.get("parent_tool_use_id")
            if session and event.get("type") == "system" and event.get("subtype") == "compact_boundary":
                self.compactions.append({"at": at, "ref": ref})
            if event.get("type") not in ("assistant", "user"):
                continue
            blocks = message.get("content") if isinstance(message.get("content"), list) else []
            if event["type"] == "assistant":
                self.version = event.get("version") or self.version
                self.configure("claude", message.get("model"), event.get("effort"))
                usage, identifier = mapping(message.get("usage")), message.get("id")
                if usage and identifier and message.get("model") != "<synthetic>":
                    row = usage_row(usage, "claude", mapping(usage.get("output_tokens_details")).get("thinking_tokens"))
                    if not session:
                        row.pop("output_tokens", None)  # The stream prints messages before their output count is final.
                    requests[identifier] = {"at": at, "model": message.get("model"), "agent": agent,
                                            "id": event.get("requestId") or event.get("request_id") or identifier, "ref": ref, **row}
            for block in map(mapping, blocks):
                if block.get("type") == "tool_use" and block.get("id") not in calls:
                    calls[block.get("id")] = tool_row(ref, block.get("name"), block.get("input"), start=at, agent=agent)
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                    call, content = calls[block["tool_use_id"]], block.get("content")
                    if isinstance(content, list):
                        content = "\n".join(str(mapping(part).get("text") or "") for part in content)
                    match = CLAUDE_EXIT.match(content) if isinstance(content, str) and block.get("is_error") else None
                    timed = at is not None and call["start"] is not None
                    call.update(end=at, seconds=at - call["start"] if timed else None, failed=bool(block.get("is_error")),
                                output_bytes=size(content), result_ref=ref,
                                exit_code=int(match[1]) if match else (0 if call["name"] == "Bash" and not block.get("is_error") else None))
        self.requests += requests.values()
        self.tools += calls.values()

    def claude_stream(self, events, session):
        hook_starts = {}
        for number, at, event in events:
            ref = f"stdout.log:{number}"
            if event.get("type") == "result":
                usage = claude_usage(event)
                models = [mapping(value) for value in mapping(event.get("modelUsage")).values()]
                thinking = [count(model.get("thinkingTokens")) for model in models]
                if thinking and None not in thinking:
                    usage["reasoning_tokens"] = sum(thinking)
                self.reported, self.reported_ref = usage, ref
                self.window = max((count(model.get("contextWindow")) or 0 for model in models), default=0) or self.window
                self.api_seconds = amount(event.get("duration_api_ms"))
                self.denials = [{"tool": mapping(item).get("tool_name"), "input": mapping(item).get("tool_input"), "ref": ref}
                                for item in event.get("permission_denials") or []]
            elif event.get("type") == "stream_event" and self.first_token is None:
                self.first_token = amount(event.get("ttft_ms"))
            elif event.get("type") == "system" and event.get("subtype") == "hook_started":
                hook_starts[event.get("hook_id")] = timestamp(event.get("written_at")) or at
            elif event.get("type") == "system" and event.get("subtype") == "hook_response":
                start, end = hook_starts.get(event.get("hook_id")), timestamp(event.get("written_at")) or at
                self.hooks.append({"name": event.get("hook_name"), "start": start, "end": end,
                                   "seconds": end - start if None not in (start, end) else None,
                                   "exit_code": count(event.get("exit_code")), "outcome": event.get("outcome"),
                                   "output_bytes": size(event.get("output")), "ref": ref})
            elif event.get("type") == "system" and event.get("subtype") == "api_retry":
                self.retries.append({"at": at, "error": event.get("error"), "attempt": event.get("attempt"), "ref": ref})
            elif event.get("type") == "system" and event.get("subtype") == "compact_boundary" and not session:
                self.compactions.append({"at": at, "ref": ref})
            elif event.get("type") == "system" and event.get("subtype") == "init":
                self.version = event.get("claude_code_version") or self.version
                self.settings = {"approval": event.get("permissionMode"), "sandbox": event.get("sandbox_enabled")}
                self.configure("claude", event.get("model"), None)
            elif event.get("type") == "rate_limit_event":
                info = mapping(event.get("rate_limit_info"))
                for name, window in mapping(info.get("unifiedWindows")).items():
                    used = amount(mapping(window).get("utilization"))
                    self.limit(at, {"five_hour": "5-hour", "seven_day": "7-day"}.get(name, name), None if used is None else round(used * 100, 1), mapping(window).get("resetsAt"), ref)
        if not session:
            self.claude_messages("stdout.log", events, session=False)

    def agy_child(self, name, events):
        """A subagent appears in stdout only as one step, so read its own transcript."""
        agent, calls = Path(name).stem, []
        for number, event in events:
            ref, at = f"{name}:{number}", timestamp(event.get("created_at"))
            if event.get("type") == "PLANNER_RESPONSE":
                model = self.configure("agy", event.get("model"), None)
                if count(event.get("input_tokens")) is not None:
                    self.requests.append({"at": at, "model": model, "agent": agent, "id": event.get("response_id"), "ref": ref,
                                          **usage_row(event, "agy", None)})
                calls = [mapping(call) for call in event.get("tool_calls") or []]
            elif event.get("type") == "GENERIC" and calls:
                call, content = calls.pop(0), event.get("content")
                match = AGY_TIMES.match(content) if isinstance(content, str) else None
                start, end = (timestamp(match[1]), timestamp(match[2])) if match else (at, None)
                code = count(event.get("exit_code"))
                self.tools.append(tool_row(ref, call.get("name"), call.get("args"), agent=agent, start=start, end=end, exit_code=code,
                                           seconds=end - start if None not in (start, end) else None, failed=bool(code), output_bytes=size(content)))

    def agy_session(self, name, events):
        for _, event in events:
            self.steps[event.get("step_index")] = {"at": timestamp(event.get("created_at")), "exit_code": count(event.get("exit_code"))}
            if event.get("type") == "PLANNER_RESPONSE":
                self.configure("agy", event.get("model"), None)

    def agy_stream(self, events):
        starts, ended = {}, set()
        for number, at, event in events:
            ref, step = f"stdout.log:{number}", mapping(event.get("step_update"))
            if event.get("event") == "init":
                init = mapping(event.get("init"))
                self.configure("agy", init.get("model"), None)
                self.settings = {"approval": init.get("permission_mode"), "sandbox": None}
            elif event.get("event") == "result":
                raw = mapping(mapping(event.get("result")).get("usage"))
                self.reported, self.reported_ref = usage_row(raw, "agy", raw.get("thinking_tokens")), ref
            index, state = step.get("step_index"), step.get("state")
            if not step or index in ended:
                continue
            if state != "DONE":
                starts.setdefault(index, at)
                continue
            ended.add(index)
            seconds, logged = amount(step.get("duration_seconds")), self.steps.get(index, {})
            if at is None and logged.get("at") is not None:
                starts[index], at = logged["at"], logged["at"] + (seconds or 0)
            if step.get("step_type") == "checkpoint":
                self.compactions.append({"at": at, "ref": ref})
            if step.get("step_type") in ("tool", "subagent"):
                info = mapping(step.get("tool_info")) or {"parameters": step.get("subagent_info")}
                code, output = agy_exit_code(info), info.get("output")
                code = logged.get("exit_code") if code is None else code
                start = starts.get(index)
                if start is None and at is not None and seconds is not None:
                    start = at - seconds
                self.tools.append(tool_row(
                    ref, step.get("tool_name") or info.get("name"), info.get("parameters"), start=start, end=at, exit_code=code,
                    seconds=seconds if seconds is not None else (at - start if None not in (at, start) else None),
                    failed=bool(code) or bool(info.get("error")), output_bytes=size(output)))
            elif mapping(step.get("usage")):
                raw = step["usage"]
                self.requests.append({"at": at, "model": None, "agent": None, "id": f"step {index}", "ref": ref, "seconds": seconds,
                                      **usage_row(raw, "agy", raw.get("thinking_tokens"))})


def covered_seconds(intervals):
    """Length of the union, so parallel tools are not counted twice."""
    total, last = 0.0, None
    for start, end in sorted(intervals):
        if last is None or start > last:
            total, last = total + end - start, end
        elif end > last:
            total, last = total + end - last, end
    return total


def record_kind(event):
    detail = (event.get("subtype") or mapping(event.get("payload")).get("type") or mapping(event.get("item")).get("type")
              or mapping(event.get("step_update")).get("step_type") or mapping(event.get("attachment")).get("type")
              or mapping(event.get("event")).get("type"))
    return " ".join(str(value) for value in (event.get("type") or event.get("event") or "untyped", detail) if value)


def context_use(requests):
    """Context each agent's session held: a request's input, cache included, is all the model was given."""
    agents = {}
    for row in requests:
        if "input_tokens" in row:
            agents.setdefault(row["agent"], []).append(row)
    return [{
        "agent": agent, "first_tokens": rows[0]["input_tokens"], "peak_tokens": max(row["input_tokens"] for row in rows),
        # The last answer joins the conversation too. Its size is unknown when only the stream was kept.
        "final_tokens": rows[-1]["input_tokens"] + rows[-1]["output_tokens"] if "output_tokens" in rows[-1] else None,
        "ref": rows[-1]["ref"],
    } for agent, rows in sorted(agents.items(), key=lambda item: (item[0] is not None, str(item[0])))]


def stdout_events(directory):
    received = {}
    try:
        for line in (directory / "stdout.times").read_text(encoding="ascii").splitlines():
            number, _, at = line.partition(" ")
            received[int(number)] = float(at)
    except (OSError, ValueError):
        pass
    return [(number, received.get(number), event) for number, event in json_lines(directory / "stdout.log")]


def verify_files(directory, manifest):
    checks = []
    for name, expected in mapping(manifest.get("files")).items():
        path = directory / name
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()):
            state = "missing"
        else:
            state = "verified" if digest(path) == mapping(expected).get("sha256") else "changed"
        checks.append({"file": name, "state": state, **mapping(expected)})
    return checks


def build_audit(root, ticket, attempt, run):
    """Analyze the raw files of one attempt. Returns None when they are gone."""
    directory = stream_dir(root, ticket, attempt)
    if not (directory / "stdout.log").is_file():
        return None
    launch, manifest = read_json(directory / "launch.json"), read_json(directory / "manifest.json")
    cli = run.get("cli") or manifest.get("cli")
    audit, events = Audit(), stdout_events(directory)
    sessions = sorted((directory / "session").glob("*.jsonl"))
    main = session_ids(directory / "stdout.log") if cli == "agy" else []
    for path in sessions:
        name = f"session/{path.name}"
        if cli == "codex":
            audit.codex_session(name, json_lines(path))
        elif cli == "claude":
            audit.claude_messages(name, [(number, None, event) for number, event in json_lines(path)], session=True)
        elif cli == "agy":
            if path.stem in main:
                audit.agy_session(name, json_lines(path))
            else:
                audit.agy_child(name, json_lines(path))
    if cli == "codex":
        audit.codex_stream(events, bool(sessions))
    elif cli == "claude":
        audit.claude_stream(events, bool(sessions))
    elif cli == "agy":
        audit.agy_stream(events)
    records = {}
    for name in ("stdout.log", *(f"session/{path.name}" for path in sessions)):
        for _, event in json_lines(directory / name):
            kinds = records.setdefault(name, {})
            kinds[record_kind(event)] = kinds.get(record_kind(event), 0) + 1
    audit.requests.sort(key=lambda row: row["at"] or 0)
    audit.tools.sort(key=lambda row: row["start"] or row["end"] or 0)

    started, finished = run.get("started"), run.get("finished")
    # Claude Code includes subagents in its final total. Codex and Antigravity report only the main agent.
    covered = [row for row in audit.requests if cli == "claude" or row["agent"] is None]
    summed, total = ({key: sum(row[key] for row in rows) for key in USAGE_KEYS if rows and all(key in row for row in rows)}
                     for rows in (covered, audit.requests))
    reported = {key: value for key, value in (audit.reported or {}).items() if key in USAGE_KEYS}
    shared = [key for key in summed if key in reported]
    elapsed = finished - started if started is not None and finished is not None else None
    intervals = [(row["start"], row["end"]) for row in audit.tools if None not in (row["start"], row["end"])]
    tool_seconds = covered_seconds(intervals) if len(intervals) == len(audit.tools) else None
    first = next((at for _, at, _ in events if at is not None), None)
    missing = [note for absent, note in (
        (cli not in PROVIDERS, "This CLI is not recognized, so only its raw output was kept."),
        (not launch, "Launch command: not recorded by this bb_mini version."),
        (not sessions, "CLI session log: not found. It may be disabled, deleted, or not collected yet."),
        (not audit.requests, "Usage of each model request."),
        (audit.reported is None, "Final usage total: the CLI did not report one."),
        (not any(row["at"] for row in audit.requests), "Time of each model request."),
        (audit.window is None, "Context window size."),
        (not audit.limits, "Account quota use."),
        ("reported_cost_usd" not in (audit.reported or {}), "Cost: the CLI does not report it."),
        (not audit.efforts, "Effort the CLI actually used."),
    ) if absent]
    return {
        "ticket": ticket, "attempt": attempt, "cli": cli, "cli_version": audit.version or manifest.get("cli_version"),
        "bb_mini_version": launch.get("bb_mini_version"), "phase": run.get("phase"), "exit_code": run.get("exit_code"),
        "models": sorted(audit.models), "efforts": sorted(audit.efforts), "settings": audit.settings,
        "command": launch.get("argv"), "cwd": launch.get("cwd"),
        "usage": {"reported": audit.reported, "reported_ref": audit.reported_ref, "sum_of_requests": summed, "total": total,
                  "subagent_requests": sum(row["agent"] is not None for row in audit.requests),
                  "subagents_in_reported": cli == "claude",
                  "matches": all(summed[key] == reported[key] for key in shared) if shared else None,
                  "differences": {key: summed[key] - reported[key] for key in shared if summed[key] != reported[key]}},
        "context": {"window": audit.window, "agents": context_use(audit.requests),
                    "compactions": audit.compactions},
        "time": {"started": started, "finished": finished, "elapsed_seconds": elapsed, "tool_seconds": tool_seconds,
                 "other_seconds": max(0, elapsed - tool_seconds) if None not in (elapsed, tool_seconds) else None,
                 "first_event_seconds": first - started if None not in (first, started) else None,
                 "api_seconds": audit.api_seconds / 1000 if audit.api_seconds is not None else None,
                 "first_token_seconds": audit.first_token / 1000 if audit.first_token is not None else None},
        "denials": audit.denials, "retries": audit.retries, "hooks": audit.hooks, "records": records,
        "limits": audit.limits, "requests": audit.requests, "tools": audit.tools,
        "files": verify_files(directory, manifest), "session_sources": mapping(manifest.get("session_sources")),
        "unavailable": missing,
    }


def audit_summary(audit):
    """The figures Performance compares across runs."""
    agents = audit["context"]["agents"]
    main = next((row for row in agents if row["agent"] is None), None) or {}
    limits = {}
    for row in audit["limits"]:
        limits[row["window"]] = {key: row[key] for key in ("used_percent", "resets_at", "at")}
    return {
        "requests": len(audit["requests"]), "subagents": sum(row["agent"] is not None for row in agents),
        "context_tokens": main.get("final_tokens") or main.get("peak_tokens"), "context_start": main.get("first_tokens"),
        "context_window": audit["context"]["window"], "compactions": len(audit["context"]["compactions"]),
        "tools": len(audit["tools"]), "failed_tools": sum(bool(row["failed"]) for row in audit["tools"]),
        "tool_seconds": audit["time"]["tool_seconds"], "denials": len(audit["denials"]), "retries": len(audit["retries"]),
        "limits": limits,
    }


def save_audit(root, ticket, attempt, run):
    """Store a redacted copy beside the trace, so it outlives pruned raw logs."""
    audit = build_audit(root, ticket, attempt, run)
    if audit is not None:
        audit = redact(audit)
        directory = trace_dir(root, ticket, attempt)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write(directory / "audit.json", json.dumps(audit, ensure_ascii=False, indent=1) + "\n", mode=0o600)
    return audit


def load_audit(root, ticket, attempt, run, *, rebuild=True):
    """Rebuild from raw files when they exist; otherwise return the saved copy."""
    audit = build_audit(root, ticket, attempt, run) if rebuild else None
    audit = redact(audit) if audit is not None else read_json(trace_dir(root, ticket, attempt) / "audit.json") or None
    if audit is not None:
        for key in ("estimated_cost_usd", "estimate_basis"):
            audit["usage"][key] = mapping(run.get("usage")).get(key)
    return audit


def number(value):
    return "—" if value is None else f"{value:,}"


def seconds(value):
    return "—" if value is None else f"{value:.1f}s"


def clock(value):
    return "—" if value is None else datetime.fromtimestamp(value).strftime("%H:%M:%S")


def one_line(value, limit=90):
    if isinstance(value, dict) and isinstance(value.get("changes"), dict):
        value = ", ".join(value["changes"])
    if isinstance(value, dict):
        value = next((value[key] for key in ("command", "CommandLine", "file_path", "Path", "TargetFile", "pattern", "query") if key in value), value)
    text = " ".join((value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def summary_lines(audit):
    """The headline facts, shared by the terminal report and the Board."""
    usage, context, spent = audit["usage"], audit["context"], audit["time"]
    reported, extra = usage["reported"] or {}, usage["subagent_requests"]
    tokens = {**usage["total"], **reported} if usage["subagents_in_reported"] or not extra else usage["total"]
    lines = [("Configuration", " · ".join((
        f"{audit['cli'] or 'Unknown CLI'} {audit['cli_version'] or '(version unknown)'}",
        ", ".join(audit["models"]) or "model not reported", f"effort {', '.join(audit['efforts']) or 'not reported'}",
        *(f"{key} {value}" for key, value in (audit["settings"] or {}).items() if value is not None))))]
    lines.append(("Tokens", " · ".join(f"{key.removesuffix('_tokens').replace('_', ' ')} {number(tokens.get(key))}" for key in USAGE_KEYS)))
    check = {True: "Their sum matches the total reported by the CLI.",
             False: "Their sum differs from the CLI total: " + ", ".join(f"{key} {value:+,}" for key, value in usage["differences"].items()) + ".",
             None: "The CLI total could not be checked against single requests."}[usage["matches"]]
    if extra and not usage["subagents_in_reported"]:
        check = f"{check[:-1]} for the main agent. The CLI leaves out {extra} subagent requests; Tokens above includes them."
    lines.append(("Cross-check", f"{number(len(audit['requests']))} model requests. {check}"))
    cost = reported.get("reported_cost_usd")
    estimate = usage.get("estimated_cost_usd")
    lines.append(("Cost", f"${cost:.6f} reported by the CLI" if cost is not None else
                  f"${estimate:.6f} estimated · {usage.get('estimate_basis')}" if estimate is not None else "not available"))
    window = context["window"]
    for row in context["agents"]:
        used = row["final_tokens"] or row["peak_tokens"]
        share = f" ({used / window:.1%} of {window:,})" if window else ""
        lines.append(("Context", f"{one_line(row['agent'] or 'main', 12)} used {used:,}{share} · started at {row['first_tokens']:,} · "
                                 f"largest request {row['peak_tokens']:,}"))
    lines.append(("Events", f"{len(context['compactions'])} compactions · {len(audit.get('denials', []))} permission denials · "
                            f"{len(audit.get('retries', []))} API retries"
                            + (f" · {len(audit['hooks'])} hooks run" if audit.get("hooks") else "")))
    lines.append(("Time", f"{seconds(spent['elapsed_seconds'])} total · {seconds(spent['tool_seconds'])} in tools · "
                          f"{seconds(spent['other_seconds'])} model and overhead · first event after {seconds(spent['first_event_seconds'])}"))
    for row in audit["limits"][-2:]:
        lines.append(("Quota", f"{row['window']} window {row['used_percent']:g}% used" + (f" at {clock(row['at'])}" if row["at"] else "")))
    return lines


REQUEST_HEADER = ("#", "Time", "Input", "Cache read", "Cache write", "Output", "Reasoning", "Agent", "Evidence")
TOOL_HEADER = ("#", "Start", "Duration", "Exit", "Output", "Tool", "Evidence")


def request_rows(audit):
    return [(str(index), clock(row["at"]), *(number(row.get(key)) for key in USAGE_KEYS), one_line(row["agent"] or "main", 12), row["ref"])
            for index, row in enumerate(audit["requests"], 1)]


def tool_rows(audit):
    return [(str(index), clock(row["start"]), seconds(row["seconds"]),
             "failed" if row["failed"] and row["exit_code"] in (None, 0) else number(row["exit_code"]),
             "—" if row["output_bytes"] is None else f"{row['output_bytes']:,} B",
             f"{row['name']} · {one_line(row['input'])}", row["ref"]) for index, row in enumerate(audit["tools"], 1)]


def table(header, rows):
    # Session file names are long identifiers; the file list below prints them in full.
    rows = [tuple(re.sub(r"^(session/)\S*?([\w-]{6})(\.jsonl:)", r"\1…\2\3", cell) if cell.startswith("session/") else cell for cell in row)
            for row in rows]
    widths = [max(len(row[column]) for row in (header, *rows)) for column in range(len(header))]
    return "\n".join("  " + "  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in (header, *rows))


def report_text(audit):
    parts = [f"{audit['ticket']} H-{audit['attempt']} · {audit['phase']} · exit {audit['exit_code']}",
             "\n".join(f"{label + ':':15}{value}" for label, value in summary_lines(audit))]
    if audit["command"]:
        parts.append("Command\n  " + one_line(" ".join(map(str, audit["command"])), 400))
    if audit["requests"]:
        parts.append("Model requests\n" + table(REQUEST_HEADER, request_rows(audit)))
    if audit["tools"]:
        parts.append("Tools\n" + table(TOOL_HEADER, tool_rows(audit)))
    if audit["files"]:
        parts.append("Evidence files\n" + "\n".join(
            f"  {row['state']:9} {row['sha256'][:16]}  {row['bytes']:>11,} B  {row['file']}" for row in audit["files"] if row.get("sha256")))
    if audit["unavailable"]:
        parts.append("Not available\n" + "\n".join(f"  {note}" for note in audit["unavailable"]))
    return "\n\n".join(parts) + "\n"
