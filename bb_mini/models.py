"""Refresh the model catalog from the provider CLIs, and prices from the official price pages."""

from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import select
import signal
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic

from bb_mini.prices import fetch_prices, mapping
from bb_mini.store import WorkflowError, atomic_write, write_lock

LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
MODEL_ROW = re.compile(r"^\s*([a-zA-Z0-9][\w.:-]*)(?: {2,}|[ \t]*\t[ \t]*)(\S.*?)\s*$")
TERMINAL_FORMATTING = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
SNAPSHOT = re.compile(r"-(\d{4}-\d{2}-\d{2}|\d{8})$")
CHANNEL = re.compile(r"-(preview|experimental|exp|beta|alpha)(?:-[0-9-]+)?$")
CLI_DOCS = {
    "claude-code": "https://code.claude.com/docs/en/agent-sdk/typescript",
    "codex": "https://developers.openai.com/siwc/token-sharing-open-source/codex-app-server",
    "antigravity": "https://antigravity.google/docs/cli/headless/#select-a-model-effort-or-agent",
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_cli(args, *, input_text=None):
    result = subprocess.run(
        args, input=input_text, capture_output=True, text=True, timeout=25, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"{args[0]} exited with status {result.returncode}")
    return result.stdout


def read_messages(lines):
    for line in lines:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict):
            yield message


def identity(model_id):
    snapshot = SNAPSHOT.search(model_id)
    base = SNAPSHOT.sub("", model_id)
    channel = CHANNEL.search(base)
    base = CHANNEL.sub("", base)

    for pattern, prefix in (
        (r"claude-([a-z]+)-(\d+(?:[-.]\d+)*)(?:-\d+m)?", "claude"),
        (r"gemini-(\d+(?:\.\d+)*)-([a-z-]+)", "gemini"),
        (r"gpt-(\d+(?:\.\d+)*)(?:-([a-z-]+))?", "gpt"),
        (r"o(\d+)(?:-([a-z-]+))?", "o"),
    ):
        match = re.fullmatch(pattern, base)
        if match:
            name, version = match.groups() if prefix == "claude" else match.groups()[::-1]
            family = f"{prefix}-{name or 'base'}"
            numbers = tuple(int(part) for part in re.findall(r"\d+", version))
            break
    else:
        family, numbers = base, ()

    rank = (numbers, not channel, not snapshot, snapshot[1].replace("-", "") if snapshot else "")
    return family, rank


def newest_models(rows, source):
    winners = {}
    for row in rows:
        family, rank = identity(row["id"])
        if family not in winners or rank > winners[family][0]:
            winners[family] = rank, row
    if not winners:
        raise RuntimeError("no selectable models returned")
    return [
        {
            **model,
            "family": family,
            "version": list(rank[0]) or None,
            "effort_source": source if model["effort_levels"] is not None else "unknown",
        }
        for family, (rank, model) in sorted(winners.items())
    ]


def claude_code_models():
    request = {"type": "control_request", "request_id": "catalog", "request": {"subtype": "initialize"}}
    output = run_cli([
        "claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
        "--verbose", "--no-session-persistence", "--strict-mcp-config",
        "--settings", '{"disableAllHooks":true}',
    ], input_text=json.dumps(request) + "\n")
    for message in read_messages(output.splitlines()):
        response = message.get("response", {})
        if response.get("request_id") == "catalog" and response.get("subtype") == "success":
            return [
                {
                    "id": row.get("resolvedModel") or row["value"],
                    "cli_alias": row["value"],
                    "effort_levels": [] if row.get("supportsEffort") is False
                    else row.get("supportedEffortLevels"),
                }
                for row in response["response"]["models"]
                if row["value"] != "default"
            ]
    raise RuntimeError("Claude Code did not return its model catalog")


def codex_model_list():
    with tempfile.TemporaryDirectory(prefix="codex-model-catalog-") as state:
        args = ["codex", "app-server", "--listen", "stdio://", "--log-dir", state,
                "-c", "sqlite_home=" + json.dumps(state)]
        with subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
        ) as process:
            replies = Queue()

            def read_replies():
                for message in read_messages(process.stdout):
                    replies.put(message)
                replies.put(None)

            reader = Thread(target=read_replies, daemon=True)
            reader.start()

            def send(message):
                process.stdin.write(json.dumps(message) + "\n")
                process.stdin.flush()

            def request(message_id, method, params):
                send({"id": message_id, "method": method, "params": params})
                deadline = monotonic() + 12
                while True:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise RuntimeError(f"Codex timed out on {method}")
                    try:
                        reply = replies.get(timeout=remaining)
                    except Empty as error:
                        raise RuntimeError(f"Codex timed out on {method}") from error
                    if reply is None:
                        raise RuntimeError(f"Codex app-server closed during {method}")
                    if reply.get("id") == message_id:
                        if "error" in reply:
                            raise RuntimeError(f"Codex rejected {method}")
                        return reply["result"]

            try:
                request(0, "initialize", {"clientInfo": {"name": "model_catalog", "version": "1.0.0"}})
                send({"method": "initialized"})
                rows, cursor, request_id = [], None, 1
                while True:
                    params = {"includeHidden": False, "limit": 100}
                    if cursor is not None:
                        params["cursor"] = cursor
                    page = request(request_id, "model/list", params)
                    rows.extend(page["data"])
                    next_cursor = page.get("nextCursor")
                    if not next_cursor:
                        return rows
                    if next_cursor == cursor:
                        raise RuntimeError("Codex repeated its model catalog cursor")
                    cursor = next_cursor
                    request_id += 1
            finally:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                reader.join(timeout=2)


