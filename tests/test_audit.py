"""Audit fixtures use record shapes captured from codex-cli 0.180.0, Claude Code 2.1.358 and agy 1.6.5."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from bb_mini.board.server import render_attempt_activity, render_board
from bb_mini.workers.audit import cli_version
from tests.support import stub_provider_clis

CLI = Path(__file__).resolve().parents[1] / "bb"
MAIN, CHILD = "01a2c02d-aa2f-7e63-a89f-b470e6640b88", "01a2c02d-da21-70b2-a69d-301f03eb39df"
setUpModule = stub_provider_clis


def lines(events):
    return "".join(json.dumps(event) + "\n" for event in events)


def codex_usage(tokens, cached, output):
    return {"input_tokens": tokens, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
            "output_tokens": output, "reasoning_output_tokens": 0}


def codex_session(identifier, usage, source="exec"):
    def record(kind, payload):
        return {"timestamp": "2026-12-29T05:02:32.000Z", "type": kind, "payload": payload}
    return lines([
        record("session_meta", {"id": identifier, "session_id": MAIN, "cli_version": "0.180.0", "source": source}),
        record("turn_context", {"model": "gpt-6-luna", "effort": "low", "approval_policy": "never", "sandbox_policy": {"type": "read-only"}}),
        record("event_msg", {"type": "item_completed", "started_at_ms": 1798520552000, "completed_at_ms": 1798520553500, "item": {
            "type": "CommandExecution", "command": ["/bin/zsh", "-lc", "deploy --token SECRET-VALUE"], "status": "failed",
            "aggregated_output": "no", "exit_code": 1}}),
        record("token_usage_record", {"model": "gpt-6-luna", "response_id": "resp", "usage": usage}),
        record("event_msg", {"type": "token_count", "info": {"model_context_window": 1000},
                             "rate_limits": {"primary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": 1798535019}}}),
    ])


class AuditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.home = Path(directory.name) / "project", Path(directory.name) / "home"
        self.home.mkdir()
        self.root.mkdir()
        environment = patch.dict(os.environ, {"HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            os.environ.pop(name, None)
        for command in (["init", "-q"], ["-c", "user.name=F", "-c", "user.email=f@example.invalid", "commit", "-q", "--allow-empty", "-m", "x"]):
            subprocess.run(["git", "-C", self.root, *command], check=True, timeout=10)
        self.bb("new", "T-1", "--title", "Audit", "--description", "Audit", "--acceptance", "Audited")

    def bb(self, *args, status=0):
        result = subprocess.run([sys.executable, "-B", CLI.with_name("workflow.py"), "--root", self.root, *map(str, args)],
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, status, result.stderr)
        return result.stdout

    def run_worker(self, name, events, sessions, *options):
        """Run a stand-in CLI that prints events and writes its session logs while it runs."""
        worker = self.root / name
        worker.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
                          "if '--version' in sys.argv: sys.exit(print('1.6.5'))\n"
                          f"for path, text in {[(str(self.home / path), text) for path, text in sessions.items()]!r}:\n"
                          "    Path(path).parent.mkdir(parents=True, exist_ok=True); Path(path).write_text(text)\n"
                          f"print({lines(events)!r}, end='')\n")
        worker.chmod(0o755)
        self.bb("run", "T-1", "worker", "--", worker, *options)
        return json.loads(self.bb("audit", "T-1", "--json"))

    def codex_run(self):
        folder = ".codex/sessions/2026/12/29/rollout-2026-12-29T12-02-27-"
        return self.run_worker("codex", [
            {"type": "thread.started", "thread_id": MAIN}, {"type": "turn.started"},
            {"type": "turn.completed", "usage": codex_usage(100, 40, 10)},
        ], {f"{folder}{MAIN}.jsonl": codex_session(MAIN, codex_usage(100, 40, 10)),
            f"{folder}{CHILD}.jsonl": codex_session(CHILD, codex_usage(30, 20, 5), {
                "subagent": {"thread_spawn": {"parent_thread_id": MAIN, "agent_nickname": "Tesla"}}}),
            f"{folder}unrelated.jsonl": codex_session("unrelated", codex_usage(900, 0, 9)).replace(MAIN, "someone-else")})

    def test_version_check_cannot_write_into_the_current_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory, "tool")
            program.write_text("#!/bin/sh\ntouch stray.txt\necho 'tool 1.2.3'\n", encoding="utf-8")
            program.chmod(0o700)
            before = os.getcwd()
            os.chdir(directory)
            try:
                self.assertEqual(cli_version("./tool"), "1.2.3")
                self.assertIsNone(cli_version("./missing"))
            finally:
                os.chdir(before)
            self.assertEqual(os.listdir(directory), ["tool"])

    def test_codex_session_confirms_configuration_and_adds_subagents(self):
        audit = self.codex_run()
        self.assertEqual((audit["cli_version"], audit["models"], audit["efforts"]), ("0.180.0", ["gpt-6-luna"], ["low"]))
        self.assertTrue(audit["usage"]["matches"])
        self.assertEqual(audit["usage"]["total"]["input_tokens"], 130)
        self.assertEqual([row["agent"] for row in audit["requests"]], [None, "Tesla"])
        self.assertEqual((audit["context"]["window"], [(row["agent"], row["first_tokens"], row["final_tokens"]) for row in audit["context"]["agents"]]),
                         (1000, [(None, 100, 110), ("Tesla", 30, 35)]))
        self.assertEqual((audit["tools"][0]["seconds"], audit["tools"][0]["exit_code"], audit["tools"][0]["failed"]), (1.5, 1, True))
        self.assertEqual(audit["limits"][0]["window"], "5-hour")
        self.assertNotIn("SECRET-VALUE", json.dumps(audit))
        self.assertEqual({row["state"] for row in audit["files"]}, {"verified"})
        self.assertEqual(sum(row["file"].startswith("session/") for row in audit["files"]), 2)
        with sqlite3.connect(self.root / ".telemetry/workers.sqlite3") as connection:
            row = connection.execute("SELECT model_reported, effort_reported, usage, audit FROM runs").fetchone()
        summary = json.loads(row[3])
        self.assertEqual([summary[key] for key in ("context_tokens", "context_window", "subagents", "tools", "failed_tools")], [110, 1000, 1, 2, 2])
        self.assertEqual(summary["limits"]["5-hour"]["used_percent"], 12.0)
        self.assertEqual(audit["records"]["stdout.log"]["turn.completed"], 1)
        self.assertEqual((row[0], row[1], json.loads(row[2])["input_tokens"]), (1, 1, 130))

    def test_audit_detects_changes_and_survives_pruned_logs(self):
        self.codex_run()
        text = self.bb("audit", "T-1")
        for expected in ("130", "Their sum matches", "for the main agent. The CLI leaves out 1 subagent requests", "main used 110 (11.0% of 1,000)", "Tesla"):
            self.assertIn(expected, text)
        folder = self.root / ".telemetry/streams/T-1/H-1"
        launch = json.loads((folder / "launch.json").read_text())
        self.assertEqual(Path(launch["argv"][0]).name, "codex")
        self.assertEqual(len((folder / "stdout.times").read_text().splitlines()), 3)
        for path in folder.rglob("*"):
            if path.is_file():
                self.assertEqual(path.stat().st_mode & 0o077, 0, path)
        with (folder / "stdout.log").open("a") as output:
            output.write("\n")
        self.bb("audit", "T-1", "--collect")
        states = {row["file"]: row["state"] for row in json.loads(self.bb("audit", "T-1", "--json"))["files"]}
        self.assertEqual(states["stdout.log"], "changed")
        activity = render_attempt_activity(self.root, "T-1", 1)
        self.assertIn("Changed or missing evidence files: stdout.log.", activity)
        self.assertNotIn("SECRET-VALUE", activity)
        self.assertIn("Audit: usage, requests, and tools", render_board(self.root))
        for path in sorted(folder.rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        self.assertEqual(json.loads(self.bb("audit", "T-1", "--json"))["usage"]["total"]["input_tokens"], 130)

    def test_claude_transcript_supplies_final_output_and_subagents(self):
        def message(identifier, usage, blocks, **extra):
            return {"type": "assistant", "timestamp": "2026-12-29T05:02:30.000Z", "effort": "low", "version": "2.1.358",
                    "message": {"id": identifier, "model": "claude-haiku-5-5", "content": blocks, "usage": usage}, **extra}
        def usage(fresh, read, write, output):
            return {"input_tokens": fresh, "cache_read_input_tokens": read, "cache_creation_input_tokens": write, "output_tokens": output}
        call = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls missing"}}
        result = {"type": "user", "timestamp": "2026-12-29T05:02:32.000Z", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True, "content": "Exit code 1\nls: missing"}]}}
        main = [message("msg_1", usage(2, 10, 5, 7), [{"type": "thinking", "thinking": ""}]),
                message("msg_1", usage(2, 10, 5, 7), [call]), result]
        child = [message("msg_2", usage(1, 0, 4, 3), [], isSidechain=True, agentId="a1")]
        folder = f".claude/projects/project/{MAIN}"
        audit = self.run_worker("claude", [
            {"type": "system", "subtype": "init", "session_id": MAIN, "model": "claude-haiku-5-5", "claude_code_version": "2.1.358"},
            {"type": "stream_event", "ttft_ms": 600, "event": {"type": "message_start"}},
            {"type": "system", "subtype": "hook_started", "hook_id": "h1", "written_at": "2026-12-29T05:02:30.000Z"},
            {"type": "system", "subtype": "hook_response", "hook_id": "h1", "hook_name": "PreToolUse:Bash", "output": "ok\n",
             "exit_code": 2, "outcome": "error", "written_at": "2026-12-29T05:02:30.500Z"},
            message("msg_1", usage(2, 10, 5, 1), [call]), result,
            {"type": "result", "subtype": "success", "is_error": False, "session_id": MAIN, "total_cost_usd": 0.01, "duration_api_ms": 900,
             "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "rm x"}}],
             "modelUsage": {"claude-haiku-5-5": {"inputTokens": 3, "cacheReadInputTokens": 10, "cacheCreationInputTokens": 9,
                                                 "outputTokens": 10, "contextWindow": 200000}}},
        ], {f"{folder}.jsonl": lines(main), f"{folder}/subagents/agent-a1.jsonl": lines(child)})
        self.assertTrue(audit["usage"]["matches"])
        self.assertEqual([(row["output_tokens"], row["agent"]) for row in audit["requests"]], [(7, None), (3, "a1")])
        self.assertEqual(audit["efforts"], ["low"])
        self.assertEqual(audit["denials"][0]["tool"], "Bash")
        self.assertEqual([(hook["name"], hook["seconds"], hook["exit_code"], hook["output_bytes"]) for hook in audit["hooks"]],
                         [("PreToolUse:Bash", 0.5, 2, 3)])
        self.assertEqual(audit["time"]["first_token_seconds"], 0.6)
        self.assertEqual(audit["records"]["stdout.log"]["stream_event message_start"], 1)
        self.assertNotIn("stream_event", "".join(path.read_text() for path in self.root.rglob("events.jsonl")))
        self.assertEqual(len(audit["tools"]), 1)
        self.assertEqual((audit["tools"][0]["seconds"], audit["tools"][0]["exit_code"]), (2.0, 1))

    def test_antigravity_follows_subagent_conversations(self):
        def step(index, kind, **extra):
            return {"event": "step_update", "step_update": {"conversation_id": MAIN, "step_index": index, "state": "DONE", "step_type": kind, **extra}}
        usage = {"input_tokens": 20, "output_tokens": 4, "thinking_tokens": 1, "cache_read_tokens": 30, "total_tokens": 24}
        def planner(index, **extra):
            return {"step_index": index, "type": "PLANNER_RESPONSE", "created_at": "2026-12-29T05:02:45Z", "model": "gemini-4-neon-low",
                    "input_tokens": 20, "cache_read_tokens": 30, "output_tokens": 4, **extra}
        logs = ".gemini/antigravity-cli/brain/{}/.system_generated/logs/transcript_full.jsonl"
        audit = self.run_worker("agy", [
            {"event": "init", "conversation_id": MAIN, "init": {"model": "gemini-4-neon", "permission_mode": "always-proceed"}},
            step(1, "agent_response", usage=usage, duration_seconds=1.5), step(2, "subagent", tool_name="invoke_subagent", duration_seconds=0.3),
            {"event": "result", "result": {"conversation_id": MAIN, "status": "SUCCESS", "usage": usage}},
        ], {logs.format(MAIN): lines([planner(1), {"step_index": 2, "type": "GENERIC", "created_at": "2026-12-29T05:02:45Z",
                                                   "content": f'Created the following subagent:\n{{\n  "conversationId":  "{CHILD}"\n}}'}]),
            logs.format(CHILD): lines([planner(1, tool_calls=[{"name": "run_command", "args": {"CommandLine": "wc -l notes.txt"}}]), {
                "step_index": 2, "type": "GENERIC", "exit_code": 0, "created_at": "2026-12-29T05:02:48Z",
                "content": "Created At: 2026-12-29T12:02:48+07:00\nCompleted At: 2026-12-29T12:02:49+07:00\nCommand exited with code 0."}])})
        self.assertTrue(audit["usage"]["matches"])
        self.assertEqual((audit["cli_version"], audit["efforts"]), ("1.6.5", ["low"]))
        self.assertEqual(audit["usage"]["total"]["input_tokens"], 100)
        self.assertEqual([(row["name"], row["agent"]) for row in audit["tools"]], [("run_command", CHILD), ("invoke_subagent", None)])

    def test_missing_session_log_is_stated(self):
        audit = self.run_worker("codex", [
            {"type": "thread.started", "thread_id": MAIN}, {"type": "turn.started"},
            {"type": "item.started", "item": {"id": "item_1", "type": "command_execution", "command": "ls"}},
            {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution", "command": "ls", "exit_code": 0, "status": "completed"}},
            {"type": "turn.completed", "usage": codex_usage(100, 40, 10)}], {})
        self.assertEqual((audit["requests"], audit["usage"]["matches"], audit["tools"][0]["exit_code"]), ([], None, 0))
        self.assertTrue(any("session log: not found" in note for note in audit["unavailable"]))
        self.assertIn("does not exist", self.fail_audit("T-1", "2"))

    def fail_audit(self, *args):
        return subprocess.run([sys.executable, "-B", CLI.with_name("workflow.py"), "--root", self.root, "audit", *args],
                              text=True, capture_output=True, timeout=15).stderr


if __name__ == "__main__":
    unittest.main()
