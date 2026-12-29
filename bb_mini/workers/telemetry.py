"""Collect structured CLI events and reported usage in a local SQLite database."""

from contextlib import closing
import json
from pathlib import Path
import re
import shlex
import sqlite3
import sys
from time import time

from bb_mini.prices import TOKEN_KEYS, Prices, amount, mapping
from bb_mini.store import atomic_write, write_lock
from bb_mini.workers.trace import Trace, read_trace

PROVIDERS = {"codex": "OpenAI", "claude": "Anthropic", "agy": "Google"}
EVENT_LIMIT = 40
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    started REAL NOT NULL,
    finished REAL,
    phase TEXT NOT NULL,
    exit_code INTEGER,
    cli TEXT,
    provider TEXT,
    model TEXT,
    effort TEXT,
    model_reported INTEGER NOT NULL DEFAULT 0,
    effort_reported INTEGER NOT NULL DEFAULT 0,
    usage TEXT NOT NULL DEFAULT '{}',
    usage_partial INTEGER NOT NULL DEFAULT 0,
    model_pinned INTEGER NOT NULL DEFAULT 0,
    effort_pinned INTEGER NOT NULL DEFAULT 0,
    audit TEXT NOT NULL DEFAULT '{}',
    UNIQUE (ticket_id, attempt)
);
CREATE TABLE IF NOT EXISTS events (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    sequence INTEGER NOT NULL,
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    PRIMARY KEY (run_id, sequence)
);
"""
SAFE_SUBCOMMANDS = {
    "git": {"status", "diff", "add", "commit", "show", "log"},
    "npm": {"test", "run", "install", "ci"},
    "pnpm": {"test", "run", "install"},
    "yarn": {"test", "run", "install"},
    "cargo": {"test", "check", "build", "fmt", "clippy"},
    "go": {"test", "build", "vet"},
    "make": {"test", "check", "lint", "build"},
    "uv": {"run", "sync"},
}
CLAUDE_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
AGY_EFFORT = re.compile(r"(.+)-(none|minimal|low|medium|high|xhigh|max)")
AGY_EXIT = re.compile(r"Command exited with code (\d{1,5})\.")
IDENTIFIER = re.compile(r"[\w+.:@/-]{1,120}")


def database_path(root):
    return root / ".telemetry" / "workers.sqlite3"


def identifier(value):
    return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else None


def count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def command_label(command):
    # Record an executable and recognized subcommand, without shell arguments or output.
    if not isinstance(command, str):
        return "Command"
    try:
        words = shlex.split(command)
    except ValueError:
        return "Command"
    if len(words) >= 3 and Path(words[0]).name in {"sh", "bash", "zsh", "fish"} and words[1] in {"-c", "-lc"}:
        try:
            words = shlex.split(words[2])
        except ValueError:
            return "Command"
    if not words:
        return "Command"
    executable = identifier(Path(words[0]).name)
    if not executable:
        return "Command"
    if len(words) > 1 and words[1] in SAFE_SUBCOMMANDS.get(executable, ()):
        return f"{executable} {words[1]}"
    if executable.startswith("python") and words[1:3] in (["-m", "unittest"], ["-m", "pytest"]):
        return f"{executable} {' '.join(words[1:3])}"
    return executable


def workspace_path(value, workspace):
    if not isinstance(value, str) or len(value) > 1000 or not value or any(ord(char) < 32 for char in value):
        return None
    try:
        return (workspace / value).resolve().relative_to(workspace).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None


def codex_turn_ended(kind, phase):
    return kind in ("turn.completed", "turn.failed") and phase != "done"


def split_model(cli, model):
    """Antigravity slugs carry the effort level, as in gemini-4-neon-low."""
    match = AGY_EFFORT.fullmatch(model) if cli == "agy" and model else None
    return match.groups() if match else (model, None)


def agy_exit_code(tool_info):
    """Antigravity marks a failed command DONE and reports its status only in the output text."""
    output = tool_info.get("output")
    match = AGY_EXIT.match(output) if isinstance(output, str) else None
    return int(match[1]) if match else None


def normalized_usage(raw, cli):
    """Return counters where input_tokens includes cache reads and writes for every CLI."""
    keys = {
        "codex": ("cached_input_tokens", "cache_write_input_tokens"),
        "claude": ("cache_read_input_tokens", "cache_creation_input_tokens"),
        "agy": ("cache_read_tokens", None),
    }[cli]
    input_tokens = count(raw.get("input_tokens"))
    cache_read, cache_write = (count(raw.get(key)) if key else None for key in keys)
    if cli == "codex":
        # Codex already counts cached tokens in its input total.
        if input_tokens is not None and (cache_read or 0) + (cache_write or 0) > input_tokens:
            input_tokens = None
    else:
        # Claude Code and Antigravity report uncached input separately.
        parts = (input_tokens, cache_read) if cli == "agy" else (input_tokens, cache_read, cache_write)
        input_tokens = sum(parts) if None not in parts else None
    output_tokens = count(raw.get("output_tokens"))
    return {key: value for key, value in zip(
        TOKEN_KEYS, (input_tokens, cache_read, cache_write, output_tokens)
    ) if value is not None}


def claude_usage(event):
    """Prefer per-model totals: `usage` leaves out subagents that total_cost_usd includes."""
    models = [mapping(value) for value in mapping(event.get("modelUsage")).values()]
    names = {"input_tokens": "inputTokens", "cache_read_input_tokens": "cacheReadInputTokens",
             "cache_creation_input_tokens": "cacheCreationInputTokens", "output_tokens": "outputTokens"}
    raw = mapping(event.get("usage"))
    if models and all(count(model.get(name)) is not None for model in models for name in names.values()):
        raw = {key: sum(model[name] for model in models) for key, name in names.items()}
    usage = normalized_usage(raw, "claude")
    cost = amount(event.get("total_cost_usd"))
    if cost is not None:
        usage["reported_cost_usd"] = cost
    return usage


def launch_options(argv, cli, handoff):
    """Return the requested model and effort, and whether launch flags pinned each one."""
    model, effort = handoff.get("model"), handoff.get("effort")
    pinned = {"model": False, "effort": False}
    if cli is None:
        return model, effort, pinned
    args = iter(argv[1:])
    for arg in args:
        if arg == "--":
            break
        option, sep, value = arg.partition("=")
        if option in ("--model", "-m", "--effort") or (cli == "codex" and option in ("-c", "--config")):
            setting = value if sep else next(args, "")
            name = "effort" if option == "--effort" else "model"
            if option in ("-c", "--config"):
                key, _, setting = setting.partition("=")
                name = {"model": "model", "model_reasoning_effort": "effort"}.get(key.strip())
                setting = setting.strip().strip("'\"")
            setting = identifier(setting)
            if name is None or setting is None:
                continue
            if cli == "claude" and name == "effort" and setting not in CLAUDE_EFFORTS:
                continue  # Claude Code warns and falls back to its default effort.
            pinned[name] = True
            if name == "model":
                model = setting
            else:
                effort = setting
    model, slug_effort = split_model(cli, model)
    if slug_effort:
        effort = slug_effort
        pinned["effort"] = pinned["effort"] or pinned["model"]
    return model, effort, pinned


def add_missing_columns(connection):
    columns = {column[1] for column in connection.execute("PRAGMA table_info(runs)")}
    for name, kind in (("model_pinned", "INTEGER NOT NULL DEFAULT 0"), ("effort_pinned", "INTEGER NOT NULL DEFAULT 0"),
                       ("audit", "TEXT NOT NULL DEFAULT '{}'")):
        if name not in columns:
            connection.execute(f"ALTER TABLE runs ADD COLUMN {name} {kind}")


def single(values, mixed):
    return next(iter(values)) if len(values) == 1 else (mixed if values else None)


def record_audit(root, run, audit, summary):
    """Correct a run with what its CLI session log proves, and keep the figures Performance compares."""
    model, effort = single(audit["models"], "Mixed models"), single(audit["efforts"], "Mixed efforts")
    usage, counted = dict(run["usage"]), audit["usage"]
    if counted["matches"] and counted["subagent_requests"] and not counted["subagents_in_reported"]:
        usage.update({key: value for key, value in counted["total"].items() if key in TOKEN_KEYS})
    if "reported_cost_usd" not in usage:
        for key in ("estimated_cost_usd", "estimate_basis"):
            usage.pop(key, None)
        if len(audit["models"]) < 2:
            config = {**run, "model": model or run["model"], "effort": effort or run["effort"]}
            usage.update(Prices(root).estimate(config, usage, audit["requests"] if counted["matches"] else None))
    path = database_path(root)
    with write_lock(path.parent), closing(sqlite3.connect(path, timeout=2)) as connection, connection:
        add_missing_columns(connection)
        connection.execute(
            """UPDATE runs SET model = COALESCE(?, model), model_reported = model_reported OR ?, effort = COALESCE(?, effort),
               effort_reported = effort_reported OR ?, usage = ?, audit = ? WHERE id = ?""",
            (model, model is not None, effort, effort is not None, json.dumps(usage), json.dumps(summary), run["id"]))


class Recorder:
    def __init__(self, connection, run_id, cli, directory, requested_model, prices, workspace, started):
        self.connection = connection
        self.run_id = run_id
        self.cli = cli
        self.directory = directory
        self.requested_model = requested_model
        self.prices = prices
        self.started = started
        self.workspace = workspace
        self.models = set()
        self.efforts = set()
        self.events = []
        self.sequence = 0
        self.usage = {}
        self.usage_units = 0
        self.turn = None
        self.partial = False
        self.tool_calls = {}
        self.trace = None
        self.trace_error = False

    @classmethod
    def start(cls, root, handoff, argv, state, workspace):
        path = database_path(root)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if not (path.parent / ".gitignore").exists():
            atomic_write(path.parent / ".gitignore", "*\n")
        executable = Path(argv[0]).name
        cli = executable if executable in PROVIDERS else None
        model, effort, pinned = launch_options(argv, cli, handoff)
        connection = sqlite3.connect(path, timeout=2)
        try:
            with write_lock(path.parent), connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA foreign_keys=ON")
                connection.executescript(SCHEMA)
                add_missing_columns(connection)
                row = connection.execute(
                    """INSERT INTO runs (ticket_id, attempt, started, phase, cli, provider, model, effort,
                                         model_pinned, effort_pinned)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (handoff["ticket_id"], handoff["attempt"], state["started_at"], state["phase"], cli,
                     PROVIDERS.get(cli) or handoff.get("provider"), model, effort,
                     pinned["model"], pinned["effort"]),
                )
            return cls(connection, row.lastrowid, cli, path.parent, model, Prices(root), workspace, state["started_at"])
        except BaseException:
            connection.close()
            raise

    def log(self, kind, detail=""):
        self.sequence += 1
        self.events.append((self.run_id, self.sequence, time(), kind, detail))

    def configuration(self, metadata):
        model = identifier(metadata.get("model"))
        model, slug_effort = split_model(self.cli, model)
        effort = identifier(metadata.get("reasoning_effort") or metadata.get("effort")) or slug_effort
        if model:
            self.models.add(model)
        if effort:
            self.efforts.add(effort)

    def observe(self, event, *, stdout_range=None):
        if self.trace is not None:
            try:
                self.trace.observe(event, stdout_range=stdout_range)
            except (OSError, ValueError, TypeError, RecursionError):
                self.trace_error = True
        if self.cli == "codex":
            self.codex(event)
        elif self.cli == "claude":
            self.claude(event)
        elif self.cli == "agy":
            self.antigravity(event)

    def codex(self, event):
        kind = event.get("type")
        if kind in ("thread.started", "turn.started", "turn.completed", "turn.failed"):
            self.configuration(event)
        if kind == "turn.started":
            self.partial |= self.turn == "running"
            self.turn = "running"
            self.log("Model turn started")
        elif codex_turn_ended(kind, self.turn):
            self.turn = "done"
            self.log("Model turn completed" if kind == "turn.completed" else "Model turn failed")
            usage = normalized_usage(mapping(event.get("usage")), "codex")
            self.partial |= "input_tokens" not in usage or "output_tokens" not in usage or kind == "turn.failed"
            # Keep a subtotal only for counters reported in every observed usage record.
            if usage:
                if self.usage_units:
                    self.usage = {key: self.usage[key] + value for key, value in usage.items() if key in self.usage}
                else:
                    self.usage = usage
                self.usage_units += 1
        elif kind in ("item.started", "item.completed"):
            item = mapping(event.get("item"))
            item_type = item.get("type")
            if item_type == "command_execution":
                detail = command_label(item.get("command"))
                exit_code = item.get("exit_code")
                if type(exit_code) is int:
                    detail += f" · exit {exit_code}"
                self.log("Command started" if kind == "item.started" else "Command finished", detail)
            elif item_type == "file_change" and kind == "item.completed":
                changes = item.get("changes")
                if isinstance(changes, list):
                    for change in changes:
                        change = mapping(change)
                        path = workspace_path(change.get("path"), self.workspace)
                        if path:
                            action = identifier(change.get("kind")) or "change"
                            status = identifier(item.get("status")) or "status unknown"
                            self.log("File change", f"{action} {path} · {status}")
            elif item_type in ("mcp_tool_call", "dynamic_tool_call", "collab_tool_call", "web_search"):
                tool = identifier(item.get("tool")) or item_type
                status = identifier(item.get("status"))
                self.log("Tool started" if kind == "item.started" else "Tool finished",
                         f"{tool} · {status}" if status else tool)

    def claude(self, event):
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.configuration(event)
        elif kind == "result":
            models = mapping(event.get("modelUsage"))
            if models:
                self.models = {name for name in models if identifier(name)}
            self.usage = claude_usage(event)
            self.partial = event.get("is_error") is not False
            self.log("Model session finished", "Error reported" if self.partial else "Result reported")
        elif kind in ("assistant", "user"):
            message = mapping(event.get("message"))
            blocks = message.get("content")
            if kind == "assistant":
                self.configuration(message)
            if not isinstance(blocks, list):
                return
            for block in blocks:
                block = mapping(block)
                if kind == "assistant" and block.get("type") == "tool_use":
                    call = identifier(block.get("id"))
                    if call and call in self.tool_calls:
                        continue
                    tool = identifier(block.get("name")) or "Tool"
                    payload = mapping(block.get("input"))
                    detail = self.tool_detail(tool, payload)
                    if call:
                        self.tool_calls[call] = detail
                    self.log("Tool started", detail)
                elif kind == "user" and block.get("type") == "tool_result":
                    detail = self.tool_calls.pop(identifier(block.get("tool_use_id")), "Tool")
                    outcome = "error reported" if block.get("is_error") else "result received"
                    self.log("Tool finished", f"{detail} · {outcome}")

    def antigravity(self, event):
        kind = event.get("event")
        if kind == "init":
            self.configuration(mapping(event.get("init")))
        elif kind == "result":
            result = mapping(event.get("result"))
            self.configuration(result)
            self.usage = normalized_usage(mapping(result.get("usage")), "agy")
            self.partial = result.get("status") != "SUCCESS"
            self.log("Model session result", identifier(result.get("status")) or "")
        elif kind == "step_update":
            step = mapping(event.get("step_update"))
            if step.get("step_type") == "tool" and step.get("state") == "DONE":
                tool_info = mapping(step.get("tool_info"))
                tool = identifier(step.get("tool_name")) or identifier(tool_info.get("name")) or "Tool"
                detail = self.tool_detail(tool, mapping(tool_info.get("parameters")))
                duration = amount(step.get("duration_seconds"))
                if duration is not None:
                    detail += f" · {duration:.2f}s"
                exit_code = agy_exit_code(tool_info)
                if exit_code is not None:
                    detail += f" · exit {exit_code}"
                if tool_info.get("error"):
                    detail += " · error reported"
                self.log("Tool finished", detail)

    def tool_detail(self, tool, payload):
        if tool in ("Bash", "run_command"):
            return f"{tool} · {command_label(payload.get('command') or payload.get('CommandLine'))}"
        path = workspace_path(payload.get("file_path") or payload.get("TargetFile") or payload.get("Path"), self.workspace)
        return f"{tool} · {path}" if path else tool

    def flush(self, state):
        partial = self.partial or self.turn == "running" or state.get("telemetry_error") or (
            state.get("telemetry_truncated")
        ) or state["phase"] in {
            "failed", "interrupted", "rate_limited", "waiting"
        }
        model = next(iter(self.models)) if len(self.models) == 1 else ("Mixed models" if self.models else None)
        effort = next(iter(self.efforts)) if len(self.efforts) == 1 else ("Mixed efforts" if self.efforts else None)
        usage = dict(self.usage)
        if "reported_cost_usd" not in usage and len(self.models) < 2:
            estimate = self.prices.estimate(
                {"cli": self.cli, "model": model or self.requested_model, "effort": effort, "started": self.started}, usage)
            if estimate and model is None:
                estimate["estimate_basis"] += " · requested model"
            usage.update(estimate)
        with write_lock(self.directory), self.connection:
            self.connection.executemany(
                "INSERT OR IGNORE INTO events (run_id, sequence, at, kind, detail) VALUES (?, ?, ?, ?, ?)",
                self.events,
            )
            self.connection.execute(
                """UPDATE runs SET phase = ?, finished = ?, exit_code = ?,
                   model = COALESCE(?, model), model_reported = ?, effort = COALESCE(?, effort),
                   effort_reported = ?, usage = ?, usage_partial = ? WHERE id = ?""",
                (state["phase"], state["finished_at"], state["exit_code"], model, bool(self.models),
                 effort, bool(self.efforts), json.dumps(usage), bool(partial), self.run_id),
            )
        self.events.clear()


