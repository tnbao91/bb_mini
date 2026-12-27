import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import sync_models
import workflow_install
from workflow_store import WorkflowError


ROOT = Path(__file__).resolve().parents[1]


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        self.other_workflow = self.project / ".workflow"
        self.other_workflow.mkdir()
        (self.other_workflow / "workflow.py").write_text("another tool\n", encoding="utf-8")
        self.run_cli(ROOT / "bb", "init", self.project)
        self.workflow = self.project / ".bb"
        self.cli = self.workflow / "bb"

    def run_cli(self, *args, status=0):
        result = subprocess.run(args, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def new_ticket(self, identifier):
        self.run_cli(self.cli, "new", identifier, "--title", f"Ticket {identifier}",
                     "--description", "Verify this ticket", "--acceptance", "Checks pass")

    def record_pass(self, identifier):
        self.run_cli(self.cli, "result", identifier, "1", "PASS", "--summary", "Verified",
                     "--check", "Tests passed", "--reference", "commit")

    def test_install_and_update_leave_another_workflow_alone(self):
        self.new_ticket("T-1")
        ticket = self.workflow / "tickets/T-1.md"
        original = ticket.read_bytes()
        self.run_cli(ROOT / "bb", "init", self.project, status=1)
        (self.workflow / "README.md").write_text("old README\n", encoding="utf-8")
        self.run_cli(ROOT / "bb", "update", self.project)
        self.assertEqual(ticket.read_bytes(), original)
        self.assertEqual((self.workflow / "README.md").read_bytes(), (ROOT / "README.md").read_bytes())
        self.assertEqual((self.other_workflow / "workflow.py").read_text(), "another tool\n")

    def test_install_and_update_set_up_root_agent_guidance_without_replacing_project_rules(self):
        for name in ("AGENTS.md", "CLAUDE.md"):
            self.assertIn(".bb/AI.md", (self.project / name).read_text())
        self.assertTrue((self.workflow / "AI.md").is_file())

        project = self.project / "existing"
        project.mkdir()
        original = b"# Project guidelines\r\n\r\nRun make verify."
        agents = project / "AGENTS.md"
        agents.write_bytes(original)
        claude = project / "CLAUDE.md"
        claude.write_text("# Claude rules\n\n@AGENTS.md\n", encoding="utf-8")
        override = project / "AGENTS.override.md"
        override.write_text("# Codex override\n", encoding="utf-8")
        self.run_cli(ROOT / "bb", "init", project)
        self.assertTrue(agents.read_bytes().startswith(original))
        self.assertEqual(agents.read_bytes().count(b".bb/AI.md"), 1)
        self.assertEqual(claude.read_text(), "# Claude rules\n\n@AGENTS.md\n")
        self.assertIn(".bb/AI.md", override.read_text())

        self.run_cli(ROOT / "bb", "update", project)
        self.assertEqual(agents.read_bytes().count(b".bb/AI.md"), 1)
        self.assertEqual(override.read_text().count(".bb/AI.md"), 1)
        claude.write_text("# Claude rules\n", encoding="utf-8")
        self.run_cli(ROOT / "bb", "update", project)
        self.assertTrue(claude.read_text().startswith("# Claude rules\n"))
        self.assertEqual(claude.read_text().count(".bb/AI.md"), 1)

    def test_install_keeps_external_agent_instruction_links_intact(self):
        project = self.project / "linked"
        project.mkdir()
        shared = self.project / "shared.md"
        shared.write_text("Shared instructions\n", encoding="utf-8")
        link = project / "AGENTS.md"
        link.symlink_to(shared)
        result = self.run_cli(ROOT / "bb", "init", project)
        self.assertIn("Could not update", result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertEqual(shared.read_text(), "Shared instructions\n")
        self.assertIn(".bb/AI.md", (project / "CLAUDE.md").read_text())

    def test_result_waits_for_monitored_command_and_board_stops_asking_for_it(self):
        self.new_ticket("T-1")
        self.run_cli(self.cli, "assign", "T-1", "worker-1")
        started, release = (self.project / name for name in ("started", "release"))
        command = [
            sys.executable, "-c",
            "from pathlib import Path; from time import sleep; import sys\n"
            "Path(sys.argv[1]).touch()\n"
            "for _ in range(200):\n"
            "    if Path(sys.argv[2]).exists(): break\n"
            "    sleep(0.05)\n"
            "else: sys.exit(1)\n",
            str(started), str(release),
        ]
        with subprocess.Popen([self.cli, "monitor", "T-1", "1", "--", *command]) as monitor:
            try:
                deadline = monotonic() + 5
                while not started.exists() and monitor.poll() is None and monotonic() < deadline:
                    sleep(0.02)
                self.assertTrue(started.exists())
                result = self.run_cli(self.cli, "result", "T-1", "1", "FAIL",
                                      "--summary", "Early result", status=1)
                self.assertIn("still has a worker monitor or process running", result.stderr)
                result = self.run_cli(self.cli, "assign", "T-1", "worker-2", status=1)
                self.assertIn("active attempt", result.stderr)
            finally:
                release.touch()
                self.assertEqual(monitor.wait(timeout=5), 0)

        self.run_cli(self.cli, "board")
        board = self.workflow / "board.html"
        self.assertIn("Waiting for the handoff result", board.read_text())
        self.record_pass("T-1")
        self.run_cli(self.cli, "done", "T-1", "--merge-ref", "commit")
        self.run_cli(self.cli, "board")
        html = board.read_text()
        self.assertIn("Merged · commit", html)
        self.assertNotIn("Waiting for the handoff result", html)

    def test_live_board_stops_only_the_selected_monitor_and_keeps_logs(self):
        for identifier in ("T-1", "T-2", "T-3"):
            self.new_ticket(identifier)
            self.run_cli(self.cli, "assign", identifier, f"worker-{identifier}")
        worker = self.project / "codex"
        worker.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, sys\n"
            "from pathlib import Path\n"
            "from time import sleep\n"
            "def stop(*args):\n"
            "    print('{\"type\":\"turn.completed\",\"usage\":{\"input_tokens\":5,\"output_tokens\":2}}', flush=True)\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "handoff = Path(os.environ['BB_HANDOFF_PATH'])\n"
            "handoff.with_suffix('.ready').touch()\n"
            "while not handoff.with_suffix('.release').exists(): sleep(0.02)\n",
            encoding="utf-8",
        )
        worker.chmod(0o700)
        first, second = [self.workflow / "handoffs" / ticket / "H-1.md" for ticket in ("T-1", "T-2")]
        processes = []
        try:
            for ticket in ("T-1", "T-2"):
                monitor = subprocess.Popen([self.cli, "monitor", ticket, "1", "--", worker],
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                processes.append(monitor)
            deadline = monotonic() + 5
            while not all(path.with_suffix(".ready").exists() for path in (first, second)) and monotonic() < deadline:
                sleep(0.02)
            self.assertTrue(first.with_suffix(".ready").exists() and second.with_suffix(".ready").exists())
            with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True) as board:
                try:
                    url = board.stdout.readline().strip().split()[-1]
                    with urlopen(url, timeout=5) as response:
                        html = response.read().decode()
                    self.assertIn("Worker monitors", html)
                    self.assertIn("Not monitored", html)
                    self.assertEqual(html.count(">Stop monitor</button>"), 2)
                    token = re.search(r"name='token' value='([^']+)'", html)[1]
                    monitor_id = json.loads(first.with_suffix(".runtime.json").read_text())["monitor_id"]
                    fields = {"token": token, "ticket": "T-1", "attempt": 1, "monitor": monitor_id}

                    def stop(values):
                        return urlopen(Request(url + "/worker-monitors/stop",
                                               data=urlencode(values).encode()), timeout=5)

                    with self.assertRaises(HTTPError) as invalid:
                        stop({**fields, "token": "wrong"})
                    self.assertEqual(invalid.exception.code, 403)
                    with self.assertRaises(HTTPError) as stale:
                        stop({**fields, "monitor": "0" * 32})
                    self.assertEqual(stale.exception.code, 409)
                    self.assertIsNone(processes[0].poll())

                    with stop(fields) as stopped:
                        self.assertEqual(stopped.status, 202)
                    self.assertEqual(processes[0].wait(timeout=5), 0)
                    self.assertIsNone(processes[1].poll())
                    runtime = json.loads(first.with_suffix(".runtime.json").read_text())
                    self.assertEqual(runtime["phase"], "interrupted")
                    self.assertEqual(runtime["stop_source"], "board")
                    with urlopen(url + "/worker-monitors", timeout=5) as response:
                        monitors = response.read().decode()
                    self.assertIn("Interrupted", monitors)
                    self.assertEqual(monitors.count(">Stop monitor</button>"), 1)
                    with urlopen(url, timeout=5) as response:
                        self.assertIn("Input 5", response.read().decode())
                finally:
                    board.terminate()
        finally:
            for handoff in (first, second):
                handoff.with_suffix(".release").touch()
            for process in processes:
                process.wait(timeout=5)

    def test_malformed_records_do_not_block_other_tickets(self):
        for name in ("T-1", "T-2", "T-3"):
            self.new_ticket(name)
        self.run_cli(self.cli, "assign", "T-1", "worker-1")
        self.run_cli(self.cli, "assign", "T-3", "worker-3")
        self.record_pass("T-1")
        (self.workflow / "tickets/T-2.md").write_text("broken", encoding="utf-8")
        (self.workflow / "handoffs/T-3/H-1.md").write_text("broken", encoding="utf-8")
        self.run_cli(self.cli, "done", "T-1", "--merge-ref", "commit")
        self.run_cli(self.cli, "board")
        html = (self.workflow / "board.html").read_text(encoding="utf-8")
        self.assertIn("Merged · commit", html)
        for name in ("T-2", "T-3"):
            self.assertIn(name, html)
            self.assertNotIn(f"<h3>Ticket {name}</h3>", html)

    def test_invalid_model_catalog_is_reported_and_preserved(self):
        output = self.project / "provider_models.json"
        for content in ("{", '{"providers": []}'):
            with self.subTest(content=content):
                output.write_text(content, encoding="utf-8")
                result = self.run_cli(self.cli, "models", "--provider", "codex", "--output", output, status=1)
                self.assertIn(str(output), result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(output.read_text(encoding="utf-8"), content)

    def test_concurrent_model_refreshes_preserve_both_providers(self):
        output = self.project / "provider_models.json"
        providers = ("codex", "claude-code")
        fixture = """
from pathlib import Path
import sys
from time import monotonic, sleep
import sync_models

output = Path(sys.argv[1])
provider = sys.argv[2]

def refresh(name):
    (output.parent / name).touch()
    deadline = monotonic() + 5
    while not all((output.parent / name).exists() for name in ('codex', 'claude-code')):
        if monotonic() >= deadline:
            raise RuntimeError('both refreshes must reach the provider')
        sleep(0.02)
    return {'models': [{'id': name}], 'source': 'fixture'}

sync_models.refresh = refresh
sys.argv = ['sync_models.py', '--provider', provider, '--output', str(output)]
sys.exit(sync_models.main())
"""
        processes = [
            subprocess.Popen([sys.executable, "-B", "-c", fixture, output, provider],
                             cwd=self.workflow, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for provider in providers
        ]
        try:
            for process in processes:
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, stdout + stderr)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate()
        self.assertEqual(set(json.loads(output.read_text())["providers"]), set(providers))

    def test_partial_model_refresh_preserves_failed_provider(self):
        output = self.project / "provider_models.json"
        previous = {"models": [{"id": "prior-codex"}], "source": "fixture"}
        output.write_text(json.dumps({"providers": {"codex": previous}}))
        updated = {"models": [{"id": "new-claude"}], "source": "fixture"}
        argv = ["sync_models.py", "--provider", "codex", "--provider", "claude-code", "--output", str(output)]
        with patch.object(sys, "argv", argv), patch.object(
            sync_models, "refresh", side_effect=[RuntimeError("unavailable"), updated],
        ):
            self.assertEqual(sync_models.main(), 1)
        self.assertEqual(json.loads(output.read_text())["providers"], {"codex": previous, "claude-code": updated})

    def test_local_manifest_requires_unique_files_and_entry_point(self):
        manifest = self.project / "install-manifest.txt"
        (self.project / "workflow.py").touch()
        cases = (
            ("install-manifest.txt\nworkflow.py\nworkflow.py\n", "Duplicate path"),
            ("install-manifest.txt\n", "must include itself and the workflow entry point"),
            ("install-manifest.txt\nworkflow.py\nmissing.py\n", "Expected a regular workflow file"),
        )
        for content, message in cases:
            with self.subTest(content=content), patch.object(workflow_install, "ROOT", self.project.resolve()):
                manifest.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(WorkflowError, message):
                    workflow_install.package_files()
