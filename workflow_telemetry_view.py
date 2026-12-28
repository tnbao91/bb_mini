"""Read worker telemetry and summarize monitored handoffs for the Board."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html import escape
import json
import re
from pathlib import Path
from math import ceil
import sqlite3
from statistics import median
from time import time
from urllib.parse import urlencode

from worker_health import read_runtime
from worker_telemetry import TOKEN_KEYS, database_path, read_connection
from worker_trace import trace_dir
from workflow_investigation import analyze_trace
from workflow_store import WorkflowError, attempt_path, read_record

EVENT_LIMIT = 40
MEASURES = dict(zip(
    (*TOKEN_KEYS, "reported_cost_usd", "estimated_cost_usd"),
    ("Input", "Cache read", "Cache write", "Output", "CLI cost", "Estimated cost"),
))


def text(value):
    return escape(str(value))


JSON_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"(?=\s*:)|"(?:\\.|[^"\\])*"|\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?')
SYNTAX_CSS = (".syntax-key,.syntax-heading{color:#93c5fd}"
              ".syntax-string{color:#b7e89c}.syntax-number,.syntax-literal{color:#e8bd88}"
              ".syntax-add{color:#a7df9c}.syntax-remove{color:#f3a5a5}"
              ".syntax-meta,.syntax-marker{color:#c4a7ed}")

HIGHLIGHT_CSS = (".hljs-keyword,.hljs-selector-tag,.hljs-literal{color:#c4a7ed}"
                 ".hljs-string,.hljs-regexp,.hljs-addition{color:#b7e89c}"
                 ".hljs-number,.hljs-symbol,.hljs-variable,.hljs-template-variable{color:#e8bd88}"
                 ".hljs-title,.hljs-section,.hljs-attr,.hljs-attribute,.hljs-built_in{color:#93c5fd}"
                 ".hljs-comment,.hljs-quote{color:#a1acad;font-style:italic}"
                 ".hljs-deletion{color:#f3a5a5}"
                 "pre:focus-visible{outline:2px solid #d4f36b;outline-offset:2px}")
VIEWER_CSS = """
.trace-workspace { box-sizing:border-box; width:min(96vw,1200px); max-width:none; height:94dvh;
 max-height:none; padding:0; border:1px solid #505d5e; border-radius:10px; color:#edf1ec;
 background:#171c1e; box-shadow:0 20px 80px #000a; }
.trace-workspace::backdrop { background:#080c0ddd; }
.trace-workspace *, .trace-panel * { box-sizing:border-box; }
.trace-workspace header { position:sticky; top:0; z-index:1; display:flex; flex-wrap:wrap;
 align-items:center; justify-content:space-between; gap:12px; padding:16px 20px; background:#202628;
 border-bottom:1px solid #505d5e; }
.trace-workspace h2 { margin:0; font:650 20px/1.3 system-ui,sans-serif; letter-spacing:0; }
.trace-workspace .trace-body { padding:20px; font:15px/1.55 system-ui,sans-serif; overflow-wrap:anywhere; }
.trace-workspace .trace-actions, .trace-code-actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
.trace-workspace button, .trace-panel button { cursor:pointer; border:1px solid #505d5e; border-radius:5px;
 padding:8px 11px; background:#202628; color:#edf1ec; font:600 13px/1.3 system-ui,sans-serif; }
.trace-workspace button:hover, .trace-panel button:hover { border-color:#d4f36b; }
.trace-workspace :is(button,input,summary,[tabindex='0']):focus-visible, .trace-panel button:focus-visible
 { outline:2px solid #d4f36b; outline-offset:2px; }
.trace-workspace .trace-note { color:#a1acad; margin:0 0 16px; }
.trace-workspace details { margin:10px 0; border:1px solid #323b3d; border-radius:6px; padding:10px; }
.trace-workspace summary { cursor:pointer; font-weight:600; overflow-wrap:anywhere; }
.trace-workspace ol { padding-left:24px; }
.trace-workspace input { color:#edf1ec; background:#14191b; border:1px solid #505d5e; border-radius:5px; padding:9px; max-width:100%; }
.trace-filters { display:flex; gap:10px; flex-wrap:wrap; align-items:end; margin:12px 0; }
.trace-filters label { display:grid; gap:5px; color:#a1acad; font:500 13px/1.4 system-ui,sans-serif; }
.trace-filters :is(input,select) { min-height:38px; max-width:100%; color:#edf1ec; background:#14191b;
 border:1px solid #505d5e; border-radius:5px; padding:8px; font:14px system-ui,sans-serif; }
.trace-filters [data-event-count] { color:#a1acad; font:13px system-ui,sans-serif; }
.trace-workspace pre { color:#edf1ec; background:#101315; border-radius:5px; padding:14px;
 font:14px/1.6 ui-monospace,monospace; max-height:60vh; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere; }
.trace-workspace.no-wrap pre { white-space:pre; overflow-wrap:normal; }
.trace-open { margin:8px 0; }
.trace-code-actions { justify-content:flex-end; margin-bottom:4px; }
@media(max-width:600px){.trace-workspace{width:100%;height:100dvh;border-radius:0}.trace-workspace header,.trace-workspace .trace-body{padding:14px}}
"""
LANGUAGES = {"py": "python", "python": "python", "js": "javascript", "javascript": "javascript",
             "jsx": "javascript", "ts": "typescript", "typescript": "typescript", "tsx": "typescript",
             "sh": "bash", "shell": "bash", "bash": "bash", "zsh": "bash", "json": "json",
             "html": "xml", "xml": "xml", "css": "css", "yaml": "yaml", "yml": "yaml",
             "sql": "sql", "go": "go", "rust": "rust", "rs": "rust", "java": "java",
             "c": "c", "cpp": "cpp", "c++": "cpp", "diff": "diff"}


def code_text(value, language):
    language = LANGUAGES.get(str(language).lower())
    if not language or len(value) > 65536:
        return text(value)
    return f"<code data-syntax class='language-{language}'>{text(value)}</code>"


def highlight_script():
    source = (Path(__file__).resolve().parent / "vendor/highlight.min.js").read_text(encoding="utf-8")
    viewer = (Path(__file__).resolve().parent / "board_viewer.js").read_text(encoding="utf-8")
    if "</script" in source.lower() or "</script" in viewer.lower():
        raise ValueError("Invalid embedded highlighter source")
    return ("<script>" + source + "</script><script>"
            "function bbHighlight(){document.querySelectorAll('code[data-syntax]:not([data-highlighted])').forEach(el=>{"
            "if(!el.closest('details:not([open])'))hljs.highlightElement(el)})}"
            "document.addEventListener('toggle',bbHighlight,true);"
            "document.addEventListener('DOMContentLoaded',bbHighlight);" + viewer + "</script>")


def event_code_blocks(event):
    """Expose explicitly labeled fenced snippets without guessing a language."""
    found = []
    pending = [event]
    while pending and len(found) < 3:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(reversed(list(value.values())))
        elif isinstance(value, list):
            pending.extend(reversed(value))
        elif isinstance(value, str) and len(value) <= 65536:
            pattern = r'^\s*```([A-Za-z0-9_+.-]+)[^\n]*\n(.*?)^\s*```[^\n]*(?:\n|$)'
            for match in re.finditer(pattern, value, re.M | re.S):
                if match[1].lower() in LANGUAGES:
                    found.append((match[1], match[2]))
                    if len(found) == 3:
                        break
    return found


def syntax_text(value, kind):
    """Color known formats while escaping every piece of source text."""
    value = str(value)
    if kind == "json":
        parts, end = [], 0
        for match in JSON_TOKEN.finditer(value):
            parts.append(text(value[end:match.start()]))
            token = match.group()
            category = ("key" if token.startswith('"') and re.match(r'\s*:', value[match.end():]) else
                        "string" if token.startswith('"') else
                        "literal" if token in ("true", "false", "null") else "number")
            parts.append(f"<span class='syntax-{category}'>{text(token)}</span>")
            end = match.end()
        parts.append(text(value[end:]))
        return "".join(parts)
    parts = []
    if kind == "markdown":
        fence = re.compile(r'^([ \t]*```([A-Za-z0-9_+.-]*)[^\n]*\n)(.*?)(^[ \t]*```[^\n]*(?:\n|$))', re.M | re.S)
        end = 0
        for match in fence.finditer(value):
            parts.append(syntax_text(value[end:match.start()], "markdown-lines"))
            parts.append(f"<span class='syntax-marker'>{text(match[1])}</span>")
            parts.append(code_text(match[3], match[2]))
            parts.append(f"<span class='syntax-marker'>{text(match[4])}</span>")
            end = match.end()
        parts.append(syntax_text(value[end:], "markdown-lines"))
        return "".join(parts)
    for line in value.splitlines(keepends=True):
        if kind == "diff":
            category = ("meta" if line.startswith(("+++", "---", "@@", "diff ", "index ")) else
                        "add" if line.startswith("+") else "remove" if line.startswith("-") else None)
        else:
            category = ("heading" if re.match(r'^\s*#{1,6}\s', line) else
                        "marker" if re.match(r'^\s*(?:[-*] |\d+\. |```)', line) else None)
        parts.append(f"<span class='syntax-{category}'>{text(line)}</span>" if category else text(line))
    return "".join(parts)


def observed_time(value):
    try:
        if type(value) not in (int, float):
            return "unknown"
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OSError, OverflowError, ValueError):
        return "unknown"


def load_telemetry(root, attempts):
    if not database_path(root).exists():
        return {}
    runs = {}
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
                run["events"] = conn.execute(
                    """SELECT at, kind, detail FROM events WHERE run_id = ?
                       ORDER BY sequence DESC LIMIT ?""",
                    (run["id"], EVENT_LIMIT + 1),
                ).fetchall()
                run["trace"] = read_trace(root, ticket_id, handoff["attempt"])
                runs[key] = run
    return runs


def usage_summary(runs, *, coverage=False, population=None):
    measures = []
    for key, label in MEASURES.items():
        recorded = [run["usage"][key] for run in runs if key in run["usage"]]
        if not recorded:
            continue
        total = sum(recorded)
        value = f"${total:,.6f}" if key.endswith("_usd") else f"{total:,}"
        count = len(recorded)
        population_size = len(runs) if population is None else population
        relevant_partial = any(run["usage_partial"] for run in runs if key in run["usage"])
        suffix = f" ({count}/{population_size} attempts)" if coverage else ""
        if relevant_partial or count < population_size:
            suffix += " · partial"
        measures.append(f"{label} {value}{suffix}")
    return " · ".join(measures) or "Usage and cost unavailable"


def run_labels(run, handoff):
    provider = handoff.get("provider")
    if provider:
        provider = f"{provider} (requested)"
    elif run.get("provider"):
        provider = f"{run['provider']} ({run['cli']} CLI)" if run.get("cli") else run["provider"]
    else:
        provider = "Unknown provider"
    model = run["model"] or "Unknown model"
    effort = run["effort"] or "Unknown effort"
    if run["model"] and not run["model_reported"]:
        model += " (requested)"
    if run["effort"] and not run["effort_reported"]:
        effort += " (requested)"
    return provider, model, effort


def evidence_link(value):
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        return f"<a href='{text(value)}' rel='noreferrer'>{text(value)}</a>"
    return text(value)


def event_list(events):
    items = []
    for event in events:
        at = datetime.fromtimestamp(event["at"], tz=timezone.utc)
        when = f"<time datetime='{at.isoformat()}' title='{at.isoformat()}'>{at:%H:%M:%S} UTC</time>"
        detail = f" · {text(event['detail'])}" if event["detail"] else ""
        items.append(f"<li>{when} · {text(event['kind'])}{detail}</li>")
    return "<ol class='worker-events'>" + "".join(items) + "</ol>"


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


def trace_event_list(events, prefix="trace", offset=0):
    items = []
    for index, entry in enumerate(events):
        event = entry.get("event", {})
        kind = event.get("type") or event.get("event") or entry.get("event_type") or "unknown"
        nested = event.get("item") or event.get("step_update") or {}
        if not isinstance(nested, dict):
            nested = {}
        subtype = nested.get("type") or nested.get("tool_name") or nested.get("step_type") or ""
        info = nested.get("tool_info") if isinstance(nested.get("tool_info"), dict) else {}
        params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        action = nested.get("command") or params.get("CommandLine") or params.get("Path") or ""
        if not isinstance(action, str):
            action = ""
        action = action[:180] + ("…" if len(action) > 180 else "")
        exit_code = nested.get("exit_code")
        outcome = f" · exit {exit_code}" if type(exit_code) is int else ""
        duration = nested.get("duration_seconds")
        if type(duration) in (int, float) and 0 <= duration < 10**9:
            outcome += f" · {duration:.2f}s"
        when = datetime.fromtimestamp(entry.get("received_at", 0), tz=timezone.utc).strftime("%H:%M:%S UTC")
        payload = json.dumps(event, ensure_ascii=False, indent=2) if event else (
            "Event exceeded capture limit. Preview:\n" + str(entry.get("preview", "")))
        label = f"{when} · {kind} {subtype} {action}{outcome}"
        key = f"{prefix}-event-{offset + index}"
        source = entry.get("stdout_range")
        provenance = (f"<p>Source stdout.log · bytes {source[0]}–{source[1]} (exclusive end)</p>"
                      if isinstance(source, list) and len(source) == 2 and all(type(value) is int for value in source) else "")
        full_action = nested.get("command") or params.get("CommandLine")
        command_view = (f"<details data-detail='{text(key)}-command'><summary>Command</summary><pre tabindex='0' aria-label='Command'>"
                        + code_text(full_action, "bash") + "</pre></details>"
                        if isinstance(full_action, str) and full_action else "")
        snippets = "".join(
            f"<details data-detail='{text(key)}-snippet-{index}'><summary>Code snippet · {text(language)}</summary><pre tabindex='0' aria-label='Code snippet'>"
            f"{code_text(source, language)}</pre></details>"
            for index, (language, source) in enumerate(event_code_blocks(event))
        )
        items.append(f"<li data-event-type='{text(kind)}'><details id='{text(key)}' data-detail='{text(key)}'><summary>{text(label)}</summary>"
                     f"{provenance}{command_view}{snippets}<pre tabindex='0' aria-label='Event JSON'>{syntax_text(payload, 'json') if event else text(payload)}</pre></details></li>")
    return "<ol class='worker-events trace-events'>" + "".join(items) + "</ol>"


def trace_evidence(trace, *, limit=None, prefix="trace", full_url=None):
    if trace is None:
        return "<p>Detailed trace unavailable for this attempt.</p>"
    status = trace["status"]
    notes = []
    if status.get("running"):
        notes.append("Capture is still running; Git evidence is recorded at exit.")
    if status.get("offline"):
        notes.append("Monitor offline; worker status and missing output are unknown. Last heartbeat: " + observed_time(status.get("last_heartbeat_at")))
    if status.get("truncated"):
        notes.append("Trace was truncated; some event data is missing.")
    if status.get("error") or status.get("telemetry_error"):
        notes.append("Trace capture or storage reported an error.")
    if not status.get("running") and not status.get("terminal_seen"):
        notes.append("Provider terminal event was not observed by the original monitor.")
    events = trace["events"]
    shown = events[-limit:] if limit else events
    note = f"Showing latest {len(shown)} of {len(events)} captured events." if limit and len(events) > limit else ""
    notices = "".join(f"<p>{text(item)}</p>" for item in [*notes, note] if item)
    body = trace_event_list(shown, prefix, len(events) - len(shown)) if shown else "<p>No detailed events captured.</p>"
    types = sorted({str(entry.get('event', {}).get('type') or entry.get('event', {}).get('event')
                        or entry.get('event_type') or 'unknown') for entry in shown})
    options = "".join(f"<option value='{text(kind)}'>{text(kind)}</option>" for kind in types)
    search = ("<div class='trace-filters'><label>Search captured events "
              "<input type='search' placeholder='Tool, command, path or error' oninput='filterTrace(this)'></label> "
              "<label>Event type <select data-event-kind onchange='filterTrace(this)'><option value=''>All types</option>"
              + options + "</select></label><span data-event-count aria-live='polite'></span></div>")
    git_html = ""
    recovery_html = ""
    recovery = trace.get("recovery")
    follow = trace.get("follow")
    if isinstance(recovery, dict):
        recovered = recovery.get("events", [])
        if not isinstance(recovered, list):
            recovered = []
        original = [entry.get("event") for entry in events]
        common = 0
        for before, after in zip(original, recovered):
            if before is None or before != after:
                break
            common += 1
        aligned = common == min(len(original), len(recovered))
        visible = recovered[common:] if aligned else recovered
        overlap = (f"{common} events match the original trace and are not repeated. " if aligned else
                   "Event overlap could not be matched reliably; the replay is shown separately and may overlap. ")
        recovered_rows = "".join(f"<li><details data-detail='{text(prefix)}-recovered-{index + (common if aligned else 0)}'><summary>Recovered event {index + 1 + (common if aligned else 0)}</summary>"
                                 f"<pre>{syntax_text(json.dumps(item, ensure_ascii=False, indent=2), 'json')}</pre></details></li>"
                                 for index, item in enumerate(visible))
        follow_text = (f"Replacement monitor: {text(follow.get('phase'))}; heartbeat: {text(observed_time(follow.get('heartbeat_at')))}. "
                       if isinstance(follow, dict) else "")
        recovery_html = (f"<details data-detail='{text(prefix)}-recovery'><summary>Recovered stdout · {len(recovered)} events</summary>"
                         f"<p>Original monitor PID: {text(recovery.get('monitor_pid') or 'unknown')}; "
                         f"last heartbeat: {text(observed_time(recovery.get('last_heartbeat_at')))}; first recovery: {text(observed_time(recovery.get('detected_at')))}; last replay: {text(observed_time(recovery.get('updated_at')))}. "
                         f"Bytes: {text(recovery.get('recovered_to'))}/{text(recovery.get('source_size'))}; "
                         f"unparsed lines: {text(recovery.get('unparsed_lines'))}; truncated events: {text(recovery.get('truncated_events'))}. "
                         f"Last saved stdout read offset (not a durable parsing checkpoint): {text(recovery.get('previous_stdout_offset'))}; "
                         f"stderr bytes: {text(recovery.get('stderr_recovered_to'))}/{text(recovery.get('stderr_size'))}, "
                         f"last saved read offset: {text(recovery.get('previous_stderr_offset'))}. "
                         f"{follow_text}{overlap}Worker status and output not present in the saved streams are unknown.</p>"
                         f"<details data-detail='{text(prefix)}-ranges'><summary>Unparsed or truncated byte ranges</summary>"
                         f"<pre>{syntax_text(json.dumps(recovery.get('uncertain_ranges', []), ensure_ascii=False, indent=2), 'json')}</pre>"
                         f"<p>Additional ranges omitted: {text(recovery.get('ranges_omitted', 0))}. "
                         f"Unscanned stdout bytes: {text(recovery.get('unread_bytes', 0))}.</p></details>"
                         f"<ol>{recovered_rows}</ol><details data-detail='{text(prefix)}-stderr'><summary>Recovered stderr</summary>"
                         f"<pre>{text(recovery.get('stderr_text') or 'No stderr captured.')}</pre></details></details>")
    if trace["git"]:
        sections = trace["git"].get("sections", {})
        pieces = []
        for key, title in (("status", "Worktree status"), ("committed", "Committed diff from base"),
                           ("staged", "Staged diff"), ("unstaged", "Unstaged diff"),
                           ("untracked", "Untracked paths")):
            section = sections.get(key, {})
            suffix = " · truncated" if section.get("truncated") else ""
            content = section.get("error") or section.get("text") or "No changes."
            pieces.append(f"<details data-detail='{text(prefix)}-git-{text(key)}'><summary>{text(title + suffix)}</summary><pre>{syntax_text(content, 'diff') if key in ('committed', 'staged', 'unstaged') else text(content)}</pre></details>")
        for index, item in enumerate(trace["git"].get("untracked_files", [])):
            suffix = " · truncated" if item.get("truncated") else ""
            content = item.get("error") or item.get("note") or item.get("text") or "Empty file."
            language = str(item.get('path', '')).rsplit('.', 1)[-1]
            pieces.append(f"<details data-detail='{text(prefix)}-untracked-{index}'><summary>Untracked: {text(item.get('path', 'unknown') + suffix)}</summary>"
                          f"<pre tabindex='0' aria-label='Untracked file content'>{code_text(content, language)}</pre></details>")
        git_html = (f"<details id='{text(prefix)}-git' data-detail='{text(prefix)}-git'><summary>Git evidence · base {text(trace['git'].get('base', 'unknown'))}</summary>"
                    + "".join(pieces) + "</details>")
    full_link = f"<p><a href='{text(full_url)}'>Open full live timeline</a></p>" if full_url else ""
    return ("<section class='trace-panel'><button type='button' class='trace-open' data-open-trace>Open expanded trace</button>"
            "<div class='trace-content'><p>Provider events and Git evidence may omit activity. Redaction is best effort; "
            "trace can contain sensitive data.</p>" + notices + full_link + search + body + recovery_html + git_html + "</div></section>")


def render_investigation(trace, run, allowed_files, workspace, prefix, *, full_url=""):
    if trace is None:
        return ""
    activities, sessions, elapsed, covered, flags = analyze_trace(trace, run, allowed_files, workspace)
    events = trace["events"]
    status = trace["status"]
    if not events and not trace.get("git") and not trace.get("recovery"):
        return ""

    def evidence(ref):
        target = f"{prefix}-git" if ref == "git" else f"{prefix}-event-{ref}"
        label = "Git evidence" if ref == "git" else f"Event {ref + 1}"
        return f"<a data-worker-evidence='{text(target)}' href='{text(full_url)}#{text(target)}'>{label}</a>"

    def metrics(usage, *, show_missing=False):
        measures = []
        for key, label in MEASURES.items():
            if key in usage:
                number = usage[key]
                value = f"${number:,.6f}" if key.endswith("_usd") else f"{number:,}"
                measures.append(f"{label} {value}")
            elif show_missing:
                measures.append(f"{label} unavailable")
        return text(" · ".join(measures) or "Usage unavailable")

    def activity_row(item):
        refs = " · ".join(evidence(ref) for ref in dict.fromkeys((item.start, item.end)) if ref is not None)
        duration = f"{item.duration:.2f}s · {item.timing}" if item.duration is not None else "Duration unavailable"
        label = item.command or item.target
        action = f" · <code>{text(label[:240])}{'…' if len(label) > 240 else ''}</code>" if label else ""
        outcome = f" · {text(item.outcome)}" if item.outcome else ""
        return f"<li><strong>{text(item.label)}</strong>{action}{outcome} · {duration} · {refs}</li>"

    visible = activities[-40:] if full_url else activities
    children = defaultdict(list)
    for item in visible:
        if item.turn is not None:
            children[item.turn].append(item)
    turns = {item.start for item in visible if item.label == "Codex turn" and item.start is not None}
    rows = []
    for item in visible:
        if item.label == "Codex turn":
            refs = " · ".join(evidence(ref) for ref in (item.start, item.end) if ref is not None)
            duration = f" · {item.duration:.2f}s between received events" if item.duration is not None else ""
            detail = f"<ol>{''.join(activity_row(child) for child in children[item.start])}</ol>" if children[item.start] else ""
            marker = item.start if item.start is not None else item.end
            rows.append(f"<li><details data-detail='{text(prefix)}-turn-{marker}'>"
                        f"<summary>Codex turn · {metrics(item.usage)}{duration}</summary><p>{refs}</p>{detail}</details></li>")
        elif item.turn not in turns:
            rows.append(activity_row(item))
    shown_flags = flags[-40:] if full_url else flags
    signals = "".join(f"<li>{text(label)} · {' · '.join(evidence(ref) for ref in refs)}</li>" for label, refs in shown_flags)
    totals = metrics(run.get("usage", {}), show_missing=True)
    qualifier = " · partial" if run.get("usage_partial") else ""
    basis = run.get("usage", {}).get("estimate_basis")
    label = "Elapsed" if run.get("finished") is not None else "Elapsed through last heartbeat"
    clock = ("Elapsed time unavailable" if elapsed is None else
             f"{label} {elapsed:.2f}s · {covered:.2f}s inside paired tool intervals · {max(0, elapsed - covered):.2f}s outside paired tool intervals")
    coverage = " · ".join(label for key, label in (
        ("truncated", "trace truncated"), ("error", "trace read error"), ("telemetry_error", "capture error"),
        ("running", "capture in progress"), ("offline", "monitor offline"),
    ) if status.get(key))
    if not status.get("running") and not status.get("terminal_seen"):
        coverage = (coverage + " · " if coverage else "") + "terminal event unavailable"
    if trace.get("recovery"):
        coverage = (coverage + " · " if coverage else "") + "recovered events without timestamps are in Detailed worker trace"
    session = ""
    if sessions:
        ref, usage = sessions[-1]
        session = f"<p>Latest provider session result · {metrics(usage)} · {evidence(ref)}</p>"
    more = (f"<p><a href='{text(full_url)}'>See all {len(activities)} activities and {len(flags)} signals</a></p>"
            if full_url and (len(visible) < len(activities) or len(shown_flags) < len(flags)) else "")
    git_coverage = "<p>Git path capture was partial.</p>" if (trace.get("git") or {}).get("paths_partial") else ""
    if isinstance(allowed_files, list) and allowed_files:
        scope = ("<details><summary>Allowed Files at launch</summary><ul>"
                 + "".join(f"<li><code>{text(path)}</code></li>" for path in allowed_files) + "</ul></details>")
    elif allowed_files == []:
        scope = "<p>No explicit Allowed Files captured at launch.</p>"
    else:
        scope = "<p>Launch-time Allowed Files unavailable for this attempt.</p>"
    return (
        f"<details class='worker-investigation' data-detail='{text(prefix)}-investigation'>"
        f"<summary>Attempt investigation · {len(activities)} activities · {len(flags)} signals</summary>"
        f"<p>Attempt usage · {totals}{qualifier}</p>"
        + (f"<p>Estimate basis · {text(basis)}</p>" if basis else "")
        + f"<p>{clock}</p><p>Paired intervals use monitor receive times and count overlap once. "
          "Time outside those intervals has no tool attribution. Usage and costs belong to turns or sessions.</p>"
        + (f"<p>Coverage · {text(coverage)}</p>" if coverage else "")
        + session + git_coverage + scope
        + (f"<h4>Investigate</h4><ul class='worker-events'>{signals}</ul>" if signals else "")
        + (f"<h4>Activity</h4><ol class='worker-events'>{''.join(rows)}</ol>" if rows else "<p>No supported activity events captured.</p>")
        + more + "</details>"
    )


def render_run(run, handoff, *, live, incomplete=False, runtime=None, workspace=None):
    elapsed = f" · {run['finished'] - run['started']:.1f}s" if run["finished"] is not None else ""
    exit_code = f" · exit {run['exit_code']}" if run["exit_code"] is not None else ""
    configuration = " / ".join(run_labels(run, handoff))
    metrics = usage_summary([run])
    if not any(key.endswith("_usd") for key in run["usage"]) and metrics != "Usage and cost unavailable":
        metrics += " · Cost unavailable"
    basis = run["usage"].get("estimate_basis")
    estimate = f"<p>Estimate basis {text(basis)}</p>" if basis else ""
    capture = "<p>Telemetry capture may be incomplete.</p>" if incomplete else ""
    events = run["events"]
    timeline = ""
    if events:
        note = ""
        if len(events) > EVENT_LIMIT:
            note = f"<p>Showing the latest {EVENT_LIMIT} events.</p>"
        all_events = f"<p><a href='/worker-events?{urlencode({'run': run['id']})}'>Full timeline</a></p>" if live else ""
        timeline = (
            f"<details data-detail='run-{run['id']}-events'><summary>Worker timeline</summary>"
            f"{event_list(reversed(events[:EVENT_LIMIT]))}{note}{all_events}</details>"
        )
    trace = run.get("trace")
    if trace is not None and runtime and runtime.get("phase") in ("starting", "running"):
        heartbeat = runtime.get("last_heartbeat_at")
        if type(heartbeat) in (int, float) and time() - heartbeat >= 30:
            trace["status"].update(running=False, offline=True, last_heartbeat_at=heartbeat)
    trace_prefix = f"run-{run['id']}"
    full_url = '/worker-events?' + urlencode({'run': run['id']}) if live else ""
    investigation = render_investigation(trace, {**run, "observed_until": (runtime or {}).get("last_heartbeat_at")},
                                         handoff.get("allowed_files_at_launch"), workspace, trace_prefix, full_url=full_url)
    detailed = (f"<details data-detail='run-{run['id']}-trace'><summary>Detailed worker trace</summary>"
                f"{trace_evidence(trace, limit=40 if live else None, prefix=trace_prefix, full_url='/worker-events?' + urlencode({'run': run['id']}) if live else None)}"
                "</details>"
                if trace is not None else "")
    return (
        f"<p>{text(configuration)}</p>"
        f"<p>Process {text(run['phase'])}{elapsed}{exit_code}</p>"
        f"<p>{text(metrics)}</p>{estimate}{capture}{investigation}{timeline}{detailed}"
    )


def render_ticket_totals(runs, attempts):
    if not runs:
        return "<p class='empty-message'>No monitored attempts yet. Start a worker with bb run to collect usage and outcomes.</p>"
    counts = {result: sum(handoff["result"] == result for handoff, _ in attempts)
              for result in ("PASS", "FAIL", "BLOCKED")}
    outcomes = " · ".join(f"{count} {result}" for result, count in counts.items() if count)
    duration = sum(run["finished"] - run["started"] for run in runs if run["finished"] is not None)
    return (
        f"<p>{len(runs)}/{len(attempts)} monitored · {duration:.1f}s recorded"
        f"{' · ' + outcomes if outcomes else ''}</p>"
        f"<p>{text(usage_summary(runs, coverage=True, population=len(attempts)))}</p>"
    )


def ticket_label(ticket, field):
    value = ticket.get(field)
    value = value.strip().casefold() if isinstance(value, str) and value.strip() else "unclassified"
    if field == "difficulty":
        return {"small": "easy", "normal": "medium", "large": "hard"}.get(value, value)
    return value


def render_comparison(tickets, attempts, runs, *, unavailable=False, live=False, since=None, until=None, policy=None):
    if unavailable:
        return "<p>Worker telemetry unavailable.</p>"
    groups = defaultdict(list)
    completed_cost = {"reported_cost_usd": [], "estimated_cost_usd": []}
    merged_count = 0
    for ticket_id, handoffs in attempts.items():
        ticket = tickets[ticket_id]
        ticket_runs = []
        for handoff, _ in handoffs:
            run = runs.get((ticket_id, handoff["attempt"]))
            ticket_runs.append(run)
            day = datetime.fromtimestamp(run["started"], timezone.utc).date() if run else None
            if run and (since is None or day >= since) and (until is None or day <= until):
                key = (*run_labels(run, handoff), ticket_label(ticket, "type"), ticket_label(ticket, "difficulty"))
                groups[key].append((run, handoff, ticket_id))
        if ticket.get("merge"):
            merged_count += 1
            for key in completed_cost:
                if ticket_runs and all(run and key in run["usage"] and not run["usage_partial"] for run in ticket_runs):
                    completed_cost[key].append(sum(run["usage"][key] for run in ticket_runs))
    if not runs:
        return "<p class='empty-message'>No monitored attempts yet. Ticket performance will appear as workers report data.</p>"
    from workflow_performance import ticket_metrics
    ticket_data = ticket_metrics(tickets, attempts, runs, policy=policy)
    recent_since = (datetime.now(timezone.utc).date() - timedelta(days=ticket_data["thresholds"]["recent_days"] - 1)).isoformat()
    filters_ticket = ""
    for field, title in (("type", "Ticket type"), ("domain", "Work domain"), ("difficulty", "Difficulty"), ("provider", "Provider")):
        values = sorted({item[field] for item in ticket_data["groups"]})
        choices = "".join(f"<option value='{text(value)}'>{text(value)}</option>" for value in values)
        filters_ticket += f"<label>{title} <select data-perf-filter='{field}'><option value=''>All</option>{choices}</select></label>"
    ticket_view = (f"<section id='ticket-performance' data-performance='{text(json.dumps(ticket_data, ensure_ascii=False))}'>"
                   "<h3>Ticket leaderboard</h3>"
                   "<p class='panel-note'>Ticket-level results; select a comparable type, domain and difficulty to rank. "
                   "Needs work is provisional. Multiple configurations and missing identities are excluded; requested model or effort is not proof of actual use.</p>"
                   f"<div class='worker-filters'>{filters_ticket}"
                   f"<label>From (UTC) <input type='date' data-perf-since value='{recent_since}'></label>"
                   "<label>Through (UTC) <input type='date' data-perf-until></label>"
                   "<label>Rank by <select data-perf-mode><option value='cost'>Cost</option><option value='quality'>Quality</option>"
                   "<option value='time'>Time</option></select></label>"
                   "<label>Cost basis <select data-perf-basis><option value='estimated_cost'>Estimated</option>"
                   "<option value='reported_cost'>CLI reported</option></select></label></div>"
                   "<p class='panel-note' data-perf-notice aria-live='polite'></p>"
                   "<details data-mixed-details><summary>Tickets using multiple configurations</summary><div data-perf-mixed></div></details>"
                   "<div class='performance-charts'><section class='performance-chart'><h4>Quality vs cost</h4>"
                   "<p class='panel-note'>Compare completion or first-pass rate with median cost; point size reflects sample size.</p>"
                   "<label>Quality measure <select data-perf-y><option value='completion_rate'>Completion rate</option>"
                   "<option value='first_pass_rate'>First-pass rate</option></select></label>"
                   "<div data-perf-scatter></div></section><section class='performance-chart'><h4>Compare effort</h4>"
                   "<label>Provider / model <select data-perf-model></select></label><div data-perf-efforts></div></section></div>"
                   "<div class='worker-table'><table aria-label='Ticket-level model leaderboard'><thead><tr>"
                   "<th>Rank</th><th>Provider / model / effort</th><th>Completed</th><th>First pass</th>"
                   "<th>Median cost</th><th>Median elapsed to Done</th><th>Sample and coverage</th><th>Evidence</th>"
                   "</tr></thead><tbody data-perf-rows></tbody></table></div></section>")
    cost_text = []
    for key, values in completed_cost.items():
        if values:
            cost_text.append(f"{MEASURES[key]} per merged ticket, all time ${sum(values) / len(values):.6f} "
                             f"({len(values)}/{merged_count} merged tickets covered)")
    rows = []
    for (provider, model, effort, kind, difficulty), group in sorted(groups.items()):
        verdicts = [handoff["result"] for _, handoff, _ in group]
        returned = sum(bool(handoff.get("review")) for _, handoff, _ in group)
        retries = sum(handoff["attempt"] > 1 for _, handoff, _ in group)
        quota_blocks = sum(handoff["result"] == "BLOCKED" and run["phase"] == "rate_limited"
                           for run, handoff, _ in group)
        quota_label = f" ({quota_blocks} rate limited)" if quota_blocks else ""
        outcomes = " · ".join(f"{number} {label}" for number, label in (
            (verdicts.count("PASS"), "pass"), (verdicts.count("FAIL"), "fail"),
            (verdicts.count("BLOCKED"), "blocked" + quota_label), (verdicts.count(None), "pending"),
            (returned, "returned"),
        ) if number)
        first = [handoff for _, handoff, _ in group if handoff["attempt"] == 1 and handoff["result"]]
        first_pass = sum(handoff["result"] == "PASS" and not handoff.get("review") for handoff in first)
        rate = f"{first_pass}/{len(first)} ({first_pass / len(first):.0%})" if first else "No judged first attempt"
        durations = sorted(run["finished"] - run["started"] for run, _, _ in group if run["finished"] is not None)
        timing = f"{median(durations):.1f}s / {durations[ceil(len(durations) * .9) - 1]:.1f}s" if durations else "—"
        links = " · ".join(
            f"<a href='#attempt-{text(ticket_id)}-{handoff['attempt']}'>{text(ticket_id)} H-{handoff['attempt']}</a>"
            for _, handoff, ticket_id in group
        )
        rows.append(
            f"<tr data-provider='{text(provider)}' data-type='{text(kind)}' data-difficulty='{text(difficulty)}'>"
            f"<th scope='row' class='configuration'><strong>{text(model)}</strong>"
            f"<small>{text(provider)} · {text(effort)}</small></th>"
            f"<td>{text(kind)} / {text(difficulty)}</td>"
            f"<td>{len(group)} attempts · {len({item[2] for item in group})} tickets · {retries} retries</td>"
            f"<td>{outcomes}</td>"
            f"<td>{rate}</td><td>{timing}</td>"
            f"<td class='usage-column'>{text(usage_summary([run for run, _, _ in group], coverage=True))}</td>"
            f"<td><details><summary>Attempts</summary>{links}</details></td></tr>"
        )
    filters = ""
    for name, label, position in (("provider", "Provider", 0), ("type", "Ticket type", 3), ("difficulty", "Difficulty", 4)):
        options = "".join(f"<option>{text(option)}</option>" for option in sorted({key[position] for key in groups}))
        filters += (f"<label>{label} <select data-filter='{name}'>"
                    f"<option value=''>All</option>{options}</select></label>")
    dates = ""
    if live:
        clear_dates = "<button name='clear-dates' value='1'>Clear attempt dates</button>" if since or until else ""
        dates = (
            "<form class='worker-filters' method='get' action='/#performance' data-attempt-dates>"
            f"<label>Attempt from (UTC) <input type='date' name='since' value='{since or ''}'></label>"
            f"<label>Attempt through (UTC) <input type='date' name='until' value='{until or ''}'></label>"
            f"<button type='submit'>Apply attempt dates</button>{clear_dates}</form>"
        )
    empty = "<p class='empty-message'>No monitored attempts in this date range.</p>" if not groups else ""
    cost = f"<p>{text(' · '.join(cost_text))}</p>" if cost_text else ""
    return (
        "<div id='worker-comparison'>"
        f"{ticket_view}<details class='legacy-performance'><summary>Attempt-level telemetry</summary>"
        "<p class='panel-note'>Monitored attempts only. First-pass rate counts passes without requested changes, "
        "out of all judged first attempts.</p>"
        f"{cost}{dates}{empty}<div class='worker-filters'>{filters}</div>"
        "<div class='worker-table'><table aria-label='Compare worker performance'>"
        "<thead><tr><th>Model / Provider / Effort</th><th>Ticket type / Difficulty</th><th>Sample</th>"
        "<th>Outcomes</th><th>First-pass rate</th><th>Median / p90</th><th>Usage and cost</th><th>Evidence</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        "<p id='no-performance-matches' class='empty-message' hidden>No configurations match these filters.</p></details></div>"
    )


def render_timeline(root, run_id, page):
    if not database_path(root).exists():
        return None
    with read_connection(root) as conn:
        conn.row_factory = sqlite3.Row
        conn.row_factory = sqlite3.Row
        run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not run:
            return None
        page_size = 100
        events = conn.execute(
            """SELECT at, kind, detail FROM events WHERE run_id = ? ORDER BY sequence
               LIMIT ? OFFSET ?""", (run_id, page_size + 1, page_size * (page - 1)),
        ).fetchall()
    handoff = f"{text(run['ticket_id'])} H-{run['attempt']}"
    pages = []
    if page > 1:
        pages.append(f"<a href='?run={run_id}&amp;page={page - 1}'>Previous</a>")
    if len(events) > page_size:
        pages.append(f"<a href='?run={run_id}&amp;page={page + 1}'>Next</a>")
    body = event_list(events[:page_size]) if events else "<p>No events on this page.</p>"
    trace = read_trace(root, run["ticket_id"], run["attempt"])
    prefix = f"run-{run_id}"
    handoff_path = attempt_path(root, run["ticket_id"], run["attempt"])
    try:
        attempt, _ = read_record(handoff_path)
    except (OSError, WorkflowError):
        attempt = {}
    try:
        runtime = read_runtime(handoff_path) or {}
    except (OSError, ValueError):
        runtime = {}
    workspace = root / ".worktrees" / run["ticket_id"] / f"H-{run['attempt']}"
    run = dict(run)
    run["usage"] = json.loads(run["usage"])
    run["observed_until"] = runtime.get("last_heartbeat_at")
    investigation = render_investigation(trace, run, attempt.get("allowed_files_at_launch"), workspace, prefix)
    detailed = trace_evidence(trace, prefix=prefix)
    return (
        "<!doctype html><html lang='en'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{handoff} · Worker timeline</title>"
        "<style>:root{color-scheme:dark}body{background:#101315;color:#edf1ec;font:15px/1.55 system-ui;margin:0}"
        "body>header{background:#171c1e;border-bottom:1px solid #323b3d;padding:26px 16px}"
        "body>header>div,body>main{max-width:64rem;margin:auto}"
        "h1{margin:8px 0 0;font-size:clamp(25px,5vw,40px);letter-spacing:-.045em}body>main{padding:20px 16px}"
        "a{color:#d4f36b;text-underline-offset:.2em}"
        "body>main ol{padding:10px 16px 10px 40px;margin:0 0 16px;background:#171c1e;border:1px solid #323b3d;border-radius:7px}"
        "body>main li{padding:7px 0;border-bottom:1px solid #323b3d;overflow-wrap:anywhere}body>main li:last-child{border:0}"
        "body>main pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:30rem;overflow:auto}summary{cursor:pointer}"
        "time{color:#a1acad;font:500 12px ui-monospace,monospace}"
        f"a:focus-visible{{outline:2px solid #d4f36b;outline-offset:3px}}{SYNTAX_CSS}{HIGHLIGHT_CSS}{VIEWER_CSS}</style>"
        f"<header><div><a href='/#attempt-{text(run['ticket_id'])}-{run['attempt']}'>← Back to {handoff}</a>"
        f"<h1>Worker timeline</h1></div></header><main>{investigation}<h2>Detailed trace</h2>{detailed}<h2>Summary events</h2>{body}"
        f"<nav aria-label='Timeline pages'>{' · '.join(pages)}</nav></main>{highlight_script()}</html>"
    ).replace("<pre>", "<pre tabindex='0'>")
