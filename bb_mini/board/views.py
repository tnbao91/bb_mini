"""Read worker telemetry and summarize monitored handoffs for the Board."""

from datetime import datetime, timedelta, timezone
from html import escape
import json
import re
import sqlite3
from time import time
from urllib.parse import urlencode

from bb_mini.board import ASSETS
from bb_mini.workers.audit import REQUEST_HEADER, TOOL_HEADER, load_audit, request_rows, summary_lines, tool_rows
from bb_mini.workers.monitor import STALE_SECONDS, read_runtime
from bb_mini.workers.telemetry import EVENT_LIMIT, TOKEN_KEYS, database_path, read_connection
from bb_mini.workers.trace import read_trace
from bb_mini.workers.investigation import analyze_trace
from bb_mini.performance import DEFAULT_POLICY, recommendations, run_rows, ticket_metrics
from bb_mini.store import WorkflowError, attempt_path, read_record

STEP_NAMES = {"command_execution": "Command", "file_change": "File change", "mcp_tool_call": "MCP tool", "web_search": "Web search",
              "collab_tool_call": "Subagent", "run_command": "Command", "Bash": "Command"}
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
                 ".hljs-deletion{color:#f3a5a5}")


THEME_CONTROL = ("<button type='button' class='theme-toggle icon-button' data-theme-toggle "
                 "aria-pressed='true' aria-label='Dark theme' title='Switch light or dark theme' hidden>"
                 "<span class='theme-label' aria-hidden='true'>Theme</span></button>")


def theme_script():
    source = (ASSETS / "board_theme.js").read_text(encoding="utf-8")
    return f"<script>{source}</script>"


def design_css():
    return (ASSETS / "board_design.css").read_text(encoding="utf-8")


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
    source = (ASSETS / "vendor/highlight.min.js").read_text(encoding="utf-8")
    viewer = (ASSETS / "board_viewer.js").read_text(encoding="utf-8")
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


def local_time(value, *, date=False):
    """A time that the page shows in the browser's time zone. UTC stays when scripts are off."""
    at = datetime.fromtimestamp(value, tz=timezone.utc)
    return f"<time data-local{'=date' if date else ''} datetime='{at.isoformat()}'>{at:{'%Y-%m-%d ' if date else ''}%H:%M:%S} UTC</time>"


def observed_time(value):
    """A recorded time as HTML."""
    try:
        return local_time(value, date=True) if type(value) in (int, float) else "unknown"
    except (OSError, OverflowError, ValueError):
        return "unknown"


INLINE_MARKDOWN = re.compile(r"`([^`\n]+)`|\[([^\]\n]+)\]\((https?://[^\s)]+)\)|\*\*([^*\n]+)\*\*")


def inline_markdown(value):
    parts, end = [], 0
    for match in INLINE_MARKDOWN.finditer(value):
        parts.append(text(value[end:match.start()]))
        code, label, url, strong = match.groups()
        parts.append(f"<code>{text(code)}</code>" if code else f"<strong>{text(strong)}</strong>" if strong else
                     f"<a href='{text(url)}' rel='noreferrer'>{text(label)}</a>")
        end = match.end()
    return "".join(parts) + text(value[end:])


