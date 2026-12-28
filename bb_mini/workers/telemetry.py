"""Collect structured CLI events and reported usage in a local SQLite database."""

from contextlib import closing
import json
from pathlib import Path
import re
import shlex
import sqlite3
import sys
from time import time

from bb_mini.store import atomic_write, write_lock
from bb_mini.workers.trace import Trace

PROVIDERS = {"codex": "OpenAI", "claude": "Anthropic", "agy": "Google"}
TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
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
IDENTIFIER = re.compile(r"[\w+.:@/-]{1,120}")


def database_path(root):
    return root / ".telemetry" / "workers.sqlite3"


def mapping(value):
    return value if isinstance(value, dict) else {}


def identifier(value):
    return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else None


def count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def amount(value):
    return value if type(value) in (float, int) and 0 <= value < 1e12 else None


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


def normalized_usage(raw, cli):
    cache_read_key = {
        "codex": "cached_input_tokens", "claude": "cache_read_input_tokens", "agy": "cache_read_tokens",
    }[cli]
    input_tokens = count(raw.get("input_tokens"))
    cache_read = count(raw.get(cache_read_key))
    cache_write = count(raw.get("cache_creation_input_tokens")) if cli == "claude" else None
    if cli == "claude":
        input_tokens = sum((input_tokens, cache_read, cache_write)) if None not in (
            input_tokens, cache_read, cache_write
        ) else None
    elif input_tokens is not None and cache_read is not None and cache_read > input_tokens:
        input_tokens = None
    output_tokens = count(raw.get("output_tokens"))
    return {key: value for key, value in zip(
        TOKEN_KEYS, (input_tokens, cache_read, cache_write, output_tokens)
    ) if value is not None}


def load_prices(root, cli):
    try:
        config = json.loads((root / "telemetry-prices.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        print("Worker telemetry: could not read telemetry-prices.json", file=sys.stderr)
        return {}
    return mapping(mapping(config).get(cli))


def estimate_cost(usage, price):
    if "input_tokens" not in usage or "output_tokens" not in usage:
        return {}
    rates = [amount(price.get(key)) for key in TOKEN_KEYS]
    basis = price.get("basis")
    if None in rates or not isinstance(basis, str) or not basis.strip():
        return {}
    _, read_rate, write_rate, _ = rates
    read = usage.get("cache_read_tokens")
    write = usage.get("cache_write_tokens")
    if (read is None and read_rate != rates[0]) or (write is None and write_rate != rates[0]):
        return {}
    read, write = read or 0, write or 0
    ordinary = usage["input_tokens"] - read - write
    if ordinary < 0:
        return {}
    cost = sum(tokens * rate for tokens, rate in zip((ordinary, read, write, usage["output_tokens"]), rates))
    return {"estimated_cost_usd": round(cost / 1_000_000, 9), "estimate_basis": basis.strip()[:240]}


def launch_options(argv, cli, handoff):
    model, effort = handoff.get("model"), handoff.get("effort")
    if cli is None:
        return model, effort
    # Only explicit CLI options are hints; they do not prove what the provider ran.
    args = iter(argv[1:])
    for arg in args:
        if arg == "--":
            break
        option, sep, value = arg.partition("=")
        if option in ("--model", "-m", "--effort") or (cli == "codex" and option in ("-c", "--config")):
            setting = value if sep else next(args, "")
            if option in ("--model", "-m"):
                model = identifier(setting) or model
            elif option == "--effort":
                effort = identifier(setting) or effort
            elif setting.startswith("model_reasoning_effort="):
                effort = identifier(setting.split("=", 1)[1].strip("'\"")) or effort
    return model, effort


class Recorder:
    def __init__(self, connection, run_id, cli, directory, requested_model, prices, workspace):
        self.connection = connection
        self.run_id = run_id
        self.cli = cli
        self.directory = directory
        self.requested_model = requested_model
        self.prices = prices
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
        model, effort = launch_options(argv, cli, handoff)
        connection = sqlite3.connect(path, timeout=2)
        try:
            with write_lock(path.parent), connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA foreign_keys=ON")
                connection.executescript(SCHEMA)
                row = connection.execute(
                    """INSERT INTO runs (ticket_id, attempt, started, phase, cli, provider, model, effort)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (handoff["ticket_id"], handoff["attempt"], state["started_at"], state["phase"], cli,
                     PROVIDERS.get(cli) or handoff.get("provider"), model, effort),
                )
            return cls(connection, row.lastrowid, cli, path.parent, model, load_prices(root, cli), workspace)
        except BaseException:
            connection.close()
            raise

    def log(self, kind, detail=""):
        self.sequence += 1
        self.events.append((self.run_id, self.sequence, time(), kind, detail))

    def configuration(self, metadata):
        model = identifier(metadata.get("model"))
        effort = identifier(metadata.get("reasoning_effort") or metadata.get("effort"))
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
            elif item_type in ("mcp_tool_call", "dynamic_tool_call", "web_search"):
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
            self.usage = normalized_usage(mapping(event.get("usage")), "claude")
            cost = amount(event.get("total_cost_usd"))
            if cost is not None:
                self.usage["reported_cost_usd"] = cost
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
            estimate = estimate_cost(usage, mapping(self.prices.get(model or self.requested_model)))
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
