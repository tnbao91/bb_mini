from pathlib import Path
import unittest

from bb_mini.workers.investigation import allowed_paths, analyze_trace
from bb_mini.board.views import render_investigation, trace_evidence


class InvestigationTests(unittest.TestCase):
    def test_codex_activity_usage_overlap_and_flags_link_to_evidence(self):
        def item(identity, command, **fields):
            return {"id": identity, "type": "command_execution", "command": command, **fields}

        entries = [
            (100, {"type": "turn.started"}),
            (102, {"type": "item.started", "item": item("a", "npm test")}),
            (105, {"type": "item.started", "item": item("b", "npm run lint")}),
            (110, {"type": "item.completed", "item": item("a", "npm test", exit_code=1, aggregated_output="same error")}),
            (111, {"type": "item.started", "item": item("c", "npm test")}),
            (112, {"type": "item.completed", "item": item("b", "npm run lint", exit_code=0)}),
            (144, {"type": "item.completed", "item": item("c", "npm test", exit_code=1, aggregated_output="same error")}),
            (145, {"type": "item.completed", "item": {"id": "d", "type": "file_change", "status": "completed",
                                                    "changes": [{"path": "/checkout/outside.py"}, {"path": "/checkout/src/ok.py"}]}}),
            (146, {"type": "turn.completed", "usage": {"input_tokens": 120, "cached_input_tokens": 0, "output_tokens": 20}}),
        ]
        trace = {"events": [{"received_at": when, "event": event, "stdout_range": [index, index + 1]}
                            for index, (when, event) in enumerate(entries)],
                 "status": {"terminal_seen": True},
                 "git": {"sections": {}, "changed_paths": ["also-outside.py"]}}
        run = {"started": 100, "finished": 150, "usage": {"input_tokens": 120, "cache_read_tokens": 0, "output_tokens": 20}}
        body = "## Allowed Files\n\n- src/\n\n## Attachments\n\n- note.md\n"
        scope = allowed_paths(body)
        activity, sessions, elapsed, covered, flags = analyze_trace(trace, run, scope, Path("/checkout"))
        self.assertEqual((elapsed, covered), (50, 42))
        self.assertEqual(activity[0].usage, run["usage"])
        self.assertEqual(activity[1].usage, {})
        self.assertEqual(activity[3].duration, 33)
        self.assertEqual(activity[3].turn, 0)
        self.assertEqual(sessions, [])
        self.assertIn(("Repeated command with the same reported failure", (3, 6)), flags)
        self.assertIn(("Change outside Allowed Files · outside.py", (7,)), flags)
        self.assertIn(("Change outside Allowed Files · also-outside.py", ("git",)), flags)
        self.assertIn(("No captured events for 32.0s", (5, 6)), flags)
        self.assertFalse(any("ok.py" in flag for flag, _ in flags))
        html = render_investigation(trace, run, scope, Path("/checkout"), "run-3")
        self.assertIn("Cache read 0", html)
        self.assertIn("Cache write unavailable", html)
        self.assertIn("data-worker-evidence='run-3-event-6'", html)
        evidence = trace_evidence(trace, limit=2, prefix="run-3")
        self.assertIn("id='run-3-event-8'", evidence)
        self.assertIn("bytes 8–9", evidence)

    def test_duplicate_codex_terminal_events_do_not_add_turns(self):
        terminal = {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 8}}
        events = [{"type": "turn.started"}, terminal, terminal, {"type": "turn.started"}, terminal, terminal]
        trace = {"events": [{"received_at": index, "event": event} for index, event in enumerate(events)],
                 "status": {"terminal_seen": True}, "git": None}
        items, _, _, _, _ = analyze_trace(trace, {})
        self.assertEqual([item.end for item in items], [1, 4])
        self.assertEqual(sum(item.usage["input_tokens"] for item in items), 200)
        self.assertEqual(trace_evidence(trace).count("data-event-type='turn.completed'"), 4)

    def test_open_call_can_be_flagged_without_assigning_a_duration(self):
        trace = {"events": [
            {"received_at": 100, "event": {"type": "item.started", "item": {
                "id": "tool", "type": "command_execution", "command": "npm test"}}},
            *[{"received_at": t, "event": {"type": "progress"}} for t in range(110, 151, 10)],
        ]}
        activities, _, elapsed, covered, flags = analyze_trace(trace, {"started": 100, "observed_until": 155})
        self.assertIsNone(activities[0].duration)
        self.assertEqual((elapsed, covered), (55, 0))
        self.assertEqual(flags, [("No finish event after 55.0s · Command", (0,))])

    def test_antigravity_pairs_steps_by_index_and_reads_exit_codes(self):
        def step(state, **extra):
            info = {"name": "run_command", "parameters": {"CommandLine": "ls missing"}, **extra}
            return {"event": "step_update", "step_update": {"step_index": 4, "state": state, "step_type": "tool",
                                                            "tool_name": "run_command", "tool_info": info}}
        events = [step("ACTIVE"), step("DONE", output="Command exited with code 1.\n\nCommand output:\nls: missing")]
        trace = {"events": [{"received_at": at, "event": event} for at, event in enumerate(events, 1)]}
        activity, = analyze_trace(trace, {"started": 0, "finished": 3})[0]
        self.assertEqual((activity.start, activity.end, activity.outcome), (0, 1, "exit 1"))
        self.assertIn("ls: missing", activity.failure)

    def test_claude_and_antigravity_keep_session_usage_and_missing_timing_separate(self):
        entries = [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a", "name": "Bash",
                                                           "input": {"command": "ls"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": "file"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": "file"}]}},
            {"type": "result", "usage": {"input_tokens": 5, "cache_read_input_tokens": 6,
                                        "cache_creation_input_tokens": 7, "output_tokens": 8}, "total_cost_usd": 0},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE",
                                                    "tool_name": "run_command", "duration_seconds": 12}},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "read_file"}},
        ]
        trace = {"events": [{"received_at": index, "event": event} for index, event in enumerate(entries)]}
        items, sessions, _, _, _ = analyze_trace(trace, {})
        self.assertEqual([item.duration for item in items], [1, 12, None])
        self.assertEqual([item.timing for item in items], ["between received events", "provider duration", ""])
        self.assertTrue(all(not item.usage for item in items))
        self.assertEqual(sessions, [(3, {"input_tokens": 18, "cache_read_tokens": 6, "cache_write_tokens": 7,
                                       "output_tokens": 8, "reported_cost_usd": 0})])