def start_recording(root, handoff, argv, state, *, workspace):
    try:
        recorder = Recorder.start(root, handoff, argv, state, workspace)
        try:
            recorder.trace = Trace(root, handoff, recorder.cli)
        except OSError as error:
            print(f"Worker trace unavailable: {error}", file=sys.stderr)
            recorder.trace_error = True
        return recorder
    except (OSError, sqlite3.Error) as error:
        print(f"Worker telemetry unavailable: {error}", file=sys.stderr)
        state["telemetry_error"] = True
        return None


def flush_recording(recorder, state):
    try:
        recorder.flush(state)
    except (OSError, sqlite3.Error) as error:
        if not state.get("telemetry_error"):
            print(f"Worker telemetry write delayed: {error}", file=sys.stderr)
        state["telemetry_error"] = True
        # Bound memory while storage is unavailable. The Board flags the affected run.
        if len(recorder.events) > 1024:
            recorder.events = recorder.events[-1024:]


def read_connection(root):
    return closing(sqlite3.connect(f"{database_path(root).as_uri()}?mode=ro", uri=True, timeout=1))


def load_telemetry(root, attempts, *, activity=False):
    """Read run records; monitor events and traces are loaded only on request."""
    if not database_path(root).exists():
        return {}
    runs, prices = {}, Prices(root)
    with read_connection(root) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        for ticket_id, handoffs in attempts.items():
            for handoff, _ in handoffs:
                key = (ticket_id, handoff["attempt"])
                row = conn.execute("SELECT * FROM runs WHERE ticket_id = ? AND attempt = ?", key).fetchone()
                if row is None:
                    continue
                run = dict(row)
                run["usage"] = json.loads(run["usage"])
                run["audit"] = mapping(json.loads(run.get("audit") or "{}"))
                if run["finished"] is not None and not {"reported_cost_usd", "estimated_cost_usd"} & run["usage"].keys():
                    run["usage"].update(prices.estimate(run, run["usage"]))
                if activity:
                    run["events"] = conn.execute(
                        """SELECT at, kind, detail FROM events WHERE run_id = ?
                           ORDER BY sequence DESC LIMIT ?""",
                        (run["id"], EVENT_LIMIT + 1),
                    ).fetchall()
                    run["trace"] = read_trace(root, ticket_id, handoff["attempt"])
                runs[key] = run
    return runs