def markdown_html(value):
    """Render headings, lists, paragraphs and code fences. Anything else stays readable as plain text."""
    output, paragraph, tag, fence = [], [], None, None

    def flush(next_tag=None):
        nonlocal tag
        if paragraph:
            output.append(f"<p>{'<br>'.join(paragraph)}</p>")
            paragraph.clear()
        if tag and tag != next_tag:
            output.append(f"</{tag}>")
        if next_tag and tag != next_tag:
            output.append(f"<{next_tag}>")
        tag = next_tag

    for line in value.splitlines():
        if fence is not None:
            if line.strip().startswith("```"):
                output.append(f"<pre>{code_text(chr(10).join(fence[1]), fence[0])}</pre>")
                fence = None
            else:
                fence[1].append(line)
            continue
        heading = re.match(r"#{1,6}\s+(.+)", line)
        item = re.match(r"\s*(?:([-*+])|\d+[.)])\s+(.*)", line)
        if line.strip().startswith("```"):
            flush()
            fence = (line.strip()[3:].strip(), [])
        elif heading:
            flush()
            output.append(f"<h4>{inline_markdown(heading[1])}</h4>")
        elif item:
            flush("ul" if item[1] else "ol")
            content = re.sub(r"^\[( |x|X)\] ", lambda mark: "☐ " if mark[1] == " " else "☑ ", item[2])
            output.append(f"<li>{inline_markdown(content)}</li>")
        elif line.strip():
            if tag:
                flush()
            paragraph.append(inline_markdown(line.strip()))
        else:
            flush()
    if fence is not None:
        output.append(f"<pre>{code_text(chr(10).join(fence[1]), fence[0])}</pre>")
    flush()
    return "".join(output)


def short_count(value):
    return f"{value / 1e6:.1f}M" if value >= 1e6 else f"{value / 1e3:.0f}K" if value >= 1e3 else str(value)


def short_time(value):
    return f"{value:.0f}s" if value < 90 else f"{value / 60:.0f} min" if value < 5400 else f"{value / 3600:.1f} h"


def short_cost(value):
    return f"${value:.3f}" if value < 0.1 else f"${value:.2f}"


def run_labels(run, handoff):
    provider = handoff.get("provider")
    if provider:
        provider = provider if provider == run.get("provider") else f"{provider} (requested)"
    elif run.get("provider"):
        provider = f"{run['provider']} ({run['cli']} CLI)" if run.get("cli") else run["provider"]
    else:
        provider = "Unknown provider"
    model = run["model"] or "Unknown model"
    effort = run["effort"] or "Unknown effort"
    if run["model"] and not run["model_reported"]:
        model += " (launch flag)" if run.get("model_pinned") else " (requested)"
    if run["effort"] and not run["effort_reported"]:
        effort += " (launch flag)" if run.get("effort_pinned") else " (requested)"
    return provider, model, effort


def evidence_link(value):
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        return f"<a href='{text(value)}' rel='noreferrer'>{text(value)}</a>"
    return text(value)


def event_list(events):
    items = []
    for event in events:
        detail = f" · {text(event['detail'])}" if event["detail"] else ""
        items.append(f"<li>{local_time(event['at'])} · {text(event['kind'])}{detail}</li>")
    return "<ol class='worker-events'>" + "".join(items) + "</ol>"


def monitor_summary(events, prefix, *, note="", navigation="", expanded=False):
    if not events and not navigation:
        return ""
    return (f"<details class='monitor-summary' id='{text(prefix)}-monitor' "
            f"data-detail='{text(prefix)}-monitor'{' open' if expanded else ''}>"
            "<summary>Monitor summary</summary>"
            + (f"<p>{text(note)}</p>" if note else "")
            + (event_list(events) if events else "<p>No monitor events on this page.</p>")
            + navigation + "</details>")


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
        when = local_time(entry.get("received_at", 0))
        payload = json.dumps(event, ensure_ascii=False, indent=2) if event else (
            "Event exceeded capture limit. Preview:\n" + str(entry.get("preview", "")))
        label = f"{when} · {text(f'{kind} {subtype} {action}{outcome}')}"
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
        items.append(f"<li data-event-type='{text(kind)}'><details id='{text(key)}' data-detail='{text(key)}'><summary>{label}</summary>"
                     f"{provenance}{command_view}{snippets}<pre tabindex='0' aria-label='Event JSON'>{syntax_text(payload, 'json') if event else text(payload)}</pre></details></li>")
    return "<ol class='worker-events trace-events'>" + "".join(items) + "</ol>"


