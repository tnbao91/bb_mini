import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from workflow_board import render_board, render_timeline


CLI = Path(__file__).resolve().parents[1] / "bb"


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

    def assign(self, ticket):
        self.run_cli("new", ticket, "--title", ticket, "--description", "Example",
                     "--acceptance", "Checks pass", "--type", "Bug", "--difficulty", "Small")
        self.run_cli("start", ticket, "--worker", "worker", "--effort", "medium")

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

    def test_parallel_monitors_use_real_handoff_verdict_and_keep_sensitive_payloads_out(self):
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
                "type": "command_execution", "command": "/bin/bash -lc 'npm test SECRET_FLAG'",
                "exit_code": 1, "aggregated_output": "SECRET_OUTPUT",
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
                {"type": "text", "text": "SECRET_TEXT"},
            ]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]}},
            {"type": "result", "is_error": False, "total_cost_usd": 0.012, "result": "SECRET_REPLY",
             "usage": {"input_tokens": 100, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 200,
                       "output_tokens": 30}},
        ])
        with subprocess.Popen(self.command("monitor", "T-1", "1", "--", codex, "--model", "example-model"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as first:
            self.run_cli("monitor", "T-2", "1", "--", claude)
            _, stderr = first.communicate(timeout=10)
            self.assertEqual(first.returncode, 0, stderr)
        self.run_cli("finish", "T-1", "--attempt", "1", "--result", "FAIL", "--summary", "Check failed")
        self.run_cli("finish", "T-2", "--attempt", "1", "--result", "PASS", "--summary", "Verified",
                     "--check", "Test passed", "--reference", "commit")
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
        for expected in ("Compare worker performance", "bug / small", "npm test · exit 1", "update workflow.py",
                         "example-model (requested)", "1 fail", "1/1 (100%)", "CLI cost per merged ticket"):
            self.assertIn(expected, html)
        self.assertIn("Full timeline", html)
        self.assertIn("npm test · exit 1", timeline)
        self.assertNotIn("SECRET_", html + timeline)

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
        self.run_cli("finish", "T-3", "--attempt", "1", "--result", "BLOCKED", "--summary", "Quota",
                     "--blocker", "Rate limited")
        run, usage = self.runs()["T-3"]
        self.assertEqual(run["usage_partial"], 1)
        self.assertEqual(run["phase"], "rate_limited")
        self.assertEqual(usage["input_tokens"], 150)
        self.assertEqual(usage["cache_read_tokens"], 50)
        html = render_board(self.root)
        self.assertIn("1 blocked", html)
        self.assertIn("git status", html)
        self.assertIn("partial", html)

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

        self.run_cli("finish", "T-4", "--attempt", "1", "--result", "FAIL", "--summary", "Retry")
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
            "subprocess.run([cli, 'report', 'PASS', '--summary', 'Verified by worker', "
            "'--check', 'Test suite passed', '--reference', 'abc123'], check=True)\n"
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
        self.assertEqual(data["checks"], ["Test suite passed"])
        self.assertEqual(data["reference"], "abc123")
        self.assertEqual(self.runs()["T-5"][1]["output_tokens"], 2)
        html = render_board(self.root)
        self.assertIn("In Review <span>1</span>", html)
        self.assertIn("Submitted by the monitored worker.", html)
