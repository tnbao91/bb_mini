import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from workflow_queue import BoardQueue
from workflow_store import WorkflowError, write_record


class QueueControlTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name, dependencies in (("T-1", []), ("T-2", ["T-1"]), ("T-3", [])):
            write_record(self.root / "tickets" / f"{name}.md", {
                "id": name, "title": name, "dependencies": dependencies, "merge": None,
            }, name)
        (self.root / "provider_models.json").write_text(json.dumps({"providers": {
            "codex": {"models": [{"id": "model-a", "effort_levels": ["low", "high"]}]},
            "antigravity": {"models": [{"id": "model-b", "effort_levels": ["high"],
                                        "effort_model_ids": {"high": "model-b-high"}}]},
        }}))
        self.queue = BoardQueue(self.root)
        self.start_patch = patch.object(self.queue, "start_thread")
        self.start_patch.start()
        self.addCleanup(self.start_patch.stop)

    def test_dependency_order_and_catalog_are_validated_at_start_and_edit(self):
        with self.assertRaisesRegex(WorkflowError, "requires T-1"):
            self.queue.start("codex", "worker", ["T-2", "T-1"])
        with self.assertRaisesRegex(WorkflowError, "requires T-1"):
            self.queue.start("codex", "worker", ["T-2"])
        with self.assertRaisesRegex(WorkflowError, "not confirmed"):
            self.queue.start("codex", "worker", ["T-1"], model="model-a", effort="max")
        self.queue.start("codex", "worker", ["T-1", "T-2"], model="model-a", effort="low",
                         overrides={"T-2": {"provider": "antigravity", "model": "model-b", "effort": "high"}})
        self.assertEqual(self.queue.items[1].model, "model-b")
        self.assertEqual(self.queue.items[1].effort, "high")
        with self.assertRaisesRegex(WorkflowError, "requires T-1"):
            self.queue.edit(self.queue.revision, "up", "T-2")
        with self.assertRaisesRegex(WorkflowError, "requires T-1"):
            self.queue.edit(self.queue.revision, "remove", "T-1")
        self.queue.items[0].state = "Paused"
        with self.assertRaisesRegex(WorkflowError, "requires T-1"):
            self.queue.resolve("skip", self.queue.revision)

    def test_pause_edit_cancel_and_restore_preserve_current_worker(self):
        originals = {path.name: path.read_bytes() for path in (self.root / "tickets").glob("*.md")}
        self.queue.start("codex", "worker", ["T-1", "T-2"], model="model-a", effort="low")
        current = self.queue.items[0]
        current.dispatch = "a" * 32
        current.attempt = 1
        self.queue.control("pause", self.queue.revision)
        self.assertTrue(self.queue.paused)
        self.queue.edit(self.queue.revision, "add", "T-3")
        self.assertEqual((self.queue.items[-1].model, self.queue.items[-1].effort), ("model-a", "low"))
        self.queue.edit(self.queue.revision, "configure", "T-3", "codex", "model-a", "high")
        with self.assertRaisesRegex(WorkflowError, "not started"):
            self.queue.edit(self.queue.revision, "remove", "T-1")
        restored = BoardQueue(self.root)
        with patch.object(restored, "start_thread"):
            restored.restore()
        self.assertTrue(restored.paused)
        self.assertEqual(restored.items[-1].effort, "high")
        restored.control("cancel", restored.revision)
        self.assertTrue(restored.cancelled)
        self.assertEqual([item.ticket for item in restored.items], ["T-1"])
        self.assertEqual(restored.items[0].dispatch, "a" * 32)
        self.assertTrue((self.root / "tickets/T-2.md").exists())
        self.assertEqual(originals, {path.name: path.read_bytes() for path in (self.root / "tickets").glob("*.md")})

    def test_cancel_before_dispatch_removes_all_waiting_entries(self):
        self.queue.start("codex", "worker", ["T-1", "T-2"])
        self.queue.control("cancel", self.queue.revision)
        self.assertEqual(self.queue.items, [])
        self.assertEqual(self.queue.position, 0)
        self.assertTrue((self.root / "tickets/T-1.md").exists())


