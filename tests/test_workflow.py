import faulthandler
import json
import os
from contextlib import ExitStack
from pathlib import Path
import re
import select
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
import workflow_board
import workflow_queue
from workflow_store import WorkflowError, load_ticket


ROOT = Path(__file__).resolve().parents[1]


class InitModelSyncTests(unittest.TestCase):
    def test_init_syncs_installed_catalog_and_keeps_install_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            with patch.object(workflow_install.subprocess, "run") as run:
                run.return_value.returncode = 1
                workflow_install.init_project(project)
            run.assert_called_once_with(
                [sys.executable, "-B", str(project / ".bb" / "sync_models.py")], check=False
            )
            self.assertTrue((project / ".bb" / "AI.md").is_file())

    def test_queue_provider_flags_include_full_permission_and_keep_agy_prompt_position(self):
        providers = workflow_queue.PROVIDERS
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", providers["codex"][2])
        self.assertIn("--dangerously-skip-permissions", providers["claude-code"][2])
        self.assertEqual(providers["antigravity"][2], ("--dangerously-skip-permissions", "-p"))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        self.run_cli("git", "-C", self.project, "init", "-q")
        self.run_cli("git", "-C", self.project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                     "commit", "--allow-empty", "-qm", "Initial commit")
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
                     "--check", "Tests passed", "--reference", "commit", "--evidence", "https://example.invalid/evidence")

    def test_worker_question_waits_for_board_answer_and_keeps_attempt(self):
        self.new_ticket("T-1")
        script = ("import os, subprocess, sys; "
                  "answer = subprocess.check_output([os.environ['BB_CLI_PATH'], 'ask', 'Which option?'], text=True); "
                  "print('ANSWER=' + answer.strip(), flush=True); "
                  "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'BLOCKED', '--summary', 'Answered', '--blocker', answer.strip()], check=True)")
        with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as board:
            worker = None
            try:
                url = board.stdout.readline().strip().split()[-1]
                with urlopen(url, timeout=5) as response:
                    html = response.read().decode()
                token = re.search(r"name='token' value='([^']+)'", html)[1]
                worker = subprocess.Popen([self.cli, "run", "T-1", "worker-1", "--", sys.executable, "-c", script],
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                path = self.workflow / "handoffs/T-1/H-1.questions.runtime.json"
                deadline = monotonic() + 15
                while not path.exists() and monotonic() < deadline:
                    sleep(.1)
                self.assertTrue(path.exists())
                question = json.loads(path.read_text())[0]
                self.assertEqual(question['status'], 'waiting')
                with urlopen(url + '/worker-monitors', timeout=5) as response:
                    view = response.read().decode()
                self.assertIn('Waiting for input', view)
                self.assertIn('Which option?', view)
                fields = {'token': token, 'ticket': 'T-1', 'attempt': '1', 'monitor': question['monitor'],
                          'question': question['id'], 'answer': 'Use option A'}
                def submit(values):
                    return urlopen(Request(url + '/worker-monitors/answer', data=urlencode(values).encode()), timeout=5)
                with self.assertRaises(HTTPError) as invalid:
                    submit({**fields, 'question': '0' * 32})
                self.assertEqual(invalid.exception.code, 409)
                with submit(fields) as response:
                    self.assertEqual(response.status, 202)
                with self.assertRaises(HTTPError) as duplicate:
                    submit(fields)
                self.assertEqual(duplicate.exception.code, 409)
                stdout, stderr = worker.communicate(timeout=15)
                self.assertEqual(worker.returncode, 0, stderr)
                self.assertIn('ANSWER=Use option A', stdout)
                self.assertEqual(json.loads(path.read_text())[0]['status'], 'received')
                with urlopen(url, timeout=5) as response:
                    html = response.read().decode()
                self.assertIn('Use option A', html)
                self.assertIn('Which option?', html)
            finally:
                if worker and worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=10)
                board.terminate()
                board.wait(timeout=10)

    def test_live_board_creates_ticket_and_rejects_invalid_requests(self):
        with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as board:
            try:
                url = board.stdout.readline().strip().split()[-1]
                with urlopen(url, timeout=5) as response:
                    html = response.read().decode()
                token = re.search(r"name='token' value='([^']+)'", html)[1]
                fields = {"token": token, "title": "Board ticket",
                          "description": "Do the work", "acceptance": "Checks pass", "domain": "frontend"}
                def submit(values):
                    return urlopen(Request(url + "/tickets/create", data=urlencode(values).encode()), timeout=5)
                with self.assertRaises(HTTPError) as invalid:
                    submit({**fields, "token": "wrong"})
                self.assertEqual(invalid.exception.code, 403)
                with submit(fields) as response:
                    self.assertEqual(response.status, 201)
                with submit(fields) as response:
                    self.assertEqual(response.status, 201)
                self.assertTrue((self.workflow / "tickets" / "T-2.md").is_file())
                with urlopen(url, timeout=5) as response:
                    self.assertIn("Board ticket", response.read().decode())
                self.assertIn('"domain": "frontend"', (self.workflow / "tickets" / "T-1.md").read_text())
            finally:
                board.terminate()
                board.wait(timeout=10)

    def test_live_board_edits_ticket_and_detects_stale_form(self):
        self.new_ticket("T-1")
        with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as board:
            try:
                url = board.stdout.readline().strip().split()[-1]
                with urlopen(url, timeout=5) as response:
                    html = response.read().decode()
                token = re.search(r"name='token' value='([^']+)'", html)[1]
                ticket, body = load_ticket(self.workflow, "T-1")
                revision = workflow_board.ticket_revision(ticket, body)
                self.assertNotIn("Edit ticket", html)
                self.assertNotIn("Create ticket", html)
                fields = {"token": token, "ticket": "T-1", "revision": revision,
                          "title": "New title", "body": "# Ticket T-1\n\n## Custom\n\nKept content"}
                def submit(values):
                    return urlopen(Request(url + "/tickets/edit", data=urlencode(values).encode()), timeout=5)
                with self.assertRaises(HTTPError) as invalid:
                    submit({**fields, "token": "wrong"})
                self.assertEqual(invalid.exception.code, 403)
                with submit(fields) as response:
                    self.assertEqual(response.status, 200)
                record = (self.workflow / "tickets" / "T-1.md").read_text()
                self.assertIn('"title": "New title"', record)
                self.assertIn("# New title\n\n## Custom\n\nKept content", record)
                self.assertIn('"dependencies": []', record)
                with self.assertRaises(HTTPError) as stale:
                    submit(fields)
                self.assertEqual(stale.exception.code, 409)
                self.assertEqual(record, (self.workflow / "tickets" / "T-1.md").read_text())
            finally:
                board.terminate()
                board.wait(timeout=10)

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
                                      "--summary", "Early result", "--evidence", "https://example.invalid/evidence", status=1)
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
        self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD")
        self.run_cli(self.cli, "board")
        html = board.read_text()
        self.assertIn("Merged · HEAD", html)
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
                    self.assertEqual(html.count(">Stop worker</button>"), 2)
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
                    self.assertEqual(monitors.count(">Stop worker</button>"), 1)
                    with urlopen(url, timeout=5) as response:
                        self.assertIn("Input 5", response.read().decode())
                finally:
                    board.terminate()
        finally:
            for handoff in (first, second):
                handoff.with_suffix(".release").touch()
            for process in processes:
                process.wait(timeout=5)

    def test_board_queue_waits_for_monitor_and_pauses_for_retry_or_skip(self):
        faulthandler.dump_traceback_later(90, exit=True)
        self.addCleanup(faulthandler.cancel_dump_traceback_later)
        for identifier in ("T-1", "T-2", "T-3", "T-4"):
            self.new_ticket(identifier)
        self.run_cli("git", "-C", self.project, "branch", "ticket/second")
        self.run_cli(self.cli, "assign", "T-2", "queue-worker", "--branch", "ticket/second")
        worker = self.project / "codex"
        worker.write_text(
            f"#!{sys.executable}\n"
            "import os, subprocess, sys\n"
            "from pathlib import Path\n"
            "from time import sleep\n"
            "assert sys.argv[1:4] == ['exec', '--json', '--dangerously-bypass-approvals-and-sandbox']\n"
            "handoff = Path(os.environ['BB_HANDOFF_PATH'])\n"
            "ticket = handoff.parent.name\n"
            "assert Path.cwd() == Path(os.environ['BB_WORKTREE_PATH'])\n"
            "assert Path.cwd() == handoff.parents[2] / '.worktrees' / ticket / handoff.stem\n"
            "branch = subprocess.check_output(['git', 'symbolic-ref', 'HEAD'], text=True).strip()\n"
            "expected = 'ticket/second' if ticket == 'T-2' else f'bb/{ticket}/{handoff.stem}'\n"
            "assert branch == f'refs/heads/{expected}' and os.environ['BB_WORKER_BRANCH'] == expected\n"
            "assert Path(os.environ['BB_GUIDE_PATH']).is_file()\n"
            "assert not Path('local-only').exists()\n"
            "if ticket in ('T-1', 'T-4'): assert Path('change-T-2').is_file()\n"
            "if ticket == 'T-4': assert Path('change-T-1').is_file()\n"
            "if ticket != 'T-3':\n"
            "    verdict = 'FAIL' if ticket == 'T-1' and handoff.stem == 'H-1' else 'PASS'\n"
            "    name = f'change-{ticket}'\n"
            "    evidence = Path(os.environ['BB_EVIDENCE_DIR']) / 'verification.txt'\n"
            "    evidence.write_text(ticket)\n"
            "    if verdict == 'PASS' and not (ticket == 'T-4' and handoff.stem == 'H-1'):\n"
            "        Path(name).write_text(ticket)\n"
            "        subprocess.run(['git', 'add', name], check=True)\n"
            "        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',\n"
            "                        'commit', '-qm', ticket], check=True)\n"
            "    subprocess.run([os.environ['BB_CLI_PATH'], 'report', verdict, '--summary', 'Checked',\n"
            "                    '--check', 'Verified', '--reference', 'fixture', '--evidence', str(evidence)], check=True)\n"
            "if ticket == 'T-2':\n"
            "    (Path(os.environ['BB_EVIDENCE_DIR']) / 'unreported.txt').write_text('preserve')\n"
            "    Path('local-only').touch()\n"
            "    handoff.with_suffix('.ready').touch()\n"
            "    while not handoff.with_suffix('.release').exists(): sleep(0.02)\n"
            "print('{\"type\":\"turn.completed\",\"usage\":{\"input_tokens\":5,\"output_tokens\":2}}', flush=True)\n",
            encoding="utf-8",
        )
        worker.chmod(0o700)
        env = {**os.environ, "PATH": f"{self.project}{os.pathsep}{os.environ['PATH']}"}
        handoffs = self.workflow / "handoffs"
        first = handoffs / "T-2" / "H-1.md"

        def wait_for(read, predicate):
            deadline = monotonic() + 5
            while monotonic() < deadline:
                value = read()
                if predicate(value):
                    return value
                sleep(0.02)
            self.fail(f"Timed out waiting for queue state: {read()}")

        with ExitStack() as stack:
            def stop_board(process):
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)

            def start_board():
                process = stack.enter_context(subprocess.Popen(
                    [self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, env=env,
                ))
                stack.callback(stop_board, process)
                if not select.select([process.stdout], [], [], 10)[0]:
                    self.fail("Board did not publish its listening URL.")
                address = process.stdout.readline().strip()
                self.assertIn("Board available at http://127.0.0.1:", address)
                return process, address.split()[-1]

            board, url = start_board()
            try:
                def read(path):
                    with urlopen(url + path, timeout=5) as response:
                        return response.read().decode()

                token = re.search(r"name='token' value='([^']+)'", read("/"))[1]

                def submit(path, **fields):
                    request = Request(url + "/worker-queue/" + path,
                                      data=urlencode({"token": token, **fields}, doseq=True).encode())
                    with urlopen(request, timeout=5) as response:
                        self.assertEqual(response.status, 202)

                def revision(html):
                    return re.search(r"name='revision' value='([^']+)'", html)[1]

                def queue():
                    return read("/worker-queue")

                branch = self.run_cli("git", "-C", self.project, "symbolic-ref", "--short", "HEAD").stdout.strip()
                self.run_cli("git", "-C", self.project, "config", "remote.origin.url", ".")
                self.run_cli("git", "-C", self.project, "config", "remote.origin.fetch",
                             "+refs/heads/*:refs/remotes/origin/*")
                self.run_cli("git", "-C", self.project, "config", f"branch.{branch}.remote", "origin")
                self.run_cli("git", "-C", self.project, "config", f"branch.{branch}.merge", "refs/heads/integration")

                def merge_commit(worker_branch):
                    commit = self.run_cli("git", "-C", self.project, "rev-parse", worker_branch).stdout.strip()
                    self.run_cli("git", "-C", self.project, "update-ref", "refs/remotes/origin/integration", commit)
                    return commit

                fields = dict(provider="codex", worker="queue-worker", ticket=["T-2", "T-1", "T-3", "T-4"])
                with self.assertRaises(HTTPError) as invalid:
                    submit("start", **{**fields, "token": "wrong"})
                self.assertEqual(invalid.exception.code, 403)
                submit("start", **fields)
                wait_for(first.with_suffix(".ready").exists, bool)
                self.assertIn("T-2 H-1</a> <span class='badge'>Running", queue())
                self.assertFalse((handoffs / "T-1").exists())
                stop_board(board)
                board, url = start_board()
                token = re.search(r"name='token' value='([^']+)'", read("/"))[1]
                self.assertIn("T-2 H-1</a> <span class='badge'>Running", queue())
                self.assertFalse((handoffs / "T-2/H-2.md").exists())
                with self.assertRaises(HTTPError) as active:
                    submit("start", **fields)
                self.assertEqual(active.exception.code, 409)
                first.with_suffix(".release").touch()

                awaiting = wait_for(queue, lambda html: "Queue awaiting merge" in html)
                self.assertTrue((self.workflow / '.evidence/T-2/H-1/verification.txt').is_file())
                stop_board(board)
                board, url = start_board()
                token = re.search(r"name='token' value='([^']+)'", read("/"))[1]
                awaiting = wait_for(queue, lambda html: "Queue awaiting merge" in html)
                self.assertFalse((handoffs / "T-1").exists())
                self.assertTrue((self.workflow / ".worktrees/T-2/H-1/local-only").exists())
                unmerged = self.run_cli("git", "-C", self.project, "rev-parse", "ticket/second").stdout.strip()
                with self.assertRaises(HTTPError) as rejected:
                    submit("merge", revision=revision(awaiting), reference=unmerged)
                self.assertEqual(rejected.exception.code, 409)
                with self.assertRaises(HTTPError) as dirty:
                    submit("merge", revision=revision(awaiting), reference=merge_commit("ticket/second"))
                self.assertEqual(dirty.exception.code, 409)
                blocked = wait_for(queue, lambda html: "Queue paused" in html)
                self.assertIn("contains local changes or files", blocked)
                self.assertTrue((self.workflow / '.evidence/T-2/H-1/verification.txt').is_file())
                self.assertFalse((handoffs / "T-1").exists())
                stop_board(board)
                board, url = start_board()
                token = re.search(r"name='token' value='([^']+)'", read("/"))[1]
                blocked = wait_for(queue, lambda html: "Queue paused" in html)
                self.assertFalse((handoffs / "T-1").exists())
                (self.workflow / ".worktrees/T-2/H-1/local-only").unlink()
                submit("resolve", action="retry", revision=revision(blocked))

                evidence_blocked = wait_for(queue, lambda html: "Unreported files remain" in html)
                self.assertTrue((self.workflow / '.evidence/T-2/H-1/verification.txt').is_file())
                self.assertTrue((self.workflow / '.evidence/T-2/H-1/unreported.txt').is_file())
                (self.workflow / '.evidence/T-2/H-1/unreported.txt').unlink()
                submit("resolve", action="retry", revision=revision(evidence_blocked))

                failed = wait_for(queue, lambda html: "Worker reported FAIL" in html)
                self.assertIn("T-2 H-1</a> <span class='badge'>Done", failed)
                self.assertIn("Input 5", read("/"))
                self.assertFalse((handoffs / "T-3").exists())
                retry_revision = revision(failed)
                submit("resolve", action="retry", revision=retry_revision)
                awaiting = wait_for(queue, lambda html: "Queue awaiting merge" in html)
                self.assertFalse((handoffs / "T-3").exists())
                merged = merge_commit("bb/T-1/H-2")
                stop_board(board)
                self.run_cli(self.cli, "done", "T-1", "--merge-ref", merged)
                board, url = start_board()
                token = re.search(r"name='token' value='([^']+)'", read("/"))[1]
                missing = wait_for(queue, lambda html: "without a passing worker verdict" in html)
                self.assertIn("T-1 H-2</a> <span class='badge'>Done", missing)
                self.assertFalse((handoffs / "T-4").exists())
                with self.assertRaises(HTTPError) as stale:
                    submit("resolve", action="skip", revision=retry_revision)
                self.assertEqual(stale.exception.code, 409)
                submit("resolve", action="skip", revision=revision(missing))
                awaiting = wait_for(queue, lambda html: "Queue awaiting merge" in html)
                self.run_cli(self.cli, "request-changes", "T-4", "--attempt", "1", "--notes", "Revise fixture")
                changes = wait_for(queue, lambda html: "Queue awaiting changes" in html)
                with self.assertRaises(HTTPError) as stale_review:
                    submit("merge", revision=revision(awaiting), reference=merge_commit("bb/T-4/H-1"))
                self.assertEqual(stale_review.exception.code, 409)
                submit("resolve", action="retry", revision=revision(changes))
                awaiting = wait_for(queue, lambda html: "T-4 H-2</a> <span class='badge'>Awaiting merge" in html)
                submit("merge", revision=revision(awaiting), reference=merge_commit("bb/T-4/H-2"))
                finished = wait_for(queue, lambda html: "Queue finished" in html)
                self.assertIn("T-3 H-1</a> <span class='badge'>Skipped", finished)
                self.assertIn("T-4 H-2</a> <span class='badge'>Done", finished)
                self.assertIn('"result": "PASS"', (handoffs / "T-4" / "H-2.md").read_text())
                self.assertFalse((self.project / "change-T-2").exists())
                self.assertFalse((self.workflow / ".worktrees/T-2/H-1").exists())
                self.assertFalse((self.workflow / '.evidence/T-2/H-1/verification.txt').exists())
                self.assertIn('Managed temporary evidence was removed', (handoffs / 'T-2/H-1.md').read_text())
                self.run_cli("git", "-C", self.project, "show-ref", "--verify", "--quiet",
                             "refs/heads/ticket/second", status=1)
            finally:
                if first.exists():
                    first.with_suffix(".release").touch()

    def test_github_merge_requires_the_reviewed_pr_head_and_successful_checks(self):
        self.new_ticket("T-1")
        pr = "https://github.com/example/project/pull/12"
        self.run_cli("git", "-C", self.project, "remote", "add", "origin", "git@github.com:example/project.git")
        command = [
            sys.executable, "-c",
            "import os, subprocess, sys\n"
            "from pathlib import Path\n"
            "Path('feature').write_text('reviewed')\n"
            "subprocess.run(['git', 'add', 'feature'], check=True)\n"
            "subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', "
            "'commit', '-qm', 'Worker change'], check=True)\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Checked', "
            "'--check', 'Verified', '--reference', sys.argv[1], '--evidence', 'https://example.invalid/evidence'], check=True)\n", pr,
        ]
        self.run_cli(self.cli, "run", "T-1", "worker", "--", *command)
        self.run_cli("git", "-C", self.project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                     "merge", "--no-ff", "-m", "Merge pull request #12",
                     "bb/T-1/H-1")
        branch = self.run_cli("git", "-C", self.project, "symbolic-ref", "--short", "HEAD").stdout.strip()
        head = self.run_cli("git", "-C", self.project, "rev-parse", "bb/T-1/H-1").stdout.strip()
        merged = self.run_cli("git", "-C", self.project, "rev-parse", "HEAD").stdout.strip()
        response = self.project / "pr.json"
        runs = self.project / "runs.json"
        statuses = self.project / "statuses.json"
        gh = self.project / "gh"
        gh.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
                      f"if sys.argv[1:4] == ['pr', 'view', {pr!r}]:\n"
                      "    assert sys.argv[4] == '--json'\n"
                      "    path = 'pr.json'\n"
                      "else:\n"
                      "    assert sys.argv[1] == 'api' and '--paginate' in sys.argv and '--slurp' in sys.argv\n"
                      f"    assert sys.argv[2].startswith('repos/example/project/commits/{head}/')\n"
                      "    path = 'runs.json' if '/check-runs?' in sys.argv[2] else 'statuses.json'\n"
                      "print(Path(path).read_text())\n", encoding="utf-8")
        gh.chmod(0o700)
        record = {
            "url": pr, "state": "MERGED", "baseRefName": branch, "headRefName": "bb/T-1/H-1",
            "headRefOid": head, "mergeCommit": {"oid": merged}, "reviewDecision": "APPROVED",
        }
        check = {"name": "Tests", "head_sha": head, "status": "completed", "conclusion": "success"}
        statuses.write_text(json.dumps([{"sha": head, "statuses": []}]), encoding="utf-8")
        worktree = self.workflow / ".worktrees/T-1/H-1"
        with patch.dict(os.environ, {"PATH": f"{self.project}{os.pathsep}{os.environ['PATH']}"}):
            runs.write_text(json.dumps([{"check_runs": [check]}]), encoding="utf-8")
            for override, reason in (
                ({"headRefOid": merged}, "does not match the handoff"),
                ({"mergeCommit": {"oid": head}}, "does not match the merged GitHub pull request"),
                ({"reviewDecision": "CHANGES_REQUESTED"}, "still reports required review or requested changes"),
            ):
                response.write_text(json.dumps({**record, **override}), encoding="utf-8")
                result = self.run_cli(self.cli, "done", "T-1", "--merge-ref", merged, status=1)
                self.assertIn(reason, result.stderr)
                self.assertTrue(worktree.is_dir())
            response.write_text(json.dumps(record), encoding="utf-8")
            for checks, reason in (
                ([{**check, "head_sha": merged}], "for a different commit"),
                ([{**check, "status": "in_progress", "conclusion": None}], "has not passed"),
                ([], "no successful CI check"),
            ):
                runs.write_text(json.dumps([{"check_runs": checks}]), encoding="utf-8")
                result = self.run_cli(self.cli, "done", "T-1", "--merge-ref", merged, status=1)
                self.assertIn(reason, result.stderr)
                self.assertTrue(worktree.is_dir())
            runs.write_text(json.dumps([{"check_runs": [check]}]), encoding="utf-8")
            statuses.write_text(json.dumps([{"sha": head, "statuses": [{"context": "External CI", "state": "failure"}]}]),
                                encoding="utf-8")
            rejected = self.run_cli(self.cli, "done", "T-1", "--merge-ref", merged, status=1)
            self.assertIn("External CI has not passed", rejected.stderr)
            history = json.loads((self.workflow / "tickets/T-1.md").read_text().splitlines()[1])
            self.assertIsNone(history["merge"])
            statuses.write_text(json.dumps([{"sha": head, "statuses": []}]), encoding="utf-8")
            self.run_cli(self.cli, "done", "T-1", "--merge-ref", merged)
        ticket = json.loads((self.workflow / "tickets/T-1.md").read_text().splitlines()[1])
        self.assertEqual(ticket["merge"]["github"]["head"], head)
        self.assertEqual(ticket["merge"]["github"]["checks"], [{"name": "Tests", "outcome": "SUCCESS"}])
        self.assertFalse(worktree.exists())

    def test_monitor_refuses_branch_checked_out_elsewhere(self):
        self.new_ticket("T-1")
        branch = self.run_cli("git", "-C", self.project, "symbolic-ref", "--short", "HEAD").stdout.strip()
        self.run_cli(self.cli, "assign", "T-1", "worker", "--branch", branch)
        marker = self.project / "ran-worker"
        result = self.run_cli(self.cli, "monitor", "T-1", "1", "--", "touch", marker, status=1)
        self.assertIn("Git worktree failed", result.stderr)
        self.assertFalse(marker.exists())
        runtime = json.loads((self.workflow / "handoffs/T-1/H-1.runtime.json").read_text())
        self.assertEqual(runtime["phase"], "launch_failed")
        self.assertIn("Git worktree failed", runtime["worktree_error"])
        self.assertEqual(self.run_cli("git", "-C", self.project, "symbolic-ref", "--short", "HEAD").stdout.strip(),
                         branch)
        self.run_cli("git", "-C", self.project, "checkout", "-qb", "fixture/coordinator")
        self.run_cli(self.cli, "monitor", "T-1", "1", "--", "touch", "ran-worker")
        self.assertTrue((self.workflow / ".worktrees/T-1/H-1/ran-worker").exists())
        self.assertFalse(marker.exists())

    def test_monitor_keeps_staged_verdict_if_worker_switches_branch(self):
        self.new_ticket("T-1")
        command = [
            sys.executable, "-c",
            "import os, subprocess\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Checked', "
            "'--check', 'Verified', '--reference', 'fixture', '--evidence', 'https://example.invalid/evidence'], check=True)\n"
            "subprocess.run(['git', 'checkout', '-qb', 'fixture/changed-branch'], check=True)\n",
        ]
        result = self.run_cli(self.cli, "run", "T-1", "worker", "--", *command, status=1)
        self.assertIn("does not match worker branch bb/T-1/H-1", result.stderr)
        handoff = self.workflow / "handoffs/T-1/H-1.md"
        self.assertIsNone(json.loads(handoff.read_text().splitlines()[1])["result"])
        self.assertTrue(handoff.with_suffix(".result.runtime.json").exists())

    def test_squash_merge_cleanup_keeps_unmerged_commits(self):
        self.new_ticket("T-1")
        command = [
            sys.executable, "-c",
            "import os, subprocess\n"
            "from pathlib import Path\n"
            "Path('feature').write_text('approved')\n"
            "subprocess.run(['git', 'add', 'feature'], check=True)\n"
            "subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', "
            "'commit', '-qm', 'Worker change'], check=True)\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Checked', "
            "'--check', 'Verified', '--reference', 'fixture', '--evidence', 'https://example.invalid/evidence'], check=True)\n",
        ]
        self.run_cli(self.cli, "run", "T-1", "worker", "--", *command)
        worktree = self.workflow / ".worktrees/T-1/H-1"
        self.run_cli("git", "-C", self.project, "merge", "--squash", "bb/T-1/H-1")
        self.run_cli("git", "-C", self.project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                     "commit", "-qm", "Squash merge")
        self.run_cli("git", "-C", worktree, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                     "commit", "--allow-empty", "-qm", "Worker commit after review")
        # Same tree alone cannot prove that a later commit was part of the reviewed PR.
        result = self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD", status=1)
        self.assertIn("contains changes outside the verified merge", result.stderr)
        self.assertTrue(worktree.is_dir())
        self.run_cli("git", "-C", worktree, "branch", "fixture/preserve-late-commit")
        self.run_cli("git", "-C", worktree, "reset", "--hard", "HEAD^")
        self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD")
        self.assertFalse(worktree.exists())
        self.run_cli("git", "-C", self.project, "show-ref", "--verify", "--quiet", "refs/heads/bb/T-1/H-1", status=1)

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
            self.assertNotIn(f"data-ticket='{name}'", html)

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