def codex_catalog():
    try:
        rows = codex_model_list()
        models = [
            {
                "id": row.get("model") or row["id"],
                "effort_levels": [item["reasoningEffort"] for item in row["supportedReasoningEfforts"]],
                "default_effort": row.get("defaultReasoningEffort"),
            }
            for row in rows if not row.get("hidden")
        ]
        return "cli", now(), newest_models(models, "cli")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"codex: app-server unavailable, trying its local catalog ({error})", file=sys.stderr)

    codex_dir = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    cached = json.loads((codex_dir / "models_cache.json").read_text(encoding="utf-8"))
    models = [
        {
            "id": row["slug"],
            "effort_levels": [item["effort"] for item in row["supported_reasoning_levels"]],
            "default_effort": row.get("default_reasoning_level"),
        }
        for row in cached["models"] if row.get("visibility") == "list"
    ]
    return "cli_cache", cached.get("fetched_at"), newest_models(models, "cli_cache")


def antigravity_models(output):
    groups = {}
    output = TERMINAL_FORMATTING.sub("", output)
    for line in output.splitlines():
        match = MODEL_ROW.fullmatch(line)
        if not match or match[1].lower() in {"model", "slug", "id", "name"}:
            continue
        slug, label = match.groups()
        base, _, suffix = slug.rpartition("-")
        is_effort = suffix in LEVELS and label.lower().endswith(f"({suffix})")
        model_id = base if is_effort else slug
        variants = groups.setdefault(model_id, {})
        if is_effort:
            variants[suffix] = slug
    return [
        {
            "id": model_id,
            "effort_levels": [level for level in LEVELS if level in variants],
            **({"effort_model_ids": variants} if variants else {}),
        }
        for model_id, variants in groups.items()
    ]


def run_agy_in_terminal():
    import pty

    pid, terminal = pty.fork()
    if pid == 0:
        try:
            os.execlp("agy", "agy", "models")
        except OSError:
            os._exit(127)

    chunks = []
    deadline = monotonic() + 25
    try:
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0 or not select.select([terminal], [], [], remaining)[0]:
                raise subprocess.TimeoutExpired(["agy", "models"], 25)
            try:
                chunk = os.read(terminal, 8192)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                break
            if not chunk:
                break
            chunks.append(chunk)
    except BaseException:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise
    finally:
        os.close(terminal)
        _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), b"".join(chunks).decode("utf-8", errors="replace")


def antigravity_catalog():
    result = subprocess.run(
        ["agy", "models"], capture_output=True, text=True, timeout=25, check=False
    )
    output = result.stdout + "\n" + result.stderr
    status = result.returncode
    models = antigravity_models(output) if status == 0 else []
    if models:
        return models

    if status == 0 and hasattr(os, "forkpty"):
        status, terminal_output = run_agy_in_terminal()
        models = antigravity_models(terminal_output) if status == 0 else []
        if models:
            return models
        output += "\n" + terminal_output

    if "not logged in" in output.lower():
        raise RuntimeError("Antigravity reports no signed-in account; run agy login")
    if "bind: operation not permitted" in output:
        raise RuntimeError("Antigravity could not open its localhost listener")
    if status != 0:
        raise RuntimeError(f"agy models exited with status {status}")
    raise RuntimeError("agy models returned no recognizable model rows")


def refresh(provider):
    if provider == "codex":
        source, updated_at, models = codex_catalog()
    else:
        if provider == "claude-code":
            rows = claude_code_models()
        else:
            rows = antigravity_catalog()
        source, updated_at, models = "cli", now(), newest_models(rows, "cli")
    return {
        "source": source,
        "updated_at": updated_at,
        "documentation": CLI_DOCS[provider],
        "models": models,
    }


def read_catalog(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, {}
    except (OSError, ValueError) as error:
        raise WorkflowError(f"Cannot read model catalog {path}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
        raise WorkflowError(f"Invalid model catalog {path}: expected a providers object.")
    return tuple({key: value for key, value in mapping(data.get(field)).items() if key in CLI_DOCS} for field in ("providers", "prices"))


def add_arguments(parser):
    parser.add_argument("--provider", choices=CLI_DOCS, action="append",
                        help="Refresh one CLI, repeat for multiple. Defaults to all.")
    parser.add_argument("--output", type=Path, help="Catalog JSON path.")


def sync(providers, output):
    try:
        previous, previous_prices = read_catalog(output)
    except WorkflowError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    updated, prices, failures = {}, {}, []
    for provider in dict.fromkeys(providers or CLI_DOCS):
        for results, saved, label, fetch in ((updated, previous, "refresh", refresh),
                                             (prices, previous_prices, "price refresh", fetch_prices)):
            try:
                results[provider] = fetch(provider)
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
                retained = "; existing entry retained" if provider in saved else ""
                failures.append(f"{provider}: {label} failed ({error}){retained}")

    if updated or prices:
        try:
            with write_lock(output.parent):
                previous, previous_prices = read_catalog(output)
                catalog = {"schema_version": 2, "providers": {**previous, **updated}, "prices": {**previous_prices, **prices}}
                atomic_write(output, json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", mode=0o600)
        except (OSError, WorkflowError) as error:
            print(f"Error: could not save model catalog {output}: {error}", file=sys.stderr)
            return 1

    for failure in failures:
        print(failure, file=sys.stderr)
    for provider, result in updated.items():
        print(f"{provider}: {len(result['models'])} model(s) from {result['source']}")
    for provider, result in prices.items():
        print(f"{provider}: {len(result['models'])} price(s) from {result['source']}")
    return int(bool(failures))