class RunningQueueTests(unittest.TestCase):
    def test_pause_waits_after_merge_and_continue_starts_next_ticket(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            root = project / ".bb"
            root.mkdir()
            subprocess.run(["git", "-C", project, "init", "-q"], check=True)
            subprocess.run(["git", "-C", project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "--allow-empty", "-qm", "init"], check=True)
            for ticket in ("T-1", "T-2"):
                write_record(root / "tickets" / f"{ticket}.md", {"id": ticket, "title": ticket,
                             "dependencies": [], "merge": None}, ticket)
            binary = project / "bin"
            binary.mkdir()
            release = project / "release"
            worker = binary / "codex"
            worker.write_text(
                f"#!{sys.executable}\nimport os, subprocess, time, json\nfrom pathlib import Path\n"
                f"project = Path({str(project)!r})\n"
                "ticket = Path(os.environ['BB_TICKET_PATH']).stem\n"
                "(project / ('started-' + ticket)).touch()\n"
                f"while not Path({str(release)!r}).exists(): time.sleep(0.05)\n"
                "subprocess.run([os.environ['BB_CLI_PATH'],'report','PASS','--summary','OK',"
                "'--check','Checked','--reference','fixture','--evidence','https://example.invalid/evidence'],check=True)\n"
                "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':1,'output_tokens':1}}))\n")
            worker.chmod(0o700)
            queue = BoardQueue(root)

            def wait_for(predicate, seconds=10):
                deadline = time.monotonic() + seconds
                while not predicate() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(predicate())

            try:
                with patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")}):
                    queue.start("codex", "worker", ["T-1", "T-2"])
                    wait_for(lambda: (project / "started-T-1").exists())
                    queue.control("pause", queue.revision)
                    release.touch()
                    wait_for(lambda: queue.items[0].state == "Awaiting merge")
                    cli = Path(__file__).resolve().parents[1] / "bb"
                    done = subprocess.run([cli, "--root", root, "done", "T-1", "--merge-ref", "HEAD"],
                                          text=True, capture_output=True, timeout=10)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    wait_for(lambda: queue.position == 1)
                    time.sleep(0.5)
                    self.assertFalse((project / "started-T-2").exists())
                    queue.control("continue", queue.revision)
                    wait_for(lambda: (project / "started-T-2").exists())
                    wait_for(lambda: queue.items[1].state == "Awaiting merge")
            finally:
                release.touch(exist_ok=True)
                queue.close()

    def test_provider_model_effort_are_passed_to_worker_and_handoff(self):
        for provider, executable, model, expected_model in (("codex", "codex", "model-a", "model-a"),
                                                            ("antigravity", "agy", "model-b", "model-b-high")):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                project = Path(directory).resolve()
                root = project / ".bb"
                root.mkdir()
                subprocess.run(["git", "-C", project, "init", "-q"], check=True)
                subprocess.run(["git", "-C", project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                "commit", "--allow-empty", "-qm", "init"], check=True)
                write_record(root / "tickets/T-1.md", {"id": "T-1", "title": "T-1", "dependencies": [], "merge": None}, "T-1")
                (root / "provider_models.json").write_text(json.dumps({"providers": {provider: {"models": [{
                    "id": model, "effort_levels": ["high"], **({"effort_model_ids": {"high": expected_model}}
                    if provider == "antigravity" else {}),
                }]}}}))
                binary = project / "bin"
                binary.mkdir()
                args_file = project / "args.json"
                worker = binary / executable
                worker.write_text(
                    f"#!{sys.executable}\nimport os, sys, json, subprocess\nfrom pathlib import Path\n"
                    f"Path({str(args_file)!r}).write_text(json.dumps(sys.argv[1:]))\n"
                    "subprocess.run([os.environ['BB_CLI_PATH'],'report','BLOCKED','--summary','Fixture',"
                    "'--blocker','Fixture complete'],check=True)\n")
                worker.chmod(0o700)
                queue = BoardQueue(root)
                try:
                    with patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")}):
                        queue.start(provider, "__auto__", ["T-1"], model=model, effort="high")
                        queue.thread.join(timeout=10)
                        self.assertFalse(queue.thread.is_alive())
                    args = json.loads(args_file.read_text())
                    self.assertEqual(args[args.index("--model") + 1], expected_model)
                    if provider == "codex":
                        self.assertEqual(args[args.index("--effort") + 1], "high")
                    else:
                        self.assertNotIn("--effort", args)
                        self.assertIn("Read the guide", args[args.index("-p") + 1])
                    handoff = json.loads((root / "handoffs/T-1/H-1.md").read_text().splitlines()[1])
                    self.assertEqual((handoff["provider"], handoff["model"], handoff["effort"]), (provider, model, "high"))
                    self.assertEqual(handoff["worker"], "worker-t-1-h1")
                finally:
                    queue.close()

    def test_cancel_keeps_running_worker_and_removes_only_waiting_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            root = project / ".bb"
            root.mkdir()
            subprocess.run(["git", "-C", project, "init", "-q"], check=True)
            subprocess.run(["git", "-C", project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "--allow-empty", "-qm", "init"], check=True)
            for ticket in ("T-1", "T-2"):
                write_record(root / "tickets" / f"{ticket}.md", {"id": ticket, "title": ticket,
                             "dependencies": [], "merge": None}, ticket)
            binary = project / "bin"
            binary.mkdir()
            started, release = project / "started", project / "release"
            worker = binary / "codex"
            worker.write_text(
                f"#!{sys.executable}\nimport os, subprocess, time, json\nfrom pathlib import Path\n"
                f"Path({str(started)!r}).touch()\n"
                f"while not Path({str(release)!r}).exists(): time.sleep(0.05)\n"
                "subprocess.run([os.environ['BB_CLI_PATH'],'report','PASS','--summary','OK',"
                "'--check','Checked','--reference','fixture','--evidence','https://example.invalid/evidence'],check=True)\n"
                "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':1,'output_tokens':1}}))\n")
            worker.chmod(0o700)
            queue = BoardQueue(root)
            try:
                with patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")}):
                    queue.start("codex", "worker", ["T-1", "T-2"])
                    deadline = time.monotonic() + 10
                    while not started.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(started.exists())
                    queue.control("pause", queue.revision)
                    self.assertTrue(queue.paused)
                    queue.control("continue", queue.revision)
                    self.assertFalse(queue.paused)
                    queue.control("cancel", queue.revision)
                    self.assertFalse(release.exists())
                    release.touch()
                    queue.thread.join(timeout=10)
                    self.assertFalse(queue.thread.is_alive())
                    self.assertEqual(queue.position, len(queue.items))
                    self.assertEqual([entry.ticket for entry in queue.items], ["T-1"])
                    self.assertTrue((root / "tickets/T-2.md").exists())
                    metadata = json.loads((root / "handoffs/T-1/H-1.md").read_text().splitlines()[1])
                    self.assertEqual(metadata["result"], "PASS")
            finally:
                release.touch(exist_ok=True)
                queue.close()


if __name__ == "__main__":
    unittest.main()