def trace_evidence(trace, *, limit=None, prefix="trace", full_url=None, monitor=""):
    if trace is None:
        return monitor or "<p>No worker activity recorded for this attempt.</p>"
    status = trace["status"]
    notes = []
    if status.get("running"):
        notes.append("The worker is still running. Code changes are recorded when it exits.")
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
    notices = "".join(f"<p>{item}</p>" for item in [*notes, note] if item)
    body = trace_event_list(shown, prefix, len(events) - len(shown)) if shown else "<p>No detailed events captured.</p>"
    types = sorted({str(entry.get('event', {}).get('type') or entry.get('event', {}).get('event')
                        or entry.get('event_type') or 'unknown') for entry in shown})
    options = "".join(f"<option value='{text(kind)}'>{text(kind)}</option>" for kind in types)
    search = ("<div class='trace-filters'><label>Search events "
              "<input type='search' placeholder='Tool, command, path, or error' oninput='filterTrace(this)'></label> "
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
        follow_text = (f"Replacement monitor: {text(follow.get('phase'))}; heartbeat: {observed_time(follow.get('heartbeat_at'))}. "
                       if isinstance(follow, dict) else "")
        recovery_html = (f"<details data-detail='{text(prefix)}-recovery'><summary>Recovered stdout · {len(recovered)} events</summary>"
                         f"<p>Original monitor PID: {text(recovery.get('monitor_pid') or 'unknown')}; "
                         f"last heartbeat: {observed_time(recovery.get('last_heartbeat_at'))}; first recovery: {observed_time(recovery.get('detected_at'))}; last replay: {observed_time(recovery.get('updated_at'))}. "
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
        git_html = (f"<details id='{text(prefix)}-git' data-detail='{text(prefix)}-git'><summary>Code changes</summary>"
                    f"<p class='panel-note'>Compared with base commit <code>{text(str(trace['git'].get('base', 'unknown'))[:12])}</code> when the worker exited.</p>"
                    + "".join(pieces) + "</details>")
    full_link = f"<p><a href='{text(full_url)}'>Open full activity log</a></p>" if full_url else ""
    # Show the evidence when nothing else on the page can, such as after a monitor crash.
    return (f"{git_html}{recovery_html}<details data-detail='{text(prefix)}-activity'><summary>Raw events</summary>"
            f"<div class='trace-content'>{notices}{full_link}{search}{body}{monitor}"
            "<p class='panel-note'>Secrets are redacted on a best-effort basis. CLIs may not report every action.</p></div></details>")


def render_investigation(trace, run, allowed_files, workspace, prefix, *, full_url=""):
    if trace is None:
        return ""
    activities, sessions, elapsed, covered, flags = analyze_trace(trace, run, allowed_files, workspace)
    events = trace["events"]
    status = trace["status"]
    if not events and not trace.get("git") and not trace.get("recovery"):
        return ""

    def evidence(ref, short=False):
        target = f"{prefix}-git" if ref == "git" else f"{prefix}-event-{ref}"
        label = "Code changes" if ref == "git" else f"#{ref + 1}" if short else f"Event {ref + 1}"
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
        refs = " ".join(evidence(ref, short=True) for ref in dict.fromkeys((item.start, item.end)) if ref is not None)
        duration = f"<span title='{text(item.timing)}'>{item.duration:.1f}s</span>" if item.duration is not None else "—"
        label = item.command or item.target
        for folder in folders:
            label = label.replace(folder, "")
        # Codex wraps every command in a login shell.
        label = re.sub(r"^/bin/(?:ba|z)?sh -lc '([^']*)'$", r"\1", label)
        action = f"<code>{text(label[:240])}{'…' if len(label) > 240 else ''}</code>" if label else ""
        failed = bool(item.failure) or re.search(r"error|fail|exit [1-9]", item.outcome or "")
        outcome = "" if item.outcome in (None, "result received", "completed", "done", "exit 0") else text(item.outcome)
        return (f"<li{' class=failed' if failed else ''}><strong>{text(STEP_NAMES.get(item.label, item.label))}</strong><span>{action}</span>"
                f"<span class='step-outcome'>{outcome}</span><span class='step-time'>{duration}</span><span class='step-refs'>{refs}</span></li>")

    # Paths inside the worktree or .bb read better without the long absolute prefix. Raw events keep them.
    folders = [f"{workspace}/", f"{str(workspace).partition('/.worktrees/')[0]}/"] if workspace else []
    steps = [item for item in activities if item.label != "Codex turn"]
    turns = [item for item in activities if item.label == "Codex turn"]
    visible, shown_flags = (steps[-40:], flags[-40:]) if full_url else (steps, flags)
    rows = "".join(activity_row(item) for item in visible)
    signals = "".join(f"<li>{text(label)} {' '.join(evidence(ref) for ref in refs)}</li>" for label, refs in shown_flags)
    turn_rows = "".join(f"<li>Turn {number} · {metrics(item.usage)} {' '.join(evidence(ref) for ref in (item.start, item.end) if ref is not None)}</li>"
                        for number, item in enumerate(turns, 1))
    qualifier = " · partial" if run.get("usage_partial") else ""
    basis = run.get("usage", {}).get("estimate_basis")
    label = "total" if run.get("finished") is not None else "until the last heartbeat"
    clock = ("" if elapsed is None else
             f"<p class='panel-note'>{elapsed:.1f}s {label} · {covered:.1f}s in tools · {max(0, elapsed - covered):.1f}s model and overhead</p>")
    coverage = " · ".join(label for key, label in (
        ("truncated", "trace truncated"), ("error", "trace read error"), ("telemetry_error", "capture error"),
        ("offline", "monitor offline"),
    ) if status.get(key))
    if not status.get("running") and not status.get("terminal_seen"):
        coverage = (coverage + " · " if coverage else "") + "the CLI did not report a normal end"
    if trace.get("recovery"):
        coverage = (coverage + " · " if coverage else "") + "recovered events have no timestamps and are listed separately"
    if (trace.get("git") or {}).get("paths_partial"):
        coverage = (coverage + " · " if coverage else "") + "changed paths are incomplete"
    session = f"<p>Latest session result · {metrics(sessions[-1][1])} · {evidence(sessions[-1][0])}</p>" if sessions else ""
    more = (f"<p><a href='{text(full_url)}'>See all {len(steps)} steps and {len(flags)} signals</a></p>"
            if len(visible) < len(steps) or len(shown_flags) < len(flags) else "")
    if isinstance(allowed_files, list) and allowed_files:
        scope = "<p>Allowed Files at launch: " + ", ".join(f"<code>{text(path)}</code>" for path in allowed_files) + "</p>"
    elif allowed_files == []:
        scope = "<p>The ticket had no Allowed Files at launch.</p>"
    else:
        scope = "<p>Allowed Files at launch were not recorded for this attempt.</p>"
    return (
        (f"<h4>Worth checking</h4><ul class='signals'>{signals}</ul>" if signals else "")
        + "<h4>Steps</h4>" + clock
        + (f"<p class='panel-note'>Incomplete data: {text(coverage)}.</p>" if coverage else "")
        + (f"<ol class='steps'>{rows}</ol>" if rows else "<p>No steps captured.</p>")
        + more
        + f"<details data-detail='{text(prefix)}-investigation'><summary>How this was measured</summary>"
        + f"<p>Usage · {metrics(run.get('usage', {}), show_missing=True)}{qualifier}</p>"
        + (f"<p>Estimate basis · {text(basis)}</p>" if basis else "")
        + session + (f"<ul>{turn_rows}</ul>" if turn_rows else "") + scope
        + "<p>Tool time is measured between the start and finish events received by the monitor. Parallel tools count once.</p></details>"
    )


def render_run(run, handoff, *, incomplete=False):
    """The key figures of one attempt."""
    usage, audit = run["usage"], run.get("audit") or {}
    provider, model, effort = run_labels(run, handoff)
    known = [label for label in (provider, effort) if not label.startswith("Unknown")]
    facts = [("Model", model, " · ".join(known))]
    if run["finished"] is not None:
        facts.append(("Time", short_time(run["finished"] - run["started"]), ""))
    context, window = audit.get("context_tokens"), audit.get("context_window")
    if context:
        facts.append(("Context", short_count(context), f"{context / window:.0%} of {short_count(window)}" if window else ""))
    if "input_tokens" in usage:
        parts = [f"{short_count(usage[key])} {name}" for key, name in (("cache_read_tokens", "cache"), ("output_tokens", "output")) if key in usage]
        facts.append(("Tokens", short_count(usage["input_tokens"] + usage.get("output_tokens", 0)),
                      " · ".join(parts + (["partial"] if run["usage_partial"] else []))))
    cost = usage.get("reported_cost_usd", usage.get("estimated_cost_usd"))
    if run["finished"] is not None or cost is not None:
        facts.append(("Cost", "—" if cost is None else short_cost(cost),
                      "not reported" if cost is None else "" if "reported_cost_usd" in usage else "estimate"))
    if run["phase"] not in ("exited", "starting", "running") or run["exit_code"]:
        facts.append(("Process", run["phase"].replace("_", " "), f"exit {run['exit_code']}" if run["exit_code"] is not None else ""))
    items = "".join(f"<div><dt>{name}</dt><dd>{text(value)}</dd>{f'<dd><small>{text(note)}</small></dd>' if note else ''}</div>" for name, value, note in facts)
    return f"<dl class='run-facts'>{items}</dl>" + ("<p class='panel-note'>Telemetry capture may be incomplete.</p>" if incomplete else "")


def activity_placeholder(ticket, attempt):
    """Defer trace rendering on the live Board until the user opens it."""
    url = "/worker-activity?" + urlencode({"ticket": ticket, "attempt": attempt})
    return (f"<details class='worker-activity' data-detail='{text(ticket)}-{attempt}-deferred' data-fragment='{text(url)}'>"
            f"<summary>Worker activity</summary><p><a href='{text(url)}'>Open worker activity</a></p></details>")


def audit_table(title, header, rows):
    head = "".join(f"<th scope='col'>{text(cell)}</th>" for cell in header)
    body = "".join("<tr>" + "".join(f"<td>{text(cell)}</td>" for cell in row) + "</tr>" for row in rows)
    return (f"<h4>{text(title)}</h4><div class='audit-table'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"
            if rows else "")


def render_audit(audit, prefix):
    """Requests, tools, context and evidence state of one attempt."""
    facts = "".join(f"<dt>{text(label)}</dt><dd>{text(value)}</dd>" for label, value in summary_lines(audit))
    changed = [row["file"] for row in audit["files"] if row["state"] != "verified"]
    state = (f"Changed or missing evidence files: {', '.join(changed)}." if changed else
             f"{len(audit['files'])} evidence files match their recorded SHA-256." if audit["files"] else "No evidence manifest was recorded.")
    missing = "".join(f"<li>{text(note)}</li>" for note in audit["unavailable"])
    return (f"<details data-detail='{text(prefix)}-audit'><summary>Audit: usage, requests, and tools</summary><dl class='audit-facts'>{facts}</dl>"
            f"{audit_table('Model requests', REQUEST_HEADER, request_rows(audit))}{audit_table('Tools', TOOL_HEADER, tool_rows(audit))}"
            f"<p>{text(state)} Run <code>bb audit {text(audit['ticket'])} {audit['attempt']}</code> for the full record.</p>"
            f"{f'<h4>Not available</h4><ul>{missing}</ul>' if missing else ''}</details>")


def render_activity(root, ticket, handoff, run, runtime, *, live=False):
    """Render the investigation and captured events of one attempt."""
    runtime = runtime or {}
    workspace = root / handoff["worktree"] if handoff.get("worktree") else None
    allowed = handoff.get("allowed_files_at_launch")
    if run is None:
        trace = read_trace(root, ticket, handoff["attempt"])
        if trace is None:
            return "<p>No worker activity recorded for this attempt.</p>" if live else ""
        prefix = f"{ticket}-{handoff['attempt']}-offline"
        timing = {"started": runtime.get("started_at"), "finished": runtime.get("finished_at"),
                  "observed_until": runtime.get("last_heartbeat_at")}
        full_url = monitor = ""
        limit = None
    else:
        trace = run.get("trace")
        prefix = f"run-{run['id']}"
        timing = {**run, "observed_until": runtime.get("last_heartbeat_at")}
        full_url = "/worker-events?" + urlencode({"run": run["id"]}) if live else ""
        limit = EVENT_LIMIT if live else None
        if trace is not None and runtime.get("phase") in ("starting", "running"):
            heartbeat = runtime.get("last_heartbeat_at")
            if type(heartbeat) in (int, float) and time() - heartbeat >= STALE_SECONDS:
                trace["status"].update(running=False, offline=True, last_heartbeat_at=heartbeat)
        events = run["events"]
        monitor = monitor_summary(
            list(reversed(events[:EVENT_LIMIT])), prefix,
            note=f"Showing the latest {EVENT_LIMIT} monitor events." if len(events) > EVENT_LIMIT else "",
            navigation=f"<p><a href='{full_url}'>Open full activity log</a></p>" if full_url and trace is None else "",
            expanded=not (trace and trace["events"]),
        ) if events else ""
        if trace is None and not monitor:
            return "<p>No worker activity recorded for this attempt.</p>" if live else ""
    investigation = render_investigation(trace, timing, allowed, workspace, prefix, full_url=full_url)
    if run is not None:
        try:
            audit = load_audit(root, ticket, handoff["attempt"], run, rebuild=live)
            investigation += render_audit(audit, prefix) if audit else ""
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            investigation += "<p>CLI audit unavailable. Run <code>bb audit</code> for details.</p>"
    return investigation + trace_evidence(trace, limit=limit, prefix=prefix, full_url=full_url, monitor=monitor)


def usage_totals(runs):
    """The tokens and the cost of these runs, or None if unknown, and the number of runs with a known cost."""
    usages = [run["usage"] for run in runs]
    tokens = [usage["input_tokens"] + usage.get("output_tokens", 0) for usage in usages if "input_tokens" in usage]
    costs = [cost for usage in usages if (cost := usage.get("reported_cost_usd", usage.get("estimated_cost_usd"))) is not None]
    return sum(tokens) if tokens else None, sum(costs) if costs else None, len(costs)


def render_ticket_totals(runs, attempts):
    """What all attempts cost together. One attempt already shows its own figures."""
    if len(attempts) < 2 or not runs:
        return ""
    parts = [short_time(sum(run["finished"] - run["started"] for run in runs if run["finished"] is not None))]
    tokens, cost, known = usage_totals(runs)
    if tokens is not None:
        parts.append(f"{short_count(tokens)} tokens")
    if cost is not None:
        parts.append(short_cost(cost) + (f" (cost known for {known} of {len(attempts)})" if known < len(attempts) else ""))
    label = f"All {len(attempts)} attempts" if len(runs) == len(attempts) else f"{len(runs)} of {len(attempts)} attempts monitored"
    return f"<p class='panel-note'>{label}: {' · '.join(parts)}</p>"


def render_comparison(tickets, attempts, runs, *, unavailable=False, policy=None, catalog=None):
    if unavailable:
        return "<p>Worker telemetry unavailable.</p>"
    if not runs:
        return "<p class='empty-message'>No monitored attempts yet. Performance will appear as workers report data.</p>"
    recent = datetime.now(timezone.utc).date() - timedelta(days=(policy or DEFAULT_POLICY)["recent_days"] - 1)
    metrics = ticket_metrics(tickets, attempts, runs, policy=policy)
    rows = run_rows(tickets, attempts, runs)
    data = {"runs": rows, "groups": metrics["groups"],
            "recommendations": recommendations(ticket_metrics(tickets, attempts, runs, since=recent, policy=policy), catalog or {})}
    periods = "".join(f"<option value='{days}'{' selected' if days == 30 else ''}>{label}</option>"
                      for days, label in ((7, "Last 7 days"), (30, "Last 30 days"), (90, "Last 90 days"), ("", "All time")))
    filters = f"<select data-perf-period aria-label='Period'>{periods}</select>"
    kinds = sorted({f"{row['type']} / {row['domain']} / {row['difficulty']}" for row in rows})
    if len(kinds) > 1:
        choices = "".join(f"<option>{text(kind)}</option>" for kind in kinds)
        filters += f"<select data-perf-kind aria-label='Kind of work'><option value=''>All work</option>{choices}</select>"

    def table(label, headings, body):
        head = "".join(f"<th scope='col'>{heading}</th>" for heading in headings)
        return (f"<div class='worker-table perf-table'><table aria-label='{label}'><thead><tr>{head}</tr></thead>"
                f"<tbody data-perf-{body}></tbody></table></div>")

    limits, excluded = metrics["thresholds"], metrics["excluded"]
    method = "".join(f"<li>{line}</li>" for line in (
        "Model rows show the median of one run. Bars compare models within a column.",
        "Completed counts merged tickets among those merged, failed or returned for changes. "
        f"Tickets that used several models ({excluded['mixed']}) or unknown settings ({excluded['unknown_configuration']}) appear only under Runs.",
        "Context is what the main session held when it ended, with its share of the model's limit when the CLI reports one.",
        "Tokens is everything sent and written across all requests, so the same context counts each time it is sent. Cache is the part of it read from cache, usually at a lower price. Output is the part the model wrote.",
        "Cost comes from the CLI. Otherwise it is an estimate at the provider's standard API prices, not a bill or a subscription charge. A dash means unknown.",
        f"A model is recommended for one kind of work after {limits['evaluated']} judged tickets with known cost and a clear lead.",
    ))
    return (f"<div id='worker-comparison'><section id='ticket-performance' class='surface' data-performance='{text(json.dumps(data, ensure_ascii=False))}'>"
            f"<div class='perf-filters'>{filters}</div><p class='empty-message' data-perf-empty hidden>No runs in this selection.</p>"
            "<div data-perf-content><dl class='perf-totals' data-perf-totals></dl>"
            f"<h3>Models</h3>{table('Models', ('Model', 'Completed', 'Time', 'Context', 'Tokens', 'Cost'), 'models')}"
            f"<h3>Runs</h3>{table('Runs', ('Run', 'Model', 'Result', 'Time', 'Context', 'Tokens', 'Cost', 'Notes'), 'runs')}"
            "<button type='button' data-perf-more hidden></button></div>"
            "<p class='panel-note' data-perf-quota></p>"
            f"<details data-ranking-method><summary>About these numbers</summary><ul>{method}</ul></details></section></div>")


def render_timeline(root, run_id, page):
    if not database_path(root).exists():
        return None
    with read_connection(root) as conn:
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
    prefix = f"run-{run_id}"
    pages = []
    if page > 1:
        pages.append(f"<a href='?run={run_id}&amp;page={page - 1}#{prefix}-monitor'>Previous</a>")
    if len(events) > page_size:
        pages.append(f"<a href='?run={run_id}&amp;page={page + 1}#{prefix}-monitor'>Next</a>")
    navigation = f"<nav aria-label='Monitor summary pages'>{' · '.join(pages)}</nav>" if pages else ""
    trace = read_trace(root, run["ticket_id"], run["attempt"])
    monitor = monitor_summary(events[:page_size], prefix, navigation=navigation,
                              expanded=page > 1 or not (trace and trace["events"]))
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
    activity = trace_evidence(trace, prefix=prefix, monitor=monitor)
    return (
        "<!doctype html><html lang='en'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<meta name='theme-color' content='#161c2d'>"
        f"{theme_script()}<title>{handoff} · Worker activity</title>"
        f"<style>{design_css()}{SYNTAX_CSS}{HIGHLIGHT_CSS}</style><body class='timeline'>"
        f"<header><div><div class='timeline-heading'>"
        f"<a href='/#attempt-{text(run['ticket_id'])}-{run['attempt']}'>← Back to {handoff}</a>{THEME_CONTROL}</div>"
        f"<h1>Worker activity</h1></div></header><main>{investigation}{activity}</main>{highlight_script()}</body></html>"
    ).replace("<pre>", "<pre tabindex='0'>")
