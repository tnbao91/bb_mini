from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from bb_mini.board.server import render_attempt_activity, render_board, render_monitors, render_timeline, ticket_times
from bb_mini.board.views import code_text, markdown_html, syntax_text, trace_event_list, trace_evidence
from bb_mini.workers.monitor import process_start_marker
from bb_mini.store import load_attempts, ticket_label
from bb_mini.workers.telemetry import SCHEMA, claude_usage, launch_options, normalized_usage
from bb_mini.workers.monitor import worker_event
from bb_mini.workers.trace import redact
from tests.support import stub_provider_clis


CLI = Path(__file__).resolve().parents[1] / "bb"
setUpModule = stub_provider_clis


class ProviderFormatTests(unittest.TestCase):
    """Shapes recorded from codex-cli 0.180.0, Claude Code 2.1.358 and agy 1.6.5."""

    def test_input_tokens_include_cache_for_every_cli(self):
        codex = normalized_usage({"input_tokens": 33872, "cached_input_tokens": 27131, "cache_write_input_tokens": 0,
                                  "output_tokens": 53, "reasoning_output_tokens": 0}, "codex")
        self.assertEqual(codex, {"input_tokens": 33872, "cache_read_tokens": 27131, "cache_write_tokens": 0, "output_tokens": 53})
        agy = normalized_usage({"input_tokens": 19268, "output_tokens": 433, "thinking_tokens": 283,
                                "cache_read_tokens": 31363, "total_tokens": 19701}, "agy")
        self.assertEqual(agy, {"input_tokens": 50631, "cache_read_tokens": 31363, "output_tokens": 433})

    def test_claude_usage_counts_subagent_models(self):
        model = {"inputTokens": 4, "outputTokens": 224, "cacheReadInputTokens": 34965, "cacheCreationInputTokens": 20040}
        event = {"total_cost_usd": 0.5, "modelUsage": {"claude-haiku-5-5": model, "claude-opus-5-6": model},
                 "usage": {"input_tokens": 4, "cache_creation_input_tokens": 20040, "cache_read_input_tokens": 34965, "output_tokens": 224}}
        self.assertEqual(claude_usage(event), {"input_tokens": 110018, "cache_read_tokens": 69930, "cache_write_tokens": 40080,
                                               "output_tokens": 448, "reported_cost_usd": 0.5})

    def test_rate_limits_are_recognized(self):
        for event in (
            {"type": "assistant", "error": "rate_limit", "message": {"content": []}},
            {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429, "result": "Limit"},
            {"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again later."}},
            {"type": "turn.failed", "error": {"message": "You\u2019ve hit your usage limit. Upgrade to Pro"}},
            {"type": "error", "message": "Your workspace is out of credits. Add credits to continue."},
            {"type": "error", "message": "You\u2019re out of credits."},
            {"type": "error", "message": "Quota exceeded. Check your plan and billing details."},
            {"type": "error", "message": "exceeded retry limit, last status: 429 Too Many Requests"},
            *({"event": "result", "result": {"conversation_id": "", "status": "ERROR", "error": message}} for message in (
                "RESOURCE_EXHAUSTED (code 429): Resource has been exhausted (e.g. check quota).", "Individual quota reached",
                "agent executor error: generating and executing: Error 429, Message: Resource has been exhausted")),
        ):
            with self.subTest(event=event):
                self.assertEqual(worker_event(event, False), "rate_limited")
        for event in (
            {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 404},
            {"type": "error", "message": "exceeded retry limit, last status: 503 Service Unavailable"},
            {"event": "result", "result": {"conversation_id": "", "status": "ERROR", "error": "invalid model selection (request 4290)"}},
            {"type": "turn.failed", "error": {"message": "The 'x' model is not supported when using Codex with a ChatGPT account."}},
        ):
            with self.subTest(event=event):
                self.assertIsNone(worker_event(event, False))

    def test_launch_flags_pin_model_and_effort(self):
        both = {"model": True, "effort": True}
        for cli, options, expected in (
            ("codex", ["--model", "gpt-6-luna", "--effort", "low"], ("gpt-6-luna", "low", both)),
            ("codex", ["-c", 'model="gpt-6-luna"', "-c", "model_reasoning_effort=high"], ("gpt-6-luna", "high", both)),
            ("claude", ["--model=haiku", "--effort", "bogus"], ("haiku", None, {"model": True, "effort": False})),
            ("agy", ["--model", "gemini-4-neon-low"], ("gemini-4-neon", "low", both)),
            ("agy", ["--model", "gemini-4-neon", "--effort", "low"], ("gemini-4-neon", "low", both)),
        ):
            with self.subTest(cli=cli, options=options):
                self.assertEqual(launch_options([cli, *options], cli, {}), expected)

    def test_common_secret_formats_are_redacted(self):
        for value in ("Authorization: Bearer SECRET.def-123", "curl -H 'Authorization: Basic SECRETdXNlcg=='",
                      '{"token": "SECRET"}', '{\\"password\\":\\"SECRET\\"}', "AWS_SECRET_ACCESS_KEY=SECRET", "accessToken: 'SECRET x'",
                      "mysql --password SECRET db", "postgres://user:SECRET@host/db", "github_pat_SECRET0123456789",
                      "key AKIASECRETSECRET1234", "-----BEGIN RSA PRIVATE KEY-----\nSECRET\n-----END RSA PRIVATE KEY-----"):
            with self.subTest(value=value):
                self.assertNotIn("SECRET", redact(value).replace("AWS_SECRET_ACCESS_KEY", ""))
                self.assertIn("[redacted]", redact(value))
        nested = redact({"client_secret": "x", "dbPassword": "x", "accessToken": "x", "input_tokens": 5, "apiKeySource": "none"})
        self.assertEqual(nested, {"client_secret": "[redacted]", "dbPassword": "[redacted]", "accessToken": "[redacted]",
                                  "input_tokens": 5, "apiKeySource": "none"})
        for value in ("input_tokens: 5", "if token == other", "git commit -m 'Rotate token handling'", "https://example.com/a:b"):
            self.assertEqual(redact(value), value)


class SyntaxRenderingTests(unittest.TestCase):
    def test_legacy_difficulties_are_grouped_without_changing_the_record(self):
        for old, new in (("Small", "easy"), ("Normal", "medium"), ("Large", "hard")):
            ticket = {"difficulty": old}
            self.assertEqual(ticket_label(ticket, "difficulty"), new)
            self.assertEqual(ticket["difficulty"], old)
        self.assertEqual(ticket_label({"difficulty": "Custom"}, "difficulty"), "custom")

    def test_highlighted_code_is_escaped_and_unknown_languages_are_plain(self):
        source = 'print("<script>alert(1)</script>")\n'
        rendered = syntax_text('```python\n' + source + '```\n', 'markdown')
        self.assertIn("class='language-python'", rendered)
        self.assertNotIn('<script>', rendered)
        self.assertIn('&lt;script&gt;', rendered)
        self.assertEqual(code_text('<example>', 'unknown'), '&lt;example&gt;')
        self.assertNotIn('data-syntax', code_text('x' * 65537, 'python'))
        event = {"received_at": 1, "event": {"type": "item.completed", "item": {
            "type": "command_execution", "command": 'echo "<unsafe>"'}}}
        rendered_event = trace_event_list([event])
        self.assertIn("class='language-bash'", rendered_event)
        self.assertNotIn('<unsafe>', rendered_event)

    def test_ticket_markdown_is_rendered_and_escaped(self):
        html = markdown_html("## Goal\n\nUse `a<b>` and [docs](https://example.com/?a=1&b=2)\nnext **line**\n\n- [ ] one <i>\n- [x] two\n\n"
                             "1. first\n\n[bad](javascript:alert(1)) <script>\n\n```python\nprint('<x>')\n")
        for expected in ("<h4>Goal</h4>", "<code>a&lt;b&gt;</code>", "<a href='https://example.com/?a=1&amp;b=2' rel='noreferrer'>docs</a><br>",
                         "<ul><li>☐ one &lt;i&gt;</li><li>☑ two</li></ul>", "<ol><li>first</li></ol>", "class='language-python'>print(&#x27;&lt;x&gt;"):
            self.assertIn(expected, html)
        self.assertNotIn("href='javascript", html)
        self.assertNotIn("<script>", html)

    def test_trace_viewer_keeps_full_payload_and_exposes_type_filters(self):
        event = {"received_at": 1, "event": {"type": "tool.completed", "item": {
            "type": "command_execution", "command": "printf '<unsafe>'"}}}
        trace = {"events": [event], "status": {"terminal_seen": True}, "git": None}
        rendered = trace_evidence(trace, limit=40, full_url="/worker-events?run=4")
        self.assertIn("data-event-kind", rendered)
        self.assertIn("data-event-type='tool.completed'", rendered)
        self.assertIn("Open full activity log", rendered)
        self.assertIn("&lt;unsafe&gt;", rendered)
        self.assertNotIn("<unsafe>", rendered)
        event["event"]["item"]["output"] = '```python\nprint("<unsafe>")\n```\n'
        rendered_event = trace_event_list([event])
        self.assertIn("Code snippet · python", rendered_event)
        self.assertIn("class='language-python'", rendered_event)
        self.assertNotIn('<unsafe>', rendered_event)

    def test_coloring_preserves_text_and_escapes_markup(self):
        class Content(HTMLParser):
            def __init__(self):
                super().__init__()
                self.content = []
                self.tags = []

            def handle_starttag(self, tag, attrs):
                self.tags.append(tag)

            def handle_data(self, data):
                self.content.append(data)

        samples = {
            "json": '{"key": "<script>alert(1)</script>", "count": 42, "ok": true}',
            "diff": '--- a/file\n+++ b/file\n-<script>old</script>\n+new & safe\n',
            "markdown": '# Heading\n- <script>alert(1)</script>\nplain & text\n',
        }
        for kind, source in samples.items():
            with self.subTest(kind=kind):
                rendered = syntax_text(source, kind)
                parser = Content()
                parser.feed(rendered)
                self.assertEqual("".join(parser.content), source)
                self.assertTrue(parser.tags)
                self.assertEqual(set(parser.tags), {"span"})

    def test_ticket_times_use_recorded_events_and_keep_unknowns(self):
        ticket = {"created_at": "2026-01-01T00:00:00+00:00", "merge": None}
        created, updated, completed = ticket_times(ticket, [])
        self.assertIsNotNone(created)
        self.assertIsNone(updated)
        self.assertIsNone(completed)
        attempts = [({"started_at": "2026-01-02T00:00:00+00:00", "finished_at": "bad",
                      "review": {"recorded_at": "2026-01-03T00:00:00+00:00"}}, "")]
        ticket["merge"] = {"recorded_at": "2026-01-04T00:00:00+00:00"}
        _, updated, completed = ticket_times(ticket, attempts)
        self.assertEqual(updated, completed)
        self.assertEqual(updated.day, 4)


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.run_cli_git("init", "-q")
        self.run_cli_git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                         "commit", "--allow-empty", "-qm", "Initial commit")

    def run_cli_git(self, *args):
        result = subprocess.run(["git", "-C", self.root, *args], text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def command(self, *args):
        return [CLI, "--root", self.root, *args]

    def run_cli(self, *args):
        result = subprocess.run(self.command(*args), text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @contextmanager
    def live_board(self):
        with tempfile.TemporaryFile(mode="w+t") as stderr, subprocess.Popen(
            self.command("serve", "--port", "0"), stdout=subprocess.PIPE, stderr=stderr, text=True,
        ) as server:
            try:
                ready = select.select([server.stdout], [], [], 30)[0]
                line = server.stdout.readline().strip() if ready else ""
                match = re.fullmatch(r"Board available at (http://127\.0\.0\.1:[0-9]+)", line)
                if not match:
                    stderr.seek(0)
                    self.fail(f"Board did not announce readiness (exit={server.poll()}, stdout={line!r}): {stderr.read()}")
                yield match[1]
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait(timeout=5)

    def assign(self, ticket):
        self.run_cli("new", ticket, "--title", ticket, "--description", "Example",
                     "--acceptance", "Checks pass", "--type", "Bug", "--difficulty", "Easy")
        self.run_cli("assign", ticket, "worker", "--effort", "medium")

    def test_ticket_creation_accepts_new_difficulty_and_board_reads_old_values(self):
        self.run_cli("new", "T-1", "--title", "Example", "--description", "Test",
                     "--acceptance", "Pass", "--difficulty", "Medium")
        path = self.root / "tickets/T-1.md"
        record = path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(record.splitlines()[1])["difficulty"], "medium")
        path.write_text(record.replace('"difficulty": "medium"', '"difficulty": "normal"'), encoding="utf-8")
        board = render_board(self.root)
        self.assertIn("<dt>Kind</dt><dd>medium</dd>", board)
        self.assertEqual(json.loads(path.read_text().splitlines()[1])["difficulty"], "normal")
        result = subprocess.run(self.command("new", "T-2", "--title", "Example", "--description", "Test",
                                "--acceptance", "Pass", "--difficulty", "small"), capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid choice", result.stderr)

    def test_manual_ticket_update_is_recorded_and_shown(self):
        self.run_cli("new", "T-1", "--title", "Example", "--description", "Test",
                     "--acceptance", "Pass")
        path = self.root / "tickets/T-1.md"
        content = path.read_text(encoding="utf-8").replace("## Description", "## Edited Description")
        path.write_text(content, encoding="utf-8")
        self.run_cli("touch", "T-1")
        record = json.loads(path.read_text(encoding="utf-8").splitlines()[1])
        self.assertIn("updated_at", record)
        self.assertIn("## Edited Description", path.read_text(encoding="utf-8"))
        board = render_board(self.root)
        self.assertRegex(board, r"<dt>Updated</dt><dd><time class='ticket-time' datetime='20")
        self.assertNotIn("<dt>Completed</dt>", board)
        self.assertIn("<h4>Edited Description</h4>", board)

    def test_live_board_keeps_all_trace_events_without_a_telemetry_run(self):
        self.assign("T-1")
        directory = self.root / ".telemetry/traces/T-1/H-1"
        directory.mkdir(parents=True)
        events = [{"received_at": 1, "sequence": index,
                   "event": {"type": "sample", "number": index}} for index in range(41)]
        (directory / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
        (directory / "status.json").write_text(json.dumps({"terminal_seen": True}))
        board = render_board(self.root, live=True)
        self.assertIn("data-fragment='/worker-activity?ticket=T-1&amp;attempt=1'", board)
        self.assertNotIn("offline-event-0", board)
        self.assertIsNone(render_attempt_activity(self.root, "T-1", 2))
        self.assertNotIn("offline-event-0", render_board(self.root, activity=False))
        self.assertIn("data-detail='T-1-1-offline-event-40'", render_board(self.root))
        html = render_attempt_activity(self.root, "T-1", 1)
        self.assertIn("data-detail='T-1-1-offline-event-0'", html)
        self.assertIn("data-detail='T-1-1-offline-event-40'", html)
        self.assertNotIn("Showing latest 40 of 41 captured events", html)

    def fixture_cli(self, name, events):
        path = self.root / name
        output = "\n".join(json.dumps(event) for event in events)
        path.write_text(f"#!{sys.executable}\nprint({output!r}, end='')\n", encoding="utf-8")
        path.chmod(0o700)
        return path

    def runs(self):
        with sqlite3.connect(self.root / ".telemetry/workers.sqlite3") as connection:
            connection.row_factory = sqlite3.Row
            return {row["ticket_id"]: (row, json.loads(row["usage"])) for row in connection.execute("SELECT * FROM runs")}

    def test_parallel_monitors_show_detail_and_redact_known_secret_patterns(self):
        for ticket in ("T-1", "T-2"):
            self.assign(ticket)
        (self.root / "telemetry-prices.json").write_text(json.dumps({
            "codex": {"example-model": {
                "input_tokens": 2, "cache_read_tokens": 1, "cache_write_tokens": 2,
                "output_tokens": 5, "basis": "Test prices",
            }},
        }), encoding="utf-8")
        turn = {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10}}
        codex = self.fixture_cli("codex", [
            {"type": "turn.started"},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "/bin/bash -lc 'npm test --verbose'",
                "exit_code": 1, "aggregated_output": "token=SECRET_OUTPUT",
            }},
            {"type": "item.completed", "item": {
                "type": "file_change", "status": "completed", "changes": [{"path": "workflow.py", "kind": "update"}],
            }},
            turn, turn, {"type": "turn.started"}, turn,
        ])
        claude = self.fixture_cli("claude", [
            {"type": "system", "subtype": "init", "model": "claude-example"},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Edit", "id": "toolu_1", "input": {"file_path": "app.py"}},
                {"type": "thinking", "thinking": "SECRET_TEXT"},
            ]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]}},
            {"type": "result", "is_error": False, "total_cost_usd": 0.012, "result": "Finished",
             "usage": {"input_tokens": 100, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 200,
                       "output_tokens": 30}},
        ])
        with subprocess.Popen(self.command("monitor", "T-1", "1", "--", codex, "--model", "example-model"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as first:
            self.run_cli("monitor", "T-2", "1", "--", claude)
            _, stderr = first.communicate(timeout=10)
            self.assertEqual(first.returncode, 0, stderr)
        self.run_cli("result", "T-1", "1", "FAIL", "--summary", "Check failed", "--evidence", "https://example.invalid/evidence")
        self.run_cli("result", "T-2", "1", "PASS", "--summary", "Verified",
                     "--check", "Test passed", "--reference", "commit", "--evidence", "https://example.invalid/evidence")
        self.run_cli("done", "T-2", "--merge-ref", "HEAD")
        rows = self.runs()
        codex_run, codex_usage = rows["T-1"]
        self.assertEqual(codex_run["phase"], "exited")
        self.assertEqual(codex_run["model_reported"], 0)
        self.assertEqual(codex_usage["input_tokens"], 200)
        self.assertEqual(codex_usage["cache_read_tokens"], 40)
        self.assertAlmostEqual(codex_usage["estimated_cost_usd"], 0.000460)
        claude_run, claude_usage = rows["T-2"]
        self.assertEqual(claude_run["model_reported"], 1)
        self.assertEqual(claude_usage, {
            "input_tokens": 800, "cache_read_tokens": 500, "cache_write_tokens": 200,
            "output_tokens": 30, "reported_cost_usd": 0.012,
        })
        html = render_board(self.root, live=True)
        timeline = render_timeline(self.root, codex_run["id"], 1)
        for expected in ("example-model (launch flag)", "medium (requested)", ">FAIL</span>", "<dd>$0.012</dd>"):
            self.assertIn(expected, html)
        self.assertNotIn("npm test", html)
        activity = "".join(render_attempt_activity(self.root, ticket, 1) for ticket in ("T-1", "T-2"))
        for expected in ("npm test · exit 1", "update workflow.py"):
            self.assertIn(expected, activity)
        self.assertIn("Open full activity log", activity)
        self.assertEqual(activity.count("<summary>Raw events</summary>"), 2)
        self.assertEqual(html.count("data-fragment='"), 2)
        self.assertNotIn("<summary>Worker timeline</summary>", html)
        self.assertNotIn("<summary>Detailed worker trace</summary>", html)
        self.assertIn("<h1>Worker activity</h1>", timeline)
        self.assertIn("<summary>Monitor summary</summary>", timeline)
        self.assertIn("npm test · exit 1", timeline)
        self.assertIn("npm test --verbose", timeline)
        self.assertIn("[redacted]", timeline)
        self.assertNotIn("SECRET_", html + activity + timeline)

    def test_antigravity_uses_latest_cumulative_result_and_marks_blocked(self):
        self.assign("T-3")
        worker = self.fixture_cli("agy", [
            {"event": "init", "init": {"model": "example-model"}},
            {"event": "result", "result": {"conversation_id": "session", "status": "SUCCESS",
                                          "usage": {"input_tokens": 100, "cache_read_tokens": 20, "output_tokens": 1}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "run_command",
                                                   "tool_info": {"parameters": {"CommandLine": "git status"}}}},
            {"event": "result", "result": {"conversation_id": "session", "status": "ERROR",
                                          "error": {"code": "rate_limit_exceeded"},
                                          "usage": {"input_tokens": 150, "cache_read_tokens": 50, "output_tokens": 3}}},
        ])
        self.run_cli("monitor", "T-3", "1", "--", worker)
        self.run_cli("result", "T-3", "1", "BLOCKED", "--summary", "Quota",
                     "--blocker", "Rate limited")
        run, usage = self.runs()["T-3"]
        self.assertEqual(run["usage_partial"], 1)
        self.assertEqual(run["phase"], "rate_limited")
        self.assertEqual(usage["input_tokens"], 200)
        self.assertEqual(usage["cache_read_tokens"], 50)
        html = render_board(self.root)
        self.assertIn(">BLOCKED</span>", html)
        self.assertIn("git status", html)
        self.assertIn("partial", html)

    def test_trace_preserves_unknown_events_and_git_evidence_after_worktree_removal(self):
        self.assign("T-6")
        ticket = self.root / "tickets/T-6.md"
        original = ticket.read_text()
        ticket.write_text(original + "\n\n## Allowed Files\n\n- committed.txt\n")
        worker = self.root / "agy"
        worker.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess\n"
            "from pathlib import Path\n"
            "Path('committed.txt').write_text('committed\\n')\n"
            "subprocess.run(['git','add','committed.txt'], check=True)\n"
            "subprocess.run(['git','-c','user.name=Fixture','-c','user.email=fixture@example.invalid',"
            "'commit','-qm','test'], check=True)\n"
            "Path('committed.txt').write_text('unstaged\\n')\n"
            "Path('staged.txt').write_text('staged sample\\n')\n"
            "subprocess.run(['git','add','staged.txt'], check=True)\n"
            "Path('new.txt').write_text('untracked sample\\n')\n"
            "print(json.dumps({'event':'new_provider_event','payload':{'api_key':'secret-value'}}))\n"
            "print(json.dumps({'event':'step_update','step_update':{'step_type':'tool','state':'DONE',"
            "'tool_name':'write_file','tool_info':{'parameters':{'Path':'new.txt'}}}}))\n"
            "print(json.dumps({'event':'result','result':{'status':'SUCCESS'}}))\n",
            encoding="utf-8",
        )
        worker.chmod(0o700)
        self.run_cli("monitor", "T-6", "1", "--", worker)
        trace = self.root / ".telemetry/traces/T-6/H-1"
        events = (trace / "events.jsonl").read_text()
        self.assertIn("new_provider_event", events)
        self.assertNotIn("secret-value", events)
        raw = (self.root / ".telemetry/streams/T-6/H-1/stdout.log").read_bytes()
        ranges = [json.loads(line)["stdout_range"] for line in events.splitlines()]
        self.assertEqual(ranges[0][0], 0)
        self.assertEqual(ranges[-1][1], len(raw))
        for start, end in ranges:
            self.assertIn("event", json.loads(raw[start:end]))
        git = json.loads((trace / "git.json").read_text())
        self.assertEqual(git["changed_paths"], ["committed.txt", "new.txt", "staged.txt"])
        self.assertIn("committed.txt", git["sections"]["committed"]["text"])
        self.assertIn("unstaged", git["sections"]["unstaged"]["text"])
        self.assertIn("staged sample", git["sections"]["staged"]["text"])
        self.assertEqual(git["untracked_files"][0]["text"], "untracked sample\n")
        ticket.write_text(original + "\n\n## Allowed Files\n\n- new.txt\n")
        self.assertEqual(load_attempts(self.root, "T-6")[0][0]["allowed_files_at_launch"], ["committed.txt"])
        worktree = self.root / ".worktrees/T-6/H-1"
        self.run_cli_git("worktree", "remove", "--force", str(worktree))
        board = render_board(self.root)
        self.assertIn("untracked sample", board)
        self.assertIn("write_file · new.txt", board)
        timeline = render_timeline(self.root, 1, 1)
        for view in (board, timeline):
            self.assertIn("Change outside Allowed Files · new.txt", view)
            self.assertNotIn("Change outside Allowed Files · committed.txt", view)

    def test_trace_reports_oversized_event_and_missing_terminal(self):
        self.assign("T-7")
        worker = self.fixture_cli("codex", [
            {"type": "future_event", "payload": "x" * 40000},
        ])
        self.run_cli("monitor", "T-7", "1", "--", worker)
        trace = self.root / ".telemetry/traces/T-7/H-1"
        self.assertTrue(json.loads((trace / "status.json").read_text())["truncated"])
        board = render_board(self.root)
        self.assertIn("Trace was truncated", board)
        self.assertIn("did not report a normal end", board)

    def test_recovered_events_are_deduplicated_when_the_prefix_matches(self):
        first, second = {"type": "first"}, {"type": "second"}
        html = trace_evidence({"events": [{"event": first, "received_at": 1}],
                               "status": {}, "git": None,
                               "recovery": {"events": [first, second]}})
        self.assertIn("1 events match the original trace", html)
        self.assertEqual(html.count("&quot;first&quot;"), 1)
        self.assertEqual(html.count("&quot;second&quot;"), 1)

    def test_monitor_crash_keeps_worker_output_and_recovers_without_relaunch(self):
        self.assign("T-8")
        worker = self.root / "codex"
        marker, release, second = self.root / "worker-pid", self.root / "worker-release", self.root / "worker-second"
        worker.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys, time\n"
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text(str(os.getpid()))\n"
            "print(json.dumps({'type':'turn.started'}), flush=True)\n"
            f"while not Path({str(release)!r}).exists(): time.sleep(0.05)\n"
            "print(json.dumps({'type':'item.completed','item':{'type':'command_execution',"
            "'command':'after-crash','exit_code':0}}), flush=True)\n"
            "print('plain diagnostic', flush=True)\n"
            "print('token=PRIVATE_TOKEN', file=sys.stderr, flush=True)\n"
            f"while not Path({str(second)!r}).exists(): time.sleep(0.05)\n"
            "print(json.dumps({'type':'turn.completed'}), flush=True)\n"
            "time.sleep(1)\n", encoding="utf-8")
        worker.chmod(0o700)
        with subprocess.Popen(self.command("monitor", "T-8", "1", "--", worker),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as monitor:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists())
            pid = int(marker.read_text())
            worker_marker = process_start_marker(pid)
            try:
                monitor.kill()
                monitor.wait(timeout=5)
                release.touch()
                stream = self.root / ".telemetry/streams/T-8/H-1/stdout.log"
                deadline = time.monotonic() + 5
                while "after-crash" not in stream.read_text() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertIn("after-crash", stream.read_text())
                stderr_stream = stream.with_name("stderr.log")
                while "PRIVATE_TOKEN" not in stderr_stream.read_text() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertIn("PRIVATE_TOKEN", stderr_stream.read_text())
                runtime_path = self.root / "handoffs/T-8/H-1.runtime.json"
                runtime = json.loads(runtime_path.read_text())
                runtime["last_heartbeat_at"] = time.time() - 40
                runtime_path.write_text(json.dumps(runtime))
                self.run_cli("recover-trace", "T-8", "1")
                monitors = render_monitors(self.root, {"T-8": load_attempts(self.root, "T-8")}, "test-token")
                self.assertIn("Its status is unknown", monitors)
                self.assertIn("Recover output", monitors)
                recovery = json.loads((self.root / ".telemetry/traces/T-8/H-1/recovery.json").read_text())
                self.assertEqual(recovery["worker_status"], "unknown")
                self.assertEqual(recovery["unparsed_lines"], 1)
                span = recovery["uncertain_ranges"][0]
                self.assertEqual(stream.read_bytes()[span["start"]:span["end"]], b"plain diagnostic\n")
                self.assertIn("[redacted]", recovery["stderr_text"])
                self.assertNotIn("PRIVATE_TOKEN", recovery["stderr_text"])
                self.assertEqual(sum(event.get("type") == "item.completed" for event in recovery["events"]), 1)
                self.run_cli("recover-trace", "T-8", "1")
                again = json.loads((self.root / ".telemetry/traces/T-8/H-1/recovery.json").read_text())
                self.assertEqual(len(recovery["events"]), len(again["events"]))
                self.assertEqual(recovery["detected_at"], again["detected_at"])
                self.assertGreaterEqual(again["updated_at"], recovery["updated_at"])
                follower = subprocess.Popen(self.command("recover-trace", "T-8", "1", "--follow"),
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    follow_file = self.root / ".telemetry/traces/T-8/H-1/follow.json"
                    deadline = time.monotonic() + 5
                    while not follow_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(follow_file.exists())
                    monitors = render_monitors(self.root, {"T-8": load_attempts(self.root, "T-8")}, "test-token")
                    self.assertIn("A recovery monitor is following its output", monitors)
                    second.touch()
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        again = json.loads((self.root / ".telemetry/traces/T-8/H-1/recovery.json").read_text())
                        if any(event.get("type") == "turn.completed" for event in again["events"]):
                            break
                        time.sleep(0.1)
                    self.assertTrue(any(event.get("type") == "turn.completed" for event in again["events"]))
                    self.assertIsNone(again["exit_code"])
                finally:
                    if follower.poll() is None:
                        follower.terminate()
                    follower.wait(timeout=5)
            finally:
                if worker_marker and process_start_marker(pid) == worker_marker:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass

    def test_live_board_recovery_action_exposes_saved_events_without_a_telemetry_database(self):
        self.assign("T-9")
        handoff = self.root / "handoffs/T-9/H-1.md"
        handoff.with_suffix(".runtime.json").write_text(json.dumps({
            "phase": "running", "monitor_id": "a" * 32, "started_at": time.time() - 60,
            "last_heartbeat_at": time.time() - 40, "last_output_at": None,
        }))
        handoff.with_suffix(".result.runtime.json").write_text(json.dumps({"result": "PASS", "summary": "Staged result"}))
        stream = self.root / ".telemetry/streams/T-9/H-1/stdout.log"
        stream.parent.mkdir(parents=True)
        stream.write_text(json.dumps({"type": "example", "message": "saved-event"}) + "\n")
        with self.live_board() as url:
            board = urlopen(url, timeout=5).read().decode()
            token = re.search(r"name='token' value='([^']+)'", board)[1]
            request = Request(url + "/worker-monitors/recover", data=urlencode({
                "token": token, "ticket": "T-9", "attempt": "1",
            }).encode())
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 202)
            activity = urlopen(url + "/worker-activity?ticket=T-9&attempt=1", timeout=5).read().decode()
            self.assertIn("saved-event", activity)
            self.assertIn("Recovered stdout", activity)
            for query, status in (("ticket=T-9&attempt=2", 404), ("ticket=../T-9&attempt=1", 400), ("ticket=T-9", 400)):
                with self.assertRaises(HTTPError) as error:
                    urlopen(f"{url}/worker-activity?{query}", timeout=5)
                self.assertEqual(error.exception.code, status)
            board = urlopen(url, timeout=5).read().decode()
            self.assertIn("Worker report staged · not applied", board)
            self.assertIn("Staged result", board)

    def test_live_board_automatically_follows_offline_worker_stream(self):
        self.assign("T-10")
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"]) as worker:
            follow_marker = None
            try:
                marker = process_start_marker(worker.pid)
                self.assertTrue(marker)
                handoff = self.root / "handoffs/T-10/H-1.md"
                handoff.with_suffix(".runtime.json").write_text(json.dumps({
                    "phase": "running", "monitor_id": "b" * 32, "started_at": time.time() - 60,
                    "last_heartbeat_at": time.time() - 40, "last_output_at": None,
                    "worker_pid": worker.pid, "worker_start_marker": marker,
                }))
                trace = self.root / ".telemetry/traces/T-10/H-1"
                trace.mkdir(parents=True)
                (trace / "events.jsonl").write_text("")
                stream = self.root / ".telemetry/streams/T-10/H-1/stdout.log"
                stream.parent.mkdir(parents=True)
                stream.write_text(json.dumps({"type": "before"}) + "\n")
                with self.live_board():
                    deadline = time.monotonic() + 12
                    while not (trace / "follow.json").exists() and time.monotonic() < deadline:
                        time.sleep(0.1)
                    self.assertTrue((trace / "follow.json").exists())
                    follow = json.loads((trace / "follow.json").read_text())
                    self.assertEqual(follow["phase"], "following")
                    follow_marker = process_start_marker(follow["monitor_pid"])
                    with stream.open("a") as output:
                        output.write(json.dumps({"type": "after"}) + "\n")
                    while time.monotonic() < deadline:
                        recovery = json.loads((trace / "recovery.json").read_text())
                        if any(event.get("type") == "after" for event in recovery["events"]):
                            break
                        time.sleep(0.1)
                    self.assertTrue(any(event.get("type") == "after" for event in recovery["events"]))
                    self.assertIsNone(worker.poll())
            finally:
                worker.terminate()
                worker.wait(timeout=5)
                follow_file = self.root / ".telemetry/traces/T-10/H-1/follow.json"
                if follow_file.exists():
                    deadline = time.monotonic() + 6
                    while time.monotonic() < deadline:
                        follow = json.loads(follow_file.read_text())
                        if follow.get("phase") != "following":
                            break
                        time.sleep(0.1)
                    if (follow.get("phase") == "following" and follow_marker
                            and process_start_marker(follow["monitor_pid"]) == follow_marker):
                        try:
                            os.kill(follow["monitor_pid"], signal.SIGTERM)
                        except ProcessLookupError:
                            pass

    def test_antigravity_quota_error_on_stderr_is_reported(self):
        self.assign("T-1")
        error = {"short_error": "RESOURCE_EXHAUSTED (code 429): ...", "status": "RESOURCE_EXHAUSTED", "error_code": 429,
                 "code_kind": "http", "retryable": True, "error_id": "fixture-9"}
        worker = self.root / "agy"
        worker.write_text(f"#!/bin/sh\necho 'AGY_ERROR: {json.dumps(error)}' >&2\nexit 3\n")
        worker.chmod(0o755)
        result = subprocess.run(self.command("monitor", "T-1", "1", "--", worker, "-p", "fixture"),
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 3, result.stderr)
        runtime = json.loads((self.root / "handoffs/T-1/H-1.runtime.json").read_text())
        self.assertEqual((runtime["phase"], runtime["exit_code"]), ("rate_limited", 3))

    def test_older_telemetry_database_gains_new_columns(self):
        self.assign("T-1")
        path = self.root / ".telemetry/workers.sqlite3"
        path.parent.mkdir()
        old = "".join(line for line in SCHEMA.splitlines(keepends=True) if "_pinned" not in line and "audit" not in line)
        with sqlite3.connect(path) as connection:
            connection.executescript(old)
            connection.execute("INSERT INTO runs(ticket_id,attempt,started,phase) VALUES('T-9',1,1,'exited')")
        render_board(self.root)
        self.run_cli("monitor", "T-1", "1", "--", self.fixture_cli("codex", []), "--model", "example-model")
        with sqlite3.connect(path) as connection:
            rows = connection.execute("SELECT ticket_id, model_pinned, effort_pinned FROM runs ORDER BY id").fetchall()
        self.assertEqual(rows, [("T-9", 0, 0), ("T-1", 1, 0)])

    def test_run_assigns_monitors_and_tracks_retry_without_manual_attempt_number(self):
        self.run_cli("new", "T-4", "--title", "Test", "--description", "Example",
                     "--acceptance", "Check passes")
        handoffs = self.root / "handoffs" / "T-4"
        missing = subprocess.run(self.command("run", "T-4", "worker", "--"), capture_output=True, text=True)
        self.assertEqual(missing.returncode, 1)
        self.assertFalse(handoffs.exists())

        worker = self.fixture_cli("codex", [
            {"type": "turn.completed", "usage": {"input_tokens": 8, "cached_input_tokens": 0, "output_tokens": 2}},
        ])
        self.run_cli("run", "--effort", "medium", "T-4", "worker", "--", worker)
        self.assertTrue((handoffs / "H-1.runtime.json").is_file())
        duplicate = subprocess.run(self.command("run", "T-4", "worker", "--", worker),
                                   capture_output=True, text=True)
        self.assertEqual(duplicate.returncode, 1)
        self.assertFalse((handoffs / "H-2.md").exists())

        self.run_cli("result", "T-4", "1", "FAIL", "--summary", "Retry", "--evidence", "https://example.invalid/evidence")
        self.run_cli("run", "--effort", "high", "T-4", "worker", "--", worker)
        self.assertTrue((handoffs / "H-2.runtime.json").is_file())
        with sqlite3.connect(self.root / ".telemetry/workers.sqlite3") as connection:
            rows = connection.execute("SELECT attempt, effort FROM runs ORDER BY attempt").fetchall()
        self.assertEqual(rows, [(1, "medium"), (2, "high")])

    def test_monitored_worker_reports_verification_before_exit_and_board_shows_review(self):
        self.assign("T-5")
        worker = self.root / "codex"
        worker.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess\n"
            "from pathlib import Path\n"
            "cli = os.environ['BB_CLI_PATH']\n"
            "assert Path(os.environ['BB_TICKET_PATH']).name == 'T-5.md'\n"
            "handoff = Path(os.environ['BB_HANDOFF_PATH'])\n"
            "invalid = subprocess.run([cli, 'report', 'PASS', '--summary', 'No evidence'])\n"
            "assert invalid.returncode != 0\n"
            "subprocess.run([cli, 'check', 'Test suite', '--', 'true'], check=True)\n"
            "subprocess.run([cli, 'check', '--before-fix', 'Test suite', '--', 'false'], check=True)\n"
            "subprocess.run([cli, 'report', 'PASS', '--summary', 'Verified by worker', "
            "'--criterion', '1', 'Test suite covers it', '--check', 'Tried it by hand', '--reference', 'abc123', '--evidence', 'https://example.invalid/evidence'], check=True)\n"
            "assert json.loads(handoff.read_text().splitlines()[1])['result'] is None\n"
            "print(json.dumps({'type': 'turn.completed', "
            "'usage': {'input_tokens': 8, 'cached_input_tokens': 0, 'output_tokens': 2}}))\n",
            encoding="utf-8",
        )
        worker.chmod(0o700)
        self.run_cli("monitor", "T-5", "1", "--", worker)
        handoff = self.root / "handoffs/T-5/H-1.md"
        data = json.loads(handoff.read_text().splitlines()[1])
        self.assertEqual(data["result"], "PASS")
        self.assertEqual(data["result_source"], "worker")
        self.assertRegex(data["checks"][0], r"^Test suite: passed in [0-9.]+ s$")
        self.assertIn("failed before the fix, as expected", data["checks"][1])
        self.assertEqual(data["checks"][2:], ["Tried it by hand"])
        self.assertEqual(data["reference"], "abc123")
        self.assertEqual(self.runs()["T-5"][1]["output_tokens"], 2)
        html = render_board(self.root)
        self.assertIn("In Review <span>1</span>", html)
        self.assertIn("Submitted by the monitored worker.", html)
