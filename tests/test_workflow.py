import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from bb_mini import models as sync_models
from bb_mini import install as workflow_install
from bb_mini import __version__
from bb_mini.blockers import merge_refusals, record_merges
from bb_mini.board.registry import ask_board, board_id, registry_dir
from bb_mini.board.server import BoardServer, open_board_server, render_board, render_monitors, times_overview, worker_times
from bb_mini.checks import check_logs, keep_run, unstable
from bb_mini.cleanup import cleanup_options
from bb_mini.github import merge_options
from bb_mini.start import main_branch, main_sides, refresh, start_options
from bb_mini.store import WorkflowError, load_attempts, monitor_lock
from bb_mini.workers.launch import change_ticket, worker_choices, worker_command
from bb_mini.workers.monitor import process_start_marker
from bb_mini.worktree import branch_name, project_git
from tests.support import fake_github, stub_provider_clis


ROOT = Path(__file__).resolve().parents[1]
setUpModule = stub_provider_clis


class InitModelSyncTests(unittest.TestCase):
    def test_init_syncs_installed_catalog_and_keeps_install_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            with patch.object(workflow_install.subprocess, "run") as run:
                run.return_value.returncode = 1
                workflow_install.init_project(project)
            run.assert_called_once_with(
                [sys.executable, "-B", str(project / ".bb" / "workflow.py"), "models"], check=False
            )
            self.assertTrue((project / ".bb" / "AI.md").is_file())



class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        self.run_cli("git", "-C", self.project, "init", "-q", "-b", "main")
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

    def test_board_starts_without_looking_up_the_machine_name(self):
        with patch("socket.getfqdn", side_effect=AssertionError("DNS lookup")):
            with BoardServer(("127.0.0.1", 0), None) as server:
                self.assertGreater(server.server_port, 0)

    def test_board_takes_a_free_port_and_stops_by_command(self):
        def serve(*arguments):
            return subprocess.run([self.cli, "serve", *arguments], capture_output=True, text=True, timeout=20)
        self.assertEqual(serve("--stop").stdout.strip(), "The Board is not running.")
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            busy = serve("--port", str(port))
            self.assertEqual(busy.returncode, 1)
            self.assertIn(f"Port {port} is in use", busy.stderr)
            with patch("bb_mini.board.server.DEFAULT_PORT", port), open_board_server(None, None) as server:
                self.assertGreater(server.server_port, port)
        with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as board:
            try:
                url = board.stdout.readline().strip().split()[-1]
                second = serve()
                self.assertEqual(second.returncode, 1)
                self.assertIn(f"already open at {url}. To stop it, run bb serve --stop.", second.stderr)
                stopped = serve("--stop")
                self.assertEqual((stopped.returncode, stopped.stdout.strip()), (0, "Board stopped."), stopped.stderr)
                self.assertEqual(board.wait(timeout=5), 0)
                self.assertEqual(board.stderr.read(), "")
            finally:
                if board.poll() is None:
                    board.terminate()
        # A record left by a Board that is gone must not lead to stopping whatever process has its number now.
        self.assertTrue((self.workflow / ".monitor-locks/board-server.json").exists())
        self.assertEqual(serve("--stop").stdout.strip(), "The Board is not running.")

    def test_open_boards_list_each_other(self):
        self.new_ticket("T-1")
        self.run_cli(self.cli, "assign", "T-1", "worker")
        with tempfile.TemporaryDirectory(prefix="other<b>") as directory:
            other = Path(directory)
            self.run_cli("git", "-C", other, "init", "-q")
            self.run_cli(ROOT / "bb", "init", other)
            boards = []
            def read(url, path):
                with urlopen(url + path, timeout=10) as response:
                    return response.read().decode()
            try:
                for cli in (self.cli, other / ".bb/bb"):
                    boards.append(subprocess.Popen([cli, "serve", "--port", "0"], stdout=subprocess.PIPE,
                                                   stderr=subprocess.DEVNULL, text=True))
                first, second = (board.stdout.readline().strip().split()[-1] for board in boards)
                self.assertIn(f"bb_mini {__version__}", read(first, "/"))
                self.assertEqual(json.loads(read(first, "/board-status"))["attention"], 1)
                listing = read(second, "/boards")
                self.assertIn(f"href='{first}/#monitors' data-attention-count='1'", listing)
                self.assertIn("1 needs you", listing)
                listing = read(first, "/boards")
                self.assertIn(f"href='{second}/' data-attention-count='0'", listing)
                self.assertIn("other&lt;b&gt;", listing)
                self.assertNotIn("other<b>", listing)
                # A killed Board leaves its entry behind; it must not be listed, even when another Board gets its port.
                boards[1].kill()
                boards[1].wait(timeout=5)
                self.assertNotIn(second, read(first, "/boards"))
                entry = registry_dir() / f"{board_id(other / '.bb')}.json"
                entry.write_text(json.dumps({"root": str((other / ".bb").resolve()), "port": int(first.rsplit(":", 1)[1])}))
                self.assertIsNone(ask_board(entry))
                self.run_cli(self.cli, "serve", "--stop")
                self.assertFalse((registry_dir() / f"{board_id(self.workflow)}.json").exists())
            finally:
                for board in boards:
                    board.kill()
                    board.wait(timeout=5)
                    board.stdout.close()

    def test_pass_needs_current_checks_and_proof_of_every_criterion(self):
        self.run_cli(self.cli, "new", "T-1", "--title", "Fix", "--description", "Fix it", "--acceptance", "It works", "--acceptance", "It is fast")
        script = r"""
import json, os, subprocess
from pathlib import Path
cli, evidence = os.environ['BB_CLI_PATH'], Path(os.environ['BB_EVIDENCE_DIR'])
steps = []
def bb(*arguments, cwd=None):
    result = subprocess.run([cli, *arguments], capture_output=True, text=True, cwd=cwd)
    steps.append([result.returncode, result.stdout, result.stderr])
def commit(text):
    Path('feature').write_text(text)
    subprocess.run(['git', 'add', '-A'], check=True)
    subprocess.run(['git', '-c', 'user.name=F', '-c', 'user.email=f@example.invalid', 'commit', '-qm', text], check=True)
def report(*more):
    bb('report', 'PASS', '--summary', 'Done', '--reference', 'commit', *more)
proof = ['--criterion', '1', 'Unit tests cover it', '--criterion', '2', 'timing.txt shows it', '--evidence', str(evidence / 'timing.txt')]
(evidence / 'timing.txt').write_text('1 ms')
grep = ['--', 'grep', '-q', 'fixed', 'feature']
Path('feature').write_text('broken')
report()                                                  # 0: uncommitted
commit('broken')
report()                                                  # 1: everything missing
bb('check', 'Regression', '--before-fix', '--', 'no-such-command-here')  # 2: cannot run, so it shows no bug
report()                                                  # 3
bb('check', '--before-fix', 'Regression', *grep)          # 4: fails, as it should
bb('check', 'Unit tests', *grep)                          # 5: fails
report(*proof)                                            # 6: failed check
Path('feature').write_text('fixed')
bb('check', 'Unit tests', *grep)                          # 7: passes before the commit
commit('fixed')
report('--criterion', '1', 'Trust me', '--criterion', '2', 'timing.txt', '--evidence', str(evidence / 'timing.txt'))  # 8: vague proof
commit('fixed, then edited')
report(*proof)                                            # 9: the code changed after the check
bb('check', 'Unit tests', '--', 'sh', '-c', 'echo password=hunter2; grep -q fixed feature')  # 10
bb('check', 'Regression', *grep)                          # 11
bb('check', 'Outside', '--', 'true', cwd='/')             # 12: wrong checkout
bb('check', 'Missing', '--', 'no-such-command-here')      # 13
report(*proof)                                            # 14: a check that cannot run
bb('check', 'Missing', '--', 'true')                      # 15
report(*proof)                                            # 16: accepted
Path(os.environ['STEPS']).write_text(json.dumps(steps))
"""
        steps_path = self.project / "steps.json"
        with patch.dict(os.environ, {"STEPS": str(steps_path)}):
            self.run_cli(self.cli, "run", "T-1", "worker", "--", sys.executable, "-c", script)
        steps = json.loads(steps_path.read_text())
        expected = {
            0: (1, "uncommitted changes"), 1: (1, "No check was run"), 2: (1, "the command did not run (exit code 127)"),
            3: (1, "Regression: did not run before the fix (exit code 127)"), 4: (0, "failed before the fix, as it should"),
            5: (1, "failed with exit code 1"), 6: (1, "Unit tests: failed with exit code 1"), 7: (0, "Unit tests: passed"),
            8: (1, "The proof of criterion 1 must name"), 9: (1, "the code changed after this check"), 10: (0, "passed"),
            11: (0, "Regression: passed"), 12: (1, "Run checks inside"), 13: (127, "no-such-command-here"),
            14: (1, "Missing: failed with exit code 127"), 15: (0, "passed"), 16: (0, "Submitted PASS"),
        }
        for index, (code, message) in expected.items():
            with self.subTest(step=index):
                self.assertEqual(steps[index][0], code, steps[index])
                self.assertIn(message, steps[index][1] + steps[index][2])
        self.assertIn('Criterion 2 has no proof: "It is fast"', steps[1][2])
        self.assertNotIn("criterion 2", steps[8][2])
        record = json.loads((self.workflow / "handoffs/T-1/H-1.md").read_text().splitlines()[1])
        self.assertEqual(record["result"], "PASS")
        self.assertEqual([(check["name"], check["runs"]) for check in record["verified_checks"]], [("Regression", 2), ("Unit tests", 3), ("Regression", 1), ("Missing", 2)])
        self.assertEqual(record["criteria"][1], {"criterion": "It is fast", "proof": "timing.txt shows it"})
        log = (self.workflow / ".evidence/T-1/H-1/check-2.log").read_text()
        self.assertIn("password=[redacted]", log)
        self.assertIn("[exit 0 after", log)
        self.assertNotIn("hunter2", (self.workflow / "handoffs/T-1/H-1.md").read_text())
        self.run_cli(self.cli, "board")
        board = (self.workflow / "board.html").read_text()
        self.assertIn("Failed first, as expected", board)
        self.assertIn("run 3 times", board)
        self.assertIn("<dt>It is fast</dt><dd>timing.txt shows it</dd>", board)
        # Submitted check logs must not get in the way of the cleanup after a merge.
        self.run_cli("git", "-C", self.project, "merge", "-q", "--ff-only", self.attempt("T-1", 1)["branch"])
        self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD")
        self.assertFalse((self.workflow / ".evidence/T-1/H-1").exists())

    def test_slow_check_runs_again_only_after_a_check_of_the_failure(self):
        checks = self.workflow / "bb_mini/checks.py"
        checks.write_text(checks.read_text().replace("SLOW_SECONDS = 60", "SLOW_SECONDS = 0.3"))
        self.new_ticket("T-1")
        script = r"""
import json, os, subprocess
from pathlib import Path
steps = []
def bb(*arguments):
    result = subprocess.run([os.environ['BB_CLI_PATH'], *arguments], capture_output=True, text=True)
    steps.append([result.returncode, result.stdout + result.stderr])
def commit(text):
    Path('feature').write_text(text)
    subprocess.run(['git', 'add', '-A'], check=True)
    subprocess.run(['git', '-c', 'user.name=F', '-c', 'user.email=f@example.invalid', 'commit', '-qm', text], check=True)
flag = Path(os.environ['STEPS']).with_name('ready')
full = ['--', 'sh', '-c', f'sleep 0.4; echo output; grep -q fixed feature && test -e {flag}']
part = ['--', 'grep', '-q', 'fixed', 'feature']
commit('broken')
bb('check', '--for', 'All tests', 'One test', *part)           # 0: nothing failed yet
bb('check', 'All tests', *full)                                # 1: fails slowly
bb('check', 'All tests', *full)                                # 2: refused
bb('check', 'Other name', *full)                               # 3: refused, the command is the same
bb('check', '--for', 'All tests', 'Trick', *full)              # 4: that is all of it
bb('check', '--for', 'All tests', 'One test', *part)           # 5: still broken
bb('check', 'All tests', *full)                                # 6: refused
commit('fixed')
bb('check', 'All tests', *full)                                # 7: refused, nobody checked the correction
bb('check', 'One test', '--for', 'All tests', *part)           # 8: passes
bb('check', 'All tests', *full)                                # 9: runs, and fails for a different reason
bb('check', 'All tests', *full)                                # 10: refused, the last part is older than this failure
flag.write_text('')
bb('check', 'All tests', '--anyway', 'The setup was missing', *full)  # 11: passes on the same code
commit('fixed and tidy')
bb('check', '--for', 'All tests', 'One test', *part)           # 12: it did not fail
bb('check', 'All tests', *full)                                # 13: a check that passed can run again
bb('report', 'PASS', '--summary', 'Done', '--reference', 'commit', '--criterion', '1', 'All tests cover it')  # 14
Path(os.environ['STEPS']).write_text(json.dumps(steps))
"""
        steps_path = self.project / ".git/steps.json"
        with patch.dict(os.environ, {"STEPS": str(steps_path)}):
            run = self.run_cli(self.cli, "run", "T-1", "worker", "--", sys.executable, "-c", script)
        refused = (1, "Do not run all of it again yet")
        expected = [(1, "--for names a check whose last run failed"), (1, "Then run only what failed: bb check --for 'All tests'"), refused, refused,
                    (1, "This command is all of All tests"), (1, "One test: failed"), refused, refused, (0, "Then run All tests again"),
                    (1, "All tests: failed"), refused, (0, "All tests: passed"), (1, "--for names a check whose last run failed"),
                    (0, "All tests: passed"), (0, "Submitted PASS")]
        steps = json.loads(steps_path.read_text())
        for index, ((code, message), step) in enumerate(zip(expected, steps, strict=True)):
            with self.subTest(step=index):
                self.assertEqual(step[0], code, step)
                self.assertIn(message, step[1])
        record = self.attempt("T-1", 1)
        whole, part = record["verified_checks"]
        self.assertEqual((whole["runs"], [run["exit_code"] for run in whole["history"]]), (4, [1, 1, 0]))
        self.assertEqual((part["for"], part["runs"]), ("All tests", 2))
        self.assertEqual(record["warnings"], ["All tests: failed, then passed on the same code. The test can be unstable.",
                                              "All tests: run again without a separate check of the failure. The setup was missing"])
        self.assertIn("Review warning: All tests: failed", run.stderr)
        self.assertIn("output", (self.workflow / ".evidence/T-1/H-1/check-1-run-1.log").read_text())
        read, _ = self.serve_board()
        board = read()
        self.assertRegex(board, r"<ol start='1'><li>Failed · exit 1 · [\d.]+ s · <a [^>]+>Output</a></li><li>Failed · exit 1 · [\d.]+ s · code changed")
        self.assertIn("same code · without a separate check: The setup was missing", board)
        self.assertIn("part of All tests", board)
        # The logs of earlier failures must not get in the way of the cleanup after a merge.
        self.run_cli("git", "-C", self.project, "merge", "-q", "--ff-only", record["branch"])
        self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD")
        self.assertFalse((self.workflow / ".evidence/T-1/H-1").exists())

    def test_only_the_last_failures_keep_their_output(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        check = {"name": "Tests", "command": "test", "log": "check-1.log", "exit_code": 1, "seconds": 1, "tree": "a", "runs": 0}
        for number in range(1, 26):
            (directory / "check-1.log").write_text(str(number))
            check = {**check, "runs": number, "history": keep_run(directory, dict(check, runs=number))}
        self.assertEqual(len(check["history"]), 20)
        self.assertEqual({path.name for path in directory.iterdir()}, {f"check-1-run-{number}.log" for number in (23, 24, 25)})
        self.assertEqual(check_logs(check)[1:], [f"check-1-run-{number}.log" for number in (23, 24, 25)])
        self.assertTrue(unstable({**check, "exit_code": 0}))
        self.assertFalse(unstable({**check, "exit_code": 0, "tree": "b"}))

    def test_untestable_work_passes_with_a_reason_and_a_warning(self):
        self.new_ticket("T-1")
        script = ("import os, subprocess\n"
                  "from pathlib import Path\n"
                  "note = Path(os.environ['BB_EVIDENCE_DIR'], 'before-after.txt'); note.write_text('old, new')\n"
                  "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Reworded', '--reference', 'commit', "
                  "'--skip', 'checks', 'Only a comment changed', '--criterion', '1', 'before-after.txt', '--evidence', str(note)], check=True)\n")
        run = self.run_cli(self.cli, "run", "T-1", "worker", "--", sys.executable, "-c", script)
        self.assertIn("No check was run: Only a comment changed", run.stderr)
        self.run_cli(self.cli, "board")
        self.assertIn("No check was run: Only a comment changed", (self.workflow / "board.html").read_text())

    def test_bug_and_interface_tickets_need_their_own_proof(self):
        for identifier, kind in (("T-1", "Bug"), ("T-2", "feature")):
            self.run_cli(self.cli, "new", identifier, "--title", "Fix", "--description", "Fix it", "--acceptance", "It works",
                         "--type", kind, "--domain", "frontend")
        script = r"""
import json, os, subprocess
from pathlib import Path
cli, evidence = os.environ['BB_CLI_PATH'], Path(os.environ['BB_EVIDENCE_DIR'])
steps = []
def bb(*arguments):
    result = subprocess.run([cli, *arguments], capture_output=True, text=True)
    steps.append([result.returncode, result.stderr])
def report(*more):
    bb('report', 'PASS', '--summary', 'Done', '--reference', 'commit', '--criterion', '1', 'Unit tests cover it', *more)
bb('check', 'Unit tests', '--', 'true')
report()                                                             # 1
if 'T-1' in os.environ['BB_HANDOFF_PATH']:
    bb('check', '--before-fix', 'Regression', '--', 'false')
    (evidence / 'after.PNG').write_bytes(b'image')
    report('--evidence', str(evidence / 'after.PNG'))                # 3
    bb('check', 'Regression', '--', 'true')
    report('--evidence', str(evidence / 'after.PNG'), '--skip', 'screenshot', 'Not needed')  # 5
else:
    report('--skip', 'pictures', 'No browser')                       # 2
    report('--skip', 'before-fix', 'Not a bug', '--skip', 'screenshot', 'No browser here')   # 3
Path(os.environ['STEPS']).write_text(json.dumps(steps))
"""
        steps_path = self.project / "steps.json"
        for identifier in ("T-1", "T-2"):
            with patch.dict(os.environ, {"STEPS": str(steps_path)}):
                self.run_cli(self.cli, "run", identifier, "worker", "--", sys.executable, "-c", script)
            steps = json.loads(steps_path.read_text())
            record = json.loads((self.workflow / f"handoffs/{identifier}/H-1.md").read_text().splitlines()[1])
            self.assertEqual(steps[1][0], 1)
            self.assertIn("no screenshot or recording", steps[1][1])
            self.assertEqual(steps[-1][0], 0, steps[-1])
            self.assertEqual(record["result"], "PASS")
            if identifier == "T-1":
                self.assertIn("no test failed before the fix", steps[1][1])
                self.assertIn("Regression: failed before the fix, but was not run after it", steps[3][1])
                self.assertNotIn("screenshot", steps[3][1])
                self.assertNotIn("No screenshot", str(record.get("warnings")))
            else:
                self.assertNotIn("before the fix", steps[1][1])
                self.assertIn("Use --skip with", steps[2][1])
                self.assertIn("No screenshot: No browser here", record["warnings"])
                self.assertNotIn("before the fix", str(record["warnings"]))

    def test_bug_that_could_not_be_shown_passes_with_a_reason_and_a_warning(self):
        self.run_cli(self.cli, "new", "T-1", "--title", "Fix", "--description", "Fix it", "--acceptance", "It works", "--type", "bug")
        self.new_ticket("T-2")  # Not a bug ticket, but the worker tried to show a failure.
        script = r"""
import json, os, subprocess
from pathlib import Path
steps = []
def bb(*arguments):
    result = subprocess.run([os.environ['BB_CLI_PATH'], *arguments], capture_output=True, text=True)
    steps.append([result.returncode, result.stdout + result.stderr])
def report(*more):
    bb('report', 'PASS', '--summary', 'Done', '--reference', 'commit', '--criterion', '1', 'Unit tests cover it', *more)
skip = ['--skip', 'before-fix', 'Passed 6 of 6 times']
bb('check', '--before-fix', 'Regression', '--', 'true')              # 0
bb('check', '--before-fix', 'Not found', '--', 'no-such-command')    # 1
bb('check', 'Unit tests', '--', 'false')                             # 2
report(*skip)                                                        # 3: the reason does not cover a failed check
bb('check', 'Unit tests', '--', 'true')                              # 4
report()                                                             # 5
bb('check', '--before-fix', 'Shown', '--', 'false')                  # 6
report(*skip)                                                        # 7: this test did show the bug, so it must run again
bb('check', 'Shown', '--', 'true')                                   # 8
report(*skip)                                                        # 9
Path(os.environ['STEPS']).write_text(json.dumps(steps))
"""
        steps_path = self.project / "steps.json"
        for identifier in ("T-1", "T-2"):
            with self.subTest(ticket=identifier):
                with patch.dict(os.environ, {"STEPS": str(steps_path)}):
                    self.run_cli(self.cli, "run", identifier, "worker", "--", sys.executable, "-c", script)
                steps = json.loads(steps_path.read_text())
                self.assertEqual([code for code, _ in steps], [1, 1, 1, 1, 0, 1, 0, 1, 0, 0], steps)
                self.assertIn("passed, so it does not show the bug. If you cannot show the bug", steps[0][1])
                self.assertIn("Unit tests: failed", steps[3][1])
                self.assertNotIn("Regression", steps[3][1])
                self.assertIn("Regression: passed before the fix", steps[5][1])
                self.assertIn("--skip before-fix", steps[5][1])
                self.assertNotIn("failed before the fix", steps[5][1])
                self.assertIn("Shown: failed before the fix, but was not run after it", steps[7][1])
                self.assertNotIn("Regression", steps[7][1])
                record = self.attempt(identifier, 1)
                self.assertEqual(record["result"], "PASS")
                self.assertEqual(record["warnings"][1:], [
                    "The bug was not shown before the fix: Passed 6 of 6 times",
                    "Regression: passed before the fix, so it does not show the bug.",
                    "Not found: did not run before the fix (exit code 127).",
                    "Unit tests: failed, then passed on the same code. The test can be unstable."])
        self.run_cli(self.cli, "board")
        self.assertIn("The bug was not shown before the fix: Passed 6 of 6 times", (self.workflow / "board.html").read_text())

    def test_worker_question_waits_for_board_answer_and_keeps_attempt(self):
        self.new_ticket("T-1")
        script = ("import os, subprocess, sys; "
                  "answer = subprocess.check_output([os.environ['BB_CLI_PATH'], 'ask', 'Which option?', '--option', 'Keep <b>: Safe choice', '--option', 'Drop'], text=True); "
                  "print('ANSWER=' + answer.strip(), flush=True); "
                  "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'BLOCKED', '--summary', 'Answered', '--blocker', answer.strip()], check=True)")
        with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as board:
            worker = None
            try:
                url = board.stdout.readline().strip().split()[-1]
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
                self.assertIn('Waiting for your answer', view)
                self.assertIn('Which option?', view)
                token = re.search(r"name='token' value='([^']+)'", view)[1]
                fields = {'token': token, 'ticket': 'T-1', 'attempt': '1', 'monitor': question['monitor'],
                          'question': question['id'], 'option': '0'}
                self.assertIn("<strong>Keep &lt;b&gt;</strong><span>Safe choice</span>", view)
                self.assertIn("name='option' value='1' formnovalidate><strong>Drop</strong></button>", view)
                def submit(values):
                    return urlopen(Request(url + '/worker-monitors/answer', data=urlencode(values).encode()), timeout=5)
                with self.assertRaises(HTTPError) as invalid:
                    submit({**fields, 'question': '0' * 32})
                self.assertEqual(invalid.exception.code, 409)
                with self.assertRaises(HTTPError) as missing:
                    submit({**fields, 'option': '2'})
                self.assertEqual(missing.exception.code, 409)
                with submit(fields) as response:
                    self.assertEqual(response.status, 202)
                with self.assertRaises(HTTPError) as duplicate:
                    submit(fields)
                self.assertEqual(duplicate.exception.code, 409)
                stdout, stderr = worker.communicate(timeout=15)
                self.assertEqual(worker.returncode, 0, stderr)
                self.assertIn('ANSWER=Keep <b>: Safe choice', stdout)
                self.assertEqual(json.loads(path.read_text())[0]['status'], 'received')
                with urlopen(url, timeout=5) as response:
                    html = response.read().decode()
                self.assertIn('Keep &lt;b&gt;: Safe choice<small>Options: Keep &lt;b&gt; · Drop</small>', html)
                self.assertIn('Which option?', html)
            finally:
                if worker and worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=10)
                board.terminate()
                board.wait(timeout=10)

    def test_ask_exits_when_the_monitor_goes_offline(self):
        self.new_ticket("T-1")
        self.run_cli(self.cli, "assign", "T-1", "worker")
        handoff = self.workflow / "handoffs/T-1/H-1.md"
        runtime = handoff.with_suffix(".runtime.json")
        question = handoff.with_suffix(".questions.runtime.json")
        state = {"phase": "running", "monitor_id": "a" * 32, "last_heartbeat_at": time.time()}
        runtime.write_text(json.dumps(state))
        env = {**os.environ, "BB_HANDOFF_PATH": str(handoff)}
        for options in (["Only one"], ["Same", "Same"], [str(number) for number in range(7)]):
            arguments = [part for option in options for part in ("--option", option)]
            result = subprocess.run([self.cli, "ask", "Which?", *arguments], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Give 2 to 6 different options", result.stderr)
        with subprocess.Popen([self.cli, "ask", "Which option?"], env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as worker:
            try:
                deadline = monotonic() + 10
                while not question.exists() and worker.poll() is None and monotonic() < deadline:
                    sleep(0.05)
                self.assertTrue(question.exists())
                state["last_heartbeat_at"] = time.time() - 40
                runtime.write_text(json.dumps(state))
                _, error = worker.communicate(timeout=5)
                self.assertEqual(worker.returncode, 1)
                self.assertIn("The monitor is no longer active", error)
                self.assertEqual(json.loads(question.read_text())[0]["status"], "interrupted")
            finally:
                if worker.poll() is None:
                    worker.terminate()
                    worker.communicate(timeout=5)

    def test_live_board_displays_cli_tickets_and_rejects_ticket_writes(self):
        self.new_ticket("T-1")
        (self.workflow / "provider_models.json").write_text("{}", encoding="utf-8")
        ticket = self.workflow / "tickets" / "T-1.md"
        original = ticket.read_bytes()
        with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as board:
            try:
                url = board.stdout.readline().strip().split()[-1]
                with urlopen(url, timeout=5) as response:
                    html = response.read().decode()
                self.assertIn("Ticket T-1", html)
                self.assertNotIn("Edit ticket", html)
                self.assertNotIn("Create ticket", html)
                self.assertNotIn("id='run-form'", html)  # Without models, there is nothing to run.
                self.assertIn("No models to choose from", html)
                self.assertEqual(response.headers["X-Frame-Options"], "DENY")
                self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                for route in ("create", "edit"):
                    with self.subTest(route=route):
                        request = Request(f"{url}/tickets/{route}", data=b"ticket=T-1&title=Changed")
                        with self.assertRaises(HTTPError) as error:
                            urlopen(request, timeout=5)
                        self.assertEqual(error.exception.code, 404)
                self.assertEqual(ticket.read_bytes(), original)
                self.assertEqual(list(ticket.parent.glob("*.md")), [ticket])
            finally:
                board.terminate()
                board.wait(timeout=10)

    def test_board_runs_a_ready_ticket_once_with_the_chosen_model(self):
        self.new_ticket("T-1")
        self.new_ticket("T-2")
        self.run_cli(self.cli, "new", "T-3", "--title", "Later", "--description", "Wait", "--acceptance", "Done", "--depends-on", "T-1")
        (self.workflow / "provider_models.json").write_text(json.dumps({"providers": {
            "claude-code": {"models": [{"id": "claude-x", "effort_levels": ["low", "high"]}]}}}), encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "claude"
            fake.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
            fake.chmod(0o755)
            env = {**os.environ, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}
            with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, env=env) as board:
                try:
                    url = board.stdout.readline().strip().split()[-1]
                    with urlopen(url, timeout=5) as response:
                        html = response.read().decode()
                    self.assertIn("data-run='T-1'", html)
                    self.assertNotIn("data-run='T-3'", html)
                    token = re.search(r"name='token' value='([^']+)'", html)[1]
                    fields = {"token": token, "ticket": "T-1", "provider": "claude-code", "model": "claude-x", "effort": "high",
                              "start": "current"}

                    def run(values):
                        return urlopen(Request(url + "/workers/run", data=urlencode(values).encode()), timeout=30)
                    for change, status in (({"token": "wrong"}, 403), ({"model": "--settings"}, 409), ({"effort": "max"}, 409),
                                           ({"effort": ""}, 409), ({"provider": "codex"}, 409), ({"start": "--help"}, 409), ({"start": "previous"}, 409),
                                           ({"ticket": "T-3"}, 409), ({"ticket": "T-9"}, 409)):
                        with self.subTest(change=change), self.assertRaises(HTTPError) as refused:
                            run({**fields, **change})
                        self.assertEqual(refused.exception.code, status)
                    self.assertEqual(list((self.workflow / "handoffs").glob("*/*")), [])
                    with run(fields) as response:
                        self.assertEqual(response.status, 202)
                    # The page reloads now, and shows the worker's activity only if its recording has started.
                    self.assertTrue((self.workflow / ".telemetry/traces/T-1/H-1").is_dir())
                    with self.assertRaises(HTTPError) as second:
                        run(fields)
                    self.assertIn("no longer ready", second.exception.read().decode())
                    record = json.loads((self.workflow / "handoffs/T-1/H-1.md").read_text().splitlines()[1])
                    self.assertEqual([record[key] for key in ("provider", "model", "effort", "worker")], ["claude-code", "claude-x", "high", "claude-x-high"])
                    launch = self.workflow / ".telemetry/streams/T-1/H-1/launch.json"
                    deadline = monotonic() + 15
                    while not launch.exists() and monotonic() < deadline:
                        sleep(.1)
                    argv = json.loads(launch.read_text())["argv"]
                    self.assertEqual(argv[-5:-1], ["--model", "claude-x", "--effort", "high"])
                    self.assertIn("stream-json", argv)
                    # A worktree that cannot be created is reported in the response.
                    (self.workflow / ".worktrees/T-2").write_text("in the way")
                    with self.assertRaises(HTTPError) as blocked:
                        run({**fields, "ticket": "T-2"})
                    self.assertIn("did not start", blocked.exception.read().decode())
                finally:
                    board.terminate()
                    board.wait(timeout=10)
                    runtime = self.workflow / "handoffs/T-1/H-1.runtime.json"
                    if runtime.exists():
                        state = json.loads(runtime.read_text())
                        self.assertEqual(state["phase"], "running")  # Stopping the Board leaves the worker alone.
                        os.kill(state["monitor_pid"], signal.SIGTERM)
                        deadline = monotonic() + 15
                        while json.loads(runtime.read_text())["phase"] == "running" and monotonic() < deadline:
                            sleep(.1)
                        with monitor_lock(self.workflow, "T-1", blocking=True):
                            pass

    def attempt(self, identifier, number):
        return json.loads((self.workflow / f"handoffs/{identifier}/H-{number}.md").read_text().splitlines()[1])

    def ticket_data(self, identifier):
        return json.loads((self.workflow / f"tickets/{identifier}.md").read_text().splitlines()[1])

    def work(self, identifier, file, *options, verdict="PASS", ignored=None, reference="commit"):
        """Run a worker that commits one file, or nothing, and submits a verdict."""
        script = (
            "import os, subprocess, sys\nfrom pathlib import Path\n"
            "file, verdict, ignored, reference = sys.argv[1:]\n"
            "if ignored: Path(ignored).write_text('local')\n"
            "if file:\n"
            "    Path(file).write_text(file)\n"
            "    subprocess.run(['git', 'add', '--', file], check=True)\n"
            "    subprocess.run(['git', '-c', 'user.name=F', '-c', 'user.email=f@example.invalid', 'commit', '-qm', file], check=True)\n"
            "cli = os.environ['BB_CLI_PATH']\n"
            "if verdict == 'PASS':\n"
            "    subprocess.run([cli, 'check', 'Tests', '--', 'true'], check=True)\n"
            "    more = ['--criterion', '1', 'Tests cover it', '--reference', reference, '--evidence', 'https://example.invalid/e']\n"
            "else:\n"
            "    more = ['--blocker', 'Stuck']\n"
            "subprocess.run([cli, 'report', verdict, '--summary', 'Done', *more], check=True)\n")
        self.run_cli(self.cli, "run", *options, identifier, "worker", "--", sys.executable, "-c", script, file or "", verdict, ignored or "", reference)

    def commit_of(self, ref):
        return self.run_cli("git", "-C", self.project, "rev-parse", ref).stdout.strip()

    def test_ticket_starts_from_passed_unmerged_work(self):
        self.new_ticket("T-1")
        self.run_cli(self.cli, "new", "T-2", "--title", "Next", "--description", "Build on it", "--acceptance", "Works", "--starts-from", "T-1")
        refused = self.run_cli(self.cli, "run", "T-2", "worker", "--", "true", status=1)
        self.assertIn("Waiting for T-1 to pass", refused.stderr)
        self.run_cli(self.cli, "board")
        self.assertIn("to pass. This ticket uses its work.", (self.workflow / "board.html").read_text())
        self.assertIn("which waits for T-1", self.run_cli(self.cli, "touch", "T-1", "--starts-from", "T-2", status=1).stderr)

        self.work("T-1", "one")
        options = start_options(self.workflow.resolve(), "T-2")
        self.assertEqual([item["value"] for item in options["options"]], ["T-1", "main"])
        self.assertEqual((options["needs"], options["cleanup"]), ("T-1", None))
        self.work("T-2", "two")
        record = self.attempt("T-2", 1)
        self.assertEqual(record["base_commit"], self.commit_of("feature/ticket-t-1-T-1-H-1"))
        self.assertEqual(record["built_on"], {"ticket": "T-1", "attempt": 1})
        self.assertTrue((self.workflow / ".worktrees/T-2/H-1/one").exists())

        # Later changes to T-1 are pointed out on T-2.
        self.run_cli(self.cli, "board")
        self.assertNotIn("which has changed since", (self.workflow / "board.html").read_text())
        self.run_cli(self.cli, "request-changes", "T-1", "--attempt", "1", "--notes", "Again")
        self.run_cli(self.cli, "board")
        self.assertIn("built on T-1 H-1, which has changed since", (self.workflow / "board.html").read_text())

    def test_ticket_starts_from_work_that_did_not_pass(self):
        """T-2 repairs what blocks T-1, so it cannot wait for T-1 to pass."""
        root = self.workflow.resolve()

        def labels():
            options = start_options(root, "T-2")
            return options["default"], [item["label"] for item in options["options"]], options["unproven"]
        self.new_ticket("T-1")
        self.new_ticket("T-3")
        self.run_cli(self.cli, "new", "T-2", "--title", "Repair", "--description", "Start from bb/T-1/H-1", "--acceptance", "Works")
        main = labels()[1]
        self.assertEqual(labels(), ("main", main, []))  # Without commits, there is nothing to choose.
        self.run_cli(self.cli, "assign", "T-3", "worker")  # A worker still changes this work.
        self.work("T-1", None, verdict="BLOCKED")
        self.assertEqual(labels(), ("main", main, []))
        self.work("T-1", "one", verdict="BLOCKED")
        self.assertEqual(labels(), (None, ["T-1 H-2 (blocked, not merged)", *main], ["T-1"]))
        self.work("T-2", "two", "--start-from", "T-1")
        record = self.attempt("T-2", 1)
        self.assertEqual((record["base_commit"], record["built_on"]), (self.commit_of("feature/ticket-t-1-T-1-H-2"), {"ticket": "T-1", "attempt": 2}))
        self.assertEqual(self.board().count("which has changed since"), 0)
        self.assertEqual(labels()[0], "previous")

        # The blocked ticket then continues from the repair.
        self.assertIn("T-2 H-1 (passed, not merged)", [item["label"] for item in start_options(root, "T-1")["options"]])
        self.run_cli(self.cli, "request-changes", "T-2", "--attempt", "1", "--notes", "Again")
        self.assertIn("T-2 H-1 (changes requested, not merged)", [item["label"] for item in start_options(root, "T-1")["options"]])
        self.run_cli(self.cli, "cancel", "T-1", "--reason", "Not needed")
        self.assertNotIn("T-1", [item["value"] for item in start_options(root, "T-2")["options"]])

    def test_starting_point_does_not_depend_on_the_checked_out_branch(self):
        target = self.run_cli("git", "-C", self.project, "symbolic-ref", "HEAD").stdout.strip()
        self.new_ticket("T-1")
        self.work("T-1", "one")
        self.run_cli(self.cli, "new", "T-2", "--title", "Next", "--description", "Build on it", "--acceptance", "Works", "--starts-from", "T-1")
        self.run_cli("git", "-C", self.project, "checkout", "-qb", "elsewhere")
        self.run_cli("git", "-C", self.project, "-c", "user.name=F", "-c", "user.email=f@example.invalid", "commit", "--allow-empty", "-qm", "Other")
        self.work("T-2", "two", verdict="BLOCKED")
        self.work("T-2", "three")
        for number, start in ((1, "feature/ticket-t-1-T-1-H-1"), (2, "feature/next-T-2-H-1")):
            record = self.attempt("T-2", number)
            self.assertEqual((record["base_commit"], record["base_ref"]), (self.commit_of(start), target))

    def test_close_a_ticket_without_commits(self):
        self.new_ticket("T-1")
        self.work("T-1", "one")
        self.assertIn("without commits", self.run_cli(self.cli, "done", "T-1", "--no-merge", status=1).stderr)
        self.run_cli(self.cli, "new", "T-2", "--title", "Try it", "--description", "Test only", "--acceptance", "Works", "--starts-from", "T-1")
        self.work("T-2", None)
        self.run_cli(self.cli, "board")
        self.assertIn("done T-2 --no-merge", (self.workflow / "board.html").read_text())
        self.run_cli(self.cli, "done", "T-2", "--no-merge")  # T-1 is still not merged.
        self.assertEqual(self.ticket_data("T-2")["merge"]["cleanup"], "complete")
        self.assertFalse((self.workflow / ".worktrees/T-2/H-1").exists())
        self.assertTrue((self.workflow / ".worktrees/T-1/H-1").exists())
        self.run_cli(self.cli, "board")
        self.assertIn("Closed without a merge", (self.workflow / "board.html").read_text())

        # Continuing earlier commits without adding any still leaves work to merge.
        self.new_ticket("T-3")
        self.work("T-3", "three", verdict="BLOCKED")
        self.work("T-3", None)
        self.assertIn("without commits", self.run_cli(self.cli, "done", "T-3", "--no-merge", status=1).stderr)

    def test_starting_point_must_contain_merged_tickets(self):
        self.new_ticket("T-1")
        self.work("T-1", "one")
        self.run_cli(self.cli, "new", "T-2", "--title", "Next", "--description", "Build on it", "--acceptance", "Works", "--starts-from", "T-1")
        before = self.commit_of("HEAD")
        self.run_cli("git", "-C", self.project, "merge", "-q", "--ff-only", "feature/ticket-t-1-T-1-H-1")
        self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD")
        self.run_cli(self.cli, "new", "T-3", "--title", "After", "--description", "Wait", "--acceptance", "Works", "--depends-on", "T-1")
        self.run_cli("git", "-C", self.project, "checkout", "-qb", "old", before)
        for ticket in ("T-2", "T-3"):
            options = start_options(self.workflow.resolve(), ticket)["options"]
            self.assertEqual([(item["value"], item["missing"]) for item in options], [("main", []), ("current", ["T-1"])])
            refused = self.run_cli(self.cli, "run", "--start-from", "current", ticket, "worker", "--", "true", status=1)
            self.assertIn("does not contain the merge of T-1", refused.stderr)
            self.assertFalse(list((self.workflow / "handoffs").glob(f"{ticket}/*")))  # Refused before it became an attempt.
            self.work(ticket, None, verdict="BLOCKED")
            self.assertTrue((self.workflow / f".worktrees/{ticket}/H-1/one").exists())
            self.assertEqual(self.attempt(ticket, 1)["base_ref"], "refs/heads/main")

        # An outdated main is refused too.
        self.run_cli("git", "-C", self.project, "branch", "-f", "main", before)
        self.assertIn("does not contain the merge of T-1",
                      self.run_cli(self.cli, "run", "T-3", "worker", "--", "true", status=1).stderr)

    def commit(self, project, name):
        self.run_cli("git", "-C", project, "-c", "user.name=F", "-c", "user.email=f@example.invalid", "commit", "--allow-empty", "-qm", name)
        return self.run_cli("git", "-C", project, "rev-parse", "HEAD").stdout.strip()

    def test_workers_start_from_the_latest_remote_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            remote, other = Path(directory) / "remote.git", Path(directory) / "other"
            self.run_cli("git", "init", "-q", "--bare", "-b", "main", remote)
            self.run_cli("git", "-C", self.project, "remote", "add", "origin", remote)
            self.run_cli("git", "-C", self.project, "push", "-qu", "origin", "main")
            self.run_cli("git", "clone", "-q", remote, other)
            root, marker = self.workflow.resolve(), self.workflow / ".monitor-locks/fetched.json"
            self.new_ticket("T-1")
            local = self.commit_of("main")
            latest = self.commit(other, "Merged on the remote")
            self.run_cli("git", "-C", other, "push", "-q")
            self.work("T-1", "one")
            self.assertEqual(self.attempt("T-1", 1)["base_commit"], latest)
            self.assertEqual(self.commit_of("main"), local)  # The user's own branch is left alone.

            # A merge on the remote can be recorded without a pull.
            self.run_cli("git", "-C", self.project, "push", "-q", "origin", "feature/ticket-t-1-T-1-H-1:main")
            self.run_cli("git", "-C", other, "pull", "-q")
            merged = self.commit(other, "Newer")
            self.run_cli("git", "-C", other, "push", "-q")
            self.run_cli(self.cli, "done", "T-1", "--merge-ref", "origin/main")
            self.assertEqual(self.ticket_data("T-1")["merge"]["commit"], merged)

            # Unpushed local commits on top of the remote are used.
            self.run_cli("git", "-C", self.project, "merge", "-q", "--ff-only", "origin/main")
            ahead = self.commit(self.project, "Not pushed")
            project, env = project_git(root)
            self.assertEqual(main_sides(project, env, "refs/heads/main")[2], ahead)

            # With commits on both sides, the user chooses.
            theirs = self.commit(other, "Another merge")
            self.run_cli("git", "-C", other, "push", "-q")
            marker.unlink()
            self.new_ticket("T-2")
            options = start_options(root, "T-2")
            self.assertEqual((options["default"], [item["value"] for item in options["options"]]), (None, ["local", "remote"]))
            self.assertIn("--start-from local", self.run_cli(self.cli, "run", "T-2", "worker", "--", "true", status=1).stderr)
            self.work("T-2", None, "--start-from", "remote", verdict="BLOCKED")
            self.assertEqual(self.attempt("T-2", 1)["base_commit"], theirs)

            # Without the remote, work goes on with a warning.
            marker.unlink()
            self.run_cli("git", "-C", self.project, "reset", "-q", "--hard", "origin/main")
            remote.rename(Path(directory) / "gone.git")
            options = start_options(root, "T-2")
            self.assertEqual(options["default"], "main")
            self.assertIn("Could not fetch main from origin", options["warning"])

    def test_fetch_that_hangs_is_stopped(self):
        project, env = project_git(self.workflow.resolve())
        self.run_cli("git", "-C", self.project, "remote", "add", "origin", "ext::sleep 60")
        self.run_cli("git", "-C", self.project, "config", "protocol.ext.allow", "always")
        self.run_cli("git", "-C", self.project, "update-ref", "refs/remotes/origin/main", "HEAD")
        started = monotonic()
        with patch("bb_mini.start.FETCH_SECONDS", .5):
            self.assertIn("Could not fetch", refresh(self.workflow, project, env, "refs/heads/main"))
        self.assertLess(monotonic() - started, 8)

    def test_branch_names_say_what_the_ticket_does(self):
        project, env = project_git(self.workflow.resolve())
        for kind, title, sequence, expected in (
                ("bug", "Fix the login: timeout!", 1, "fix/fix-the-login-timeout-T-6-H-1"), ("chore", "Đổi tên cột Địa chỉ", 1, "chore/doi-ten-cot-dia-chi-T-6-H-1"),
                (None, "Show export history", 2, "feature/show-export-history-T-6-H-2"), ("docs", "説明", 1, "docs/T-6-H-1"),
                ("feature", "a" * 80, 1, "feature/" + "a" * 30 + "-T-6-H-1"), ("feature", "word " * 20, 1, "feature/" + "-".join(["word"] * 6) + "-T-6-H-1")):
            with self.subTest(title=title):
                self.assertEqual(branch_name(project, env, {"id": "T-6", "title": title, "type": kind}, sequence), expected)
        ticket = {"id": "T-6", "title": "Same", "type": "bug"}
        self.run_cli("git", "-C", self.project, "branch", "fix/same-T-6-H-1")
        self.assertEqual(branch_name(project, env, ticket, 1), "fix/same-T-6-H-1-2")
        self.run_cli("git", "-C", self.project, "update-ref", "refs/remotes/origin/fix/same-T-6-H-1-2", "HEAD")
        self.assertEqual(branch_name(project, env, ticket, 1), "fix/same-T-6-H-1-3")

    def test_undeclared_tickets_are_pointed_out(self):
        self.new_ticket("T-1")
        self.new_ticket("T-3")
        created = self.run_cli(self.cli, "new", "T-2", "--title", "Next", "--description", "Start from bb/T-1/H-1, not T-3 or T-99 or UTF-8.",
                               "--acceptance", "T-1 stays the same", "--depends-on", "T-3")
        self.assertIn("The description names T-1,", created.stderr)
        self.assertEqual(created.stderr.count("The description names"), 1)
        self.assertEqual(start_options(self.workflow.resolve(), "T-2")["undeclared"], ["T-1"])
        self.run_cli(self.cli, "touch", "T-2", "--starts-from", "T-1")
        with self.assertRaisesRegex(WorkflowError, "no unmerged commit"):
            start_options(self.workflow.resolve(), "T-2")

    def board(self):
        self.run_cli(self.cli, "board")
        return (self.workflow / "board.html").read_text()

    def new_waiting(self, identifier, *options):
        self.run_cli(self.cli, "new", identifier, "--title", identifier, "--description", "Wait", "--acceptance", "Works", *options)

    def test_board_shows_the_links_between_tickets_and_what_to_run_first(self):
        def ready():
            return re.findall(r"<article class='ticket-card ready' data-ticket='([^']+)'", self.board())

        def ticket(identifier):
            return self.board().split(f"data-ticket='{identifier}'")[1].split("</article>")[0]

        for identifier in ("T-1", "T-2", "T-3"):
            self.new_ticket(identifier)
        self.new_waiting("T-4", "--starts-from", "T-3")
        self.new_waiting("T-5", "--depends-on", "T-4")
        self.new_waiting("T-6", "--depends-on", "T-2")
        self.run_cli(self.cli, "new", "T-7", "--title", "Loose", "--description", "Use the code of T-1.", "--acceptance", "Works")
        # T-3 comes first, because T-5 waits for it through T-4. Equal tickets keep the sequence of their IDs.
        self.assertEqual(ready(), ["T-3", "T-2", "T-1", "T-7"])
        self.assertIn("<p class='card-links'>Needed by T-4</p>", ticket("T-3"))
        self.assertIn("<dt>Needed by</dt><dd><ul><li><a href='#ticket-T-4'>T-4</a> · Blocked</li></ul></dd>", ticket("T-3"))
        self.assertIn("<dt>Starts from</dt><dd><ul><li><a href='#ticket-T-3'>T-3</a> · Ready</li></ul></dd>", ticket("T-4"))
        self.assertIn("<dt>Depends on</dt><dd><ul><li><a href='#ticket-T-4'>T-4</a> · Blocked</li></ul></dd>", ticket("T-5"))
        self.assertNotIn("card-links", ticket("T-1"))
        self.assertNotIn("ticket-links", ticket("T-1"))
        self.assertIn("The description names T-1, but the ticket does not declare it.", ticket("T-7"))

        self.work("T-3", "one")
        self.assertIn("<p class='card-links'>Starts from T-3 · Needed by T-5</p>", ticket("T-4"))
        self.assertIn("</a> · In Review</li>", ticket("T-4"))
        self.assertEqual(ready(), ["T-2", "T-4", "T-1", "T-7"])
        self.assertIn("<p class='card-note'>Waiting for T-4 to merge</p>", ticket("T-5"))
        # T-2 passes later than T-3, but two tickets wait for T-3. The work on T-4 must be merged after T-3.
        self.work("T-2", "two")
        self.assertEqual(re.findall(r"<article class='ticket-card in-review' data-ticket='([^']+)'", self.board()), ["T-3", "T-2"])
        self.work("T-4", "three")
        self.assertIn("<p class='card-links'>Starts from T-3 · Needed by T-5</p>", ticket("T-4"))
        self.run_cli(self.cli, "cancel", "T-6", "--reason", "Not necessary")
        self.assertNotIn("Needed by", ticket("T-2"))  # A cancelled ticket needs nothing.
        for number in (8, 9, 10, 11):
            self.new_waiting(f"T-{number}", "--depends-on", "T-1")
        self.assertIn("<p class='card-links'>Needed by T-8, T-9, T-10 +1</p>", ticket("T-1"))
        self.assertEqual(ready()[0], "T-1")

    def test_cancelled_ticket_leaves_the_board_and_its_followers_can_move_on(self):
        self.new_ticket("T-1")
        self.new_waiting("T-2", "--depends-on", "T-1")
        self.new_waiting("T-3", "--starts-from", "T-1")
        self.work("T-1", "one", verdict="BLOCKED")
        self.assertIn("bb cancel T-1 --reason", self.board())
        cancelled = self.run_cli(self.cli, "cancel", "T-1", "--reason", "Not <needed>", "--clean")
        self.assertIn("bb touch T-2 --drop-dependency T-1", cancelled.stdout)
        self.assertIn("bb touch T-3 --starts-from none", cancelled.stdout)
        self.assertFalse((self.workflow / ".worktrees/T-1/H-1").exists())
        self.assertEqual(self.attempt("T-1", 1)["kept_branch"], "feature/ticket-t-1-T-1-H-1")  # Its commit is nowhere else.
        board = self.board()
        self.assertIn("Cancelled</span> Not &lt;needed&gt;", board)
        self.assertIn("0 of 2 done", board)
        self.assertEqual(board.count("was cancelled. If this ticket does not need that work, remove the dependency"), 2)
        for command in (("run", "T-1", "worker", "--", "true"), ("done", "T-1", "--no-merge"), ("cancel", "T-1", "--reason", "Again")):
            self.assertIn("cancelled", self.run_cli(self.cli, *command, status=1).stderr)
        self.run_cli(self.cli, "run", "T-2", "worker", "--", "true", status=1)  # Never released on its own.

        self.run_cli(self.cli, "touch", "T-2", "--drop-dependency", "T-1")
        self.run_cli(self.cli, "touch", "T-3", "--starts-from", "none")
        self.assertEqual(self.board().count("Ready to start."), 2)
        self.assertIn("does not depend on", self.run_cli(self.cli, "touch", "T-2", "--drop-dependency", "T-1", status=1).stderr)
        self.run_cli(self.cli, "cancel", "T-1", "--undo")
        self.work("T-1", "two")
        self.assertTrue((self.workflow / ".worktrees/T-1/H-2/one").exists())  # Continues the kept commit.

    def test_board_changes_tickets_only_with_its_token(self):
        self.new_ticket("T-1")
        self.new_waiting("T-2", "--depends-on", "T-1", "--starts-from", "T-1")
        self.work("T-1", None, verdict="BLOCKED")
        with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as board:
            try:
                url = board.stdout.readline().strip().split()[-1]
                with urlopen(url, timeout=5) as response:
                    token = re.search(r"name='token' value='([^']+)'", response.read().decode())[1]

                def change(action, **fields):
                    data = urlencode({"token": token, "ticket": "T-1", **fields}).encode()
                    try:
                        with urlopen(Request(f"{url}/tickets/{action}", data=data), timeout=30) as response:
                            return response.status
                    except HTTPError as error:
                        with error:
                            return error.code
                self.assertEqual(change("cancel", token="wrong", reason="No"), 403)
                self.assertEqual(change("cancel", reason=" "), 409)
                self.assertEqual(change("cancel", reason="x" * 501), 409)
                self.assertEqual(change("release", ticket="T-2", needed="T-9"), 409)
                self.assertEqual(change("reopen"), 409)
                self.assertNotIn("cancelled", self.ticket_data("T-1"))
                with urlopen(f"{url}/cleanup-options?ticket=T-1", timeout=10) as response:
                    self.assertEqual(json.load(response)["tickets"][0]["worktrees"]["names"], ["H-1"])
                self.assertEqual(change("cancel", reason="--undo\nkhông cần nữa", clean="1"), 202)
                self.assertEqual(self.ticket_data("T-1")["cancelled"]["reason"], "--undo không cần nữa")
                deadline = monotonic() + 15
                while "worktree_removed" not in self.attempt("T-1", 1) and monotonic() < deadline:
                    sleep(.1)
                self.assertFalse((self.workflow / ".worktrees/T-1/H-1").exists())
                self.assertEqual(change("release", ticket="T-2", needed="T-1"), 202)
                self.assertEqual(self.ticket_data("T-2")["dependencies"], [])
                self.assertNotIn("starts_from", self.ticket_data("T-2"))
                self.assertEqual(change("reopen"), 202)
                self.assertNotIn("cancelled", self.ticket_data("T-1"))
            finally:
                board.terminate()
                board.wait(timeout=10)

    def serve_board(self):
        """Start the Board. Returns its address, its page, and a function that sends one change and returns the status and the answer."""
        board = subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

        def stop():
            board.terminate()
            board.wait(timeout=10)
            board.stdout.close()
        self.addCleanup(stop)
        url = board.stdout.readline().strip().split()[-1]

        def read(path="/"):
            with urlopen(url + path, timeout=20) as response:
                return response.read().decode()
        token = re.search(r"name='token' value='([^']+)'", read())[1]

        def change(path, **fields):
            try:
                with urlopen(Request(url + path, data=urlencode({"token": token, **fields}).encode()), timeout=40) as response:
                    return response.status, response.read().decode()
            except HTTPError as error:
                with error:
                    return error.code, error.read().decode()
        return read, change

    def test_board_records_reviews_and_missing_results(self):
        self.new_ticket("T-1")
        self.work("T-1", "one")
        self.new_ticket("T-2")
        self.run_cli(self.cli, "run", "T-2", "worker", "--", "sh", "-c", "echo tried")
        self.new_ticket("T-3")
        self.run_cli(self.cli, "assign", "T-3", "worker")
        read, change = self.serve_board()
        html = read()
        self.assertIn("data-ticket-action='request-changes' data-ticket-id='T-1' data-needed='1'", html)
        self.assertIn("data-ticket-action='result' data-ticket-id='T-2' data-needed='1'", html)
        self.assertNotIn("data-ticket-action='merge'", html)  # Without a pull request, there is nothing to merge on GitHub.
        self.assertIn("Copy worktree path", html)

        for fields, status in (({"needed": "2", "reason": "Old"}, 409), ({"needed": "1", "reason": " "}, 409),
                               ({"needed": "1", "reason": "x" * 4001}, 409), ({"needed": "one", "reason": "x"}, 400)):
            with self.subTest(fields=str(fields)[:40]):
                self.assertEqual(change("/tickets/request-changes", ticket="T-1", **fields)[0], status)
        notes = "--notes are text\n\nThử với tệp rỗng"
        self.assertEqual(change("/tickets/request-changes", ticket="T-1", needed="1", reason=notes.replace("\n", "\r\n"))[0], 202)
        self.assertEqual(self.attempt("T-1", 1)["review"]["notes"], notes)

        self.assertEqual(change("/tickets/result", ticket="T-2", needed="1", reason="Wrong", result="PASS")[0], 400)
        self.assertEqual(change("/tickets/result", ticket="T-2", needed="1", reason="The worker stopped", result="FAIL")[0], 202)
        self.assertEqual(self.attempt("T-2", 1)["result"], "FAIL")
        # A failure needs evidence, and an attempt that never ran has no output to show.
        status, answer = change("/tickets/result", ticket="T-3", needed="1", reason="Not started", result="FAIL")
        self.assertEqual(status, 409)
        self.assertIn("requires evidence", answer)
        self.assertEqual(change("/tickets/result", ticket="T-3", needed="1", reason="Not started", result="BLOCKED")[0], 202)
        self.assertEqual(self.attempt("T-3", 1)["blocker"], "Not started")

    def test_result_is_refused_while_the_worker_runs(self):
        self.new_ticket("T-1")
        self.run_cli(self.cli, "assign", "T-1", "worker")
        root = self.workflow.resolve()
        with subprocess.Popen(["sleep", "60"]) as worker:
            try:
                (root / "handoffs/T-1/H-1.runtime.json").write_text(json.dumps({
                    "phase": "running", "monitor_id": "a" * 32, "started_at": time.time() - 90, "last_heartbeat_at": time.time() - 60,
                    "worker_pid": worker.pid, "worker_start_marker": process_start_marker(worker.pid)}))
                with self.assertRaisesRegex(WorkflowError, "continues to run"):
                    change_ticket(root, "T-1", "result", reason="Lost", needed="1", choice="BLOCKED")
            finally:
                worker.kill()
        # A monitor holds the ticket for a moment after its worker stopped.
        with subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time; lock = open(sys.argv[1], 'a'); fcntl.flock(lock, fcntl.LOCK_EX); "
                               "print('held', flush=True); time.sleep(1)", root / ".monitor-locks/T-1.lock"], stdout=subprocess.PIPE) as monitor:
            monitor.stdout.readline()
            change_ticket(root, "T-1", "result", reason="Lost", needed="1", choice="BLOCKED")
        self.assertEqual(self.attempt("T-1", 1)["result"], "BLOCKED")

    def test_board_merges_the_reviewed_pull_request(self):
        pr = "https://github.com/example/project/pull/12"
        self.run_cli("git", "-C", self.project, "branch", "-M", "main")
        self.new_ticket("T-1")
        self.work("T-1", "one", reference=pr)
        self.new_waiting("T-2", "--starts-from", "T-1")
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "github"
        state = fake_github(home, self.project, "feature/ticket-t-1-T-1-H-1", pr)
        good = json.loads(state.read_text())
        with patch.dict(os.environ, {"PATH": f"{home}{os.pathsep}{os.environ['PATH']}"}):
            read, change = self.serve_board()
        self.assertIn(f"href='{pr}' target='_blank'", read())
        options = json.loads(read("/merge-options?ticket=T-1"))
        self.assertEqual((options["default"], options["branch"], options["problems"], options["warning"]), ("squash", "main", [], None))
        self.assertEqual([item["value"] for item in options["methods"]], ["merge", "squash"])
        for update, ci, reason in (({"mergeable": "CONFLICTING"}, "success", "merge conflicts"), ({}, "failure", "These GitHub checks failed: Tests"), ({}, "in_progress", "has not passed (IN_PROGRESS)"),
                                   ({"isDraft": True}, "success", "draft"), ({"mergeStateStatus": "BLOCKED"}, "success", "branch rules"),
                                   ({"headRefOid": "0" * 40}, "success", "does not have the commit"),
                                   ({"baseRefName": "dev"}, "success", "goes into dev, not into main")):
            with self.subTest(reason=reason):
                state.write_text(json.dumps({**good, "ci": ci, "pull": {**good["pull"], **update}}))
                status, answer = change("/tickets/merge", ticket="T-1", needed="1", method="squash")
                self.assertEqual(status, 409)
                self.assertIn(reason, answer)
        state.write_text(json.dumps(good))
        self.assertEqual(change("/tickets/merge", ticket="T-1", needed="1", method="--admin")[0], 400)
        self.assertEqual(change("/tickets/merge", ticket="T-1", needed="1", method="rebase")[0], 409)
        self.assertEqual(change("/tickets/merge", ticket="T-1", needed="2", method="squash")[0], 409)
        status, answer = change("/tickets/check", ticket="T-1")
        self.assertEqual(status, 409)
        self.assertIn("did not find this work in main", answer)
        self.assertEqual(json.loads(state.read_text())["pull"]["state"], "OPEN")

        # Some projects run no CI on a pull request. The user decides, and the ticket says so afterwards.
        state.write_text(json.dumps({**good, "ci": None}))
        options = json.loads(read("/merge-options?ticket=T-1"))
        self.assertEqual(options["problems"], [])
        self.assertIn("No CI ran on this commit.", options["warning"])
        self.assertEqual(change("/tickets/merge", ticket="T-1", needed="1", method="squash"), (202, "Changed T-1."))
        self.assertIn("No CI ran on <code>", read())
        merge = self.ticket_data("T-1")["merge"]
        self.assertEqual((merge["github"]["pr"], merge["cleanup"]), (pr, "complete"))
        self.assertEqual(change("/tickets/merge", ticket="T-1", needed="1", method="squash")[0], 409)

    def github_ticket(self, *work, **options):
        """A project on GitHub with the passed ticket T-1. Returns its root, the state file of GitHub, and a function that finds a branch there."""
        pr, branch = "https://github.com/example/project/pull/12", "feature/ticket-t-1-T-1-H-1"
        self.run_cli("git", "-C", self.project, "branch", "-M", "main")
        (self.project / ".git/info/exclude").write_text(".bb/\nbuild\n")
        self.new_ticket("T-1")
        self.work("T-1", *work, reference=pr, ignored="build", **options)
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "github"
        state = fake_github(home, self.project, branch, pr)
        self.enterContext(patch.dict(os.environ, {"PATH": f"{home}{os.pathsep}{os.environ['PATH']}"}))

        def commit(name=branch):
            return self.run_cli("git", "-C", self.project, "ls-remote", "origin", f"refs/heads/{name}").stdout[:40]
        return self.workflow.resolve(), state, commit

    def test_clean_up_after_a_merge(self):
        root, state, commit = self.github_ticket("one")
        branch, tree, clone = "feature/ticket-t-1-T-1-H-1", root / ".worktrees/T-1/H-1", state.parent / "clone"
        head = commit()

        def update(**changes):
            state.write_text(json.dumps({**json.loads(state.read_text()), **changes}))
        [row] = cleanup_options(root, "T-1")["tickets"]
        self.assertEqual(row["worktrees"]["ignored"], ["build"])
        self.assertEqual(row["branches"], [{"name": branch, "commit": head, "merged": False, "accepted": True, "closes": 12, "used": None}])
        self.assertEqual(cleanup_options(root)["tickets"], [])  # The list of all has only finished tickets.
        read, change = self.serve_board()
        self.assertNotIn("data-ticket-id=''", read())
        selected = {"clean": "T-1", "branch": f"T-1 {branch} {head}"}
        self.assertIn("is not finished", change("/tickets/clean", **selected)[1])
        self.assertTrue(commit())
        self.assertTrue(tree.is_dir())

        # Without a selection, both stay, and the card shows them.
        self.assertEqual(change("/tickets/merge", ticket="T-1", needed="1", method="squash")[0], 202)
        self.assertRegex(read(), r"<p class='card-note'>Worktree kept · \d+ MB · Branch kept on GitHub</p>")
        self.assertRegex(read(), r"data-ticket-id=''>Clean up · \d+ MB</button>")
        [row] = cleanup_options(root)["tickets"]
        self.assertTrue(row["branches"][0]["merged"])

        # Somebody pushes after the user saw the branch.
        self.run_cli("git", "-C", clone, "fetch", "-q", "origin")
        self.run_cli("git", "-C", clone, "push", "-q", "origin", f"main:refs/heads/{branch}", "--force")
        status, answer = change("/tickets/clean", branch=selected["branch"])
        self.assertEqual(status, 409)
        self.assertIn("it has new commits", answer)
        self.assertIn("it has new commits", self.ticket_data("T-1")["cleanup_note"])
        self.run_cli("git", "-C", clone, "push", "-q", "origin", f"{head}:refs/heads/{branch}", "--force")
        # GitHub closes a pull request if its target branch is deleted.
        update(pulls=[{"number": 13, "headRefName": "other", "baseRefName": branch, "isCrossRepository": False}])
        self.assertEqual(cleanup_options(root)["tickets"][0]["branches"][0]["used"], 13)
        self.assertIn("pull request #13 goes into it", change("/tickets/clean", branch=selected["branch"])[1])
        self.assertTrue(commit())
        update(pulls=[])
        self.assertEqual(change("/tickets/clean", **selected)[0], 202)
        self.assertEqual(commit(), "")
        self.wait_until(lambda: self.ticket_data("T-1")["merge"]["cleanup"] == "complete")
        self.assertFalse(tree.exists())
        self.assertNotIn("cleanup_note", self.ticket_data("T-1"))
        self.assertNotIn("class='card-note'", read())
        self.assertNotIn("data-ticket-id=''", read())

        # Somebody deletes the branch on GitHub, and Git here does not know that yet.
        self.run_cli("git", "-C", self.project, "update-ref", f"refs/remotes/origin/{branch}", head)
        self.assertIn("Branch kept on GitHub", read())
        self.assertEqual(cleanup_options(root), {"tickets": [], "warning": None})
        self.assertNotIn("Branch kept on GitHub", read())
        self.run_cli("git", "-C", self.project, "update-ref", f"refs/remotes/origin/{branch}", head)
        (state.parent / "gh").write_text("#!/bin/sh\nexit 1\n")
        self.run_cli("git", "-C", clone, "push", "-q", "origin", f"{head}:refs/heads/{branch}")
        self.assertIn("cannot show the branches on GitHub", cleanup_options(root)["warning"])

    def test_merge_deletes_what_the_user_selected(self):
        root, _, commit = self.github_ticket("one")
        _, change = self.serve_board()
        self.assertEqual(change("/tickets/merge", ticket="T-1", needed="1", method="squash", clean="T-1",
                                branch=f"T-1 feature/ticket-t-1-T-1-H-1 {commit()}")[0], 202)
        self.assertEqual(commit(), "")
        self.wait_until(lambda: self.ticket_data("T-1")["merge"]["cleanup"] == "complete")
        self.assertFalse((root / ".worktrees/T-1/H-1").exists())

    def test_clean_up_a_cancelled_ticket(self):
        root, state, commit = self.github_ticket("one")

        def local_branch(name):
            return self.run_cli("git", "-C", self.project, "branch", "--list", name).stdout
        read, change = self.serve_board()
        self.assertEqual(change("/tickets/cancel", ticket="T-1", reason="Not needed")[0], 202)
        self.assertIn("Worktree kept", read())
        [row] = cleanup_options(root)["tickets"]
        self.assertTrue(row["cancelled"])
        self.assertFalse(row["branches"][0]["merged"])
        self.assertEqual(row["branches"][0]["closes"], 12)
        self.assertEqual(change("/tickets/clean", clean="T-1", branch=f"T-1 {row['branches'][0]['name']} {commit()}")[0], 202)
        self.assertEqual(commit(), "")
        self.wait_until(lambda: not (root / ".worktrees/T-1/H-1").exists())
        # The work is not merged, so its commits stay on this computer.
        self.wait_until(lambda: "card-note'>Branch kept on this computer</p>" in read())
        self.assertIn("It has commits that are not merged.", read())
        name, clone = row["branches"][0]["name"], state.parent / "clone"
        [row] = cleanup_options(root)["tickets"]
        self.assertEqual((row["worktrees"], row["branches"], row["local"][0]["name"], row["local"][0]["merged"]), (None, [], name, False))

        # The work on GitHub says nothing about commits that the user did not see.
        self.assertIn("it has new commits", change("/tickets/clean", local=f"T-1 {name} {'0' * 40}")[1])
        head = row["local"][0]["commit"]
        self.run_cli("git", "-C", clone, "fetch", "-q", self.project, name)
        self.run_cli("git", "-C", clone, "push", "-q", "origin", f"{head}:refs/heads/main")
        (root / ".monitor-locks/fetched.json").unlink()
        self.assertTrue(cleanup_options(root)["tickets"][0]["local"][0]["merged"])
        self.assertEqual(change("/tickets/clean", local=f"T-1 {name} {head}")[0], 202)
        self.assertEqual(local_branch(name), "")
        self.assertNotIn("kept_branch", self.attempt("T-1", 1))
        self.assertNotIn("class='card-note'>Branch", read())
        self.assertEqual(cleanup_options(root)["tickets"], [])

    def cancel_after(self, method):
        """The user merged on GitHub and did not pull, so the local main branch does not have the work. Returns the output and the branches that stay."""
        root, state, commit = self.github_ticket("one")
        head = commit()
        main = self.run_cli("git", "-C", self.project, "rev-parse", "main").stdout
        if method == "offline":
            self.run_cli("git", "-C", self.project, "remote", "set-url", "origin", "https://github.com/example/missing.git")
            (state.parent / "gh").write_text("#!/bin/sh\nexit 1\n")
        else:
            self.run_cli("gh", "pr", "merge", "12", method, "--match-head-commit", head)
        if method == "--squash":  # Later work on the same file hides the squash from Git.
            clone = state.parent / "clone"
            (clone / "one").write_text("changed later")
            self.run_cli("git", "-C", clone, "-c", "user.name=G", "-c", "user.email=g@example.invalid", "commit", "-qam", "Later")
            self.run_cli("git", "-C", clone, "push", "-q", "origin", "main")
        cancelled = self.run_cli(self.cli, "cancel", "T-1", "--reason", "Merged elsewhere", "--clean")
        self.assertFalse((root / ".worktrees/T-1/H-1").exists())
        self.assertEqual(self.run_cli("git", "-C", self.project, "rev-parse", "main").stdout, main)  # The user's branch stays as it is.
        return cancelled.stdout, self.run_cli("git", "-C", self.project, "branch", "--list", "feature/*").stdout

    def test_cancel_finds_a_merge_on_the_remote(self):
        self.assertEqual(self.cancel_after("--merge")[1], "")
        self.assertNotIn("kept_branch", self.attempt("T-1", 1))

    def test_cancel_finds_a_squash_on_the_remote(self):
        self.assertEqual(self.cancel_after("--squash")[1], "")

    def test_cancel_without_a_connection_keeps_the_branch(self):
        output, branch = self.cancel_after("offline")
        self.assertTrue(branch)
        self.assertIn("could not make sure that its commits are merged. Could not fetch main", output)
        self.assertIn("Could not fetch main", self.attempt("T-1", 1)["kept_reason"])

    def test_close_does_not_call_the_work_of_an_earlier_attempt_merged(self):
        root, _, commit = self.github_ticket("one", verdict="BLOCKED")
        self.work("T-1", None, "--start-from", "main")  # The second worker finds that no change is necessary.
        [row] = cleanup_options(root, "T-1")["tickets"]
        self.assertEqual([(item["merged"], item["accepted"]) for item in row["branches"]], [(False, False)])
        self.run_cli(self.cli, "done", "T-1", "--no-merge", status=1)  # The commits of the first worker stop the cleanup.
        [row] = cleanup_options(root)["tickets"]
        self.assertFalse(row["branches"][0]["merged"])
        self.assertTrue(commit())

    def wait_until(self, done, seconds=20):
        deadline = monotonic() + seconds
        while not done() and monotonic() < deadline:
            sleep(0.05)
        self.assertTrue(done())

    def test_user_accepts_failed_checks_by_name(self):
        pr = "https://github.com/example/project/pull/12"
        self.run_cli("git", "-C", self.project, "branch", "-M", "main")
        self.new_ticket("T-1")
        self.work("T-1", "one", reference=pr)
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "github"
        state = fake_github(home, self.project, "feature/ticket-t-1-T-1-H-1", pr)
        good = {**json.loads(state.read_text()), "lint": "failure"}
        root = self.workflow.resolve()
        with patch.dict(os.environ, {"PATH": f"{home}{os.pathsep}{os.environ['PATH']}"}):
            def options(**update):
                state.write_text(json.dumps({**good, **update}))
                found = merge_options(root, "T-1")
                return found["failed"], found["problems"], found["warning"]
            self.assertEqual(options(), (["Lint, docs"], [], None))
            # If GitHub declares the important checks, only those decide.
            self.assertEqual(options(required=["Tests"]), ([], [], "These checks failed, but GitHub does not require them: Lint, docs."))
            self.assertEqual(options(required=["Lint, docs"]), ([], ["GitHub requires these checks, and they failed: Lint, docs."], None))

            state.write_text(json.dumps(good))
            read, change = self.serve_board()
            fields = {"ticket": "T-1", "needed": "1", "method": "squash"}
            for extra, status in (({}, 409), ({"failed": '["Lint, docs"]'}, 409), ({"accept": "1", "failed": '["Tests"]'}, 409),
                                  ({"accept": "1", "failed": "{}"}, 400)):
                with self.subTest(extra=extra):
                    self.assertEqual(change("/tickets/merge", **fields, **extra)[0], status)
            self.assertEqual(json.loads(state.read_text())["pull"]["state"], "OPEN")

            # The user merges on GitHub instead. The Board finds the merge, but does not accept the failure for the user.
            head = good["pull"]["headRefOid"]
            self.run_cli(home / "gh", "pr", "merge", pr, "--merge", "--match-head-commit", head)
            self.assertIn("These GitHub checks failed: Lint, docs.", change("/tickets/check", ticket="T-1")[1])
            html = read()
            self.assertIn("data-ticket-action='accept' data-ticket-id='T-1'", html)
            self.assertIn("<p class='callout needs-work'>Lint, docs</p>", html)
            self.assertTrue(merge_options(root, "T-1")["merged"])
            self.assertEqual(change("/tickets/accept", ticket="T-1", accept="1", failed='["Lint, docs"]')[0], 202)
            self.assertEqual(self.ticket_data("T-1")["merge"]["cleanup"], "complete")
            self.assertIn("Merged with failed checks: Lint, docs", read())

    def test_optional_failed_checks_are_recorded_automatically(self):
        pr = "https://github.com/example/project/pull/12"
        self.run_cli("git", "-C", self.project, "branch", "-M", "main")
        self.new_ticket("T-1")
        self.work("T-1", "one", reference=pr)
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "github"
        state = fake_github(home, self.project, "feature/ticket-t-1-T-1-H-1", pr)
        data = {**json.loads(state.read_text()), "lint": "failure", "required": ["Tests"]}
        state.write_text(json.dumps(data))
        with patch.dict(os.environ, {"PATH": f"{home}{os.pathsep}{os.environ['PATH']}"}):
            self.run_cli(home / "gh", "pr", "merge", pr, "--merge", "--match-head-commit", data["pull"]["headRefOid"])
            self.assertEqual(record_merges(self.workflow.resolve(), max_age=0), {"T-1": None})
        self.assertEqual([check["outcome"] for check in self.ticket_data("T-1")["merge"]["github"]["checks"]], ["SUCCESS", "FAILURE"])

    def test_board_syncs_models_and_gives_the_worker_a_note(self):
        self.new_ticket("T-1")
        with tempfile.TemporaryDirectory() as directory:
            tools = Path(directory)
            (self.workflow / "provider_models.json").write_text('{"providers": {}}', encoding="utf-8")
            (tools / "agy").write_text("#!/bin/sh\n[ \"$1\" = models ] && echo 'gemini-9-pro-high  Gemini 9 Pro (High)'; exit 0\n", encoding="utf-8")
            (tools / "agy").chmod(0o755)
            with patch.dict(os.environ, {"PATH": f"{directory}{os.pathsep}{os.environ['PATH']}", "CODEX_HOME": directory}):
                _, change = self.serve_board()
            self.assertEqual(change("/models/sync", token="wrong")[0], 403)
            status, answer = change("/models/sync")
            self.assertEqual(status, 200)
            synced = json.loads(answer)
            self.assertIn("codex", synced["problem"])  # The other stubs fail, and the rest is still usable.
            self.assertEqual([item["provider"] for item in synced["choices"]], ["antigravity"])
            choice = synced["choices"][0]["models"][0]
            fields = {"ticket": "T-1", "provider": "antigravity", "model": choice["id"], "effort": (choice["efforts"] or [""])[0], "start": "main"}
            self.assertEqual(change("/workers/run", **fields, note="x" * 4001)[0], 409)
            self.assertEqual(change("/workers/run", **fields, note="--clean-previous\nThe key is ready.")[0], 202)
            handoff = (self.workflow / "handoffs/T-1/H-1.md").read_text()
            self.assertIn("## Assignment Notes\n\n--clean-previous\nThe key is ready.", handoff)
            self.assertNotIn("clean_previous", self.attempt("T-1", 1))
            with monitor_lock(self.workflow, "T-1", blocking=True):
                pass

    def test_cancel_needs_a_finished_worker(self):
        self.new_ticket("T-1")
        self.run_cli(self.cli, "assign", "T-1", "worker")
        self.assertIn("has no result yet", self.run_cli(self.cli, "cancel", "T-1", "--reason", "Stop", status=1).stderr)

    def test_loops_and_missing_tickets(self):
        self.new_ticket("T-1")
        self.new_waiting("T-2", "--depends-on", "T-1")
        self.new_waiting("T-3", "--starts-from", "T-2")
        for base in ("T-2", "T-3"):
            self.assertIn("which waits for T-1", self.run_cli(self.cli, "touch", "T-1", "--starts-from", base, status=1).stderr)
        self.assertNotIn("starts_from", self.ticket_data("T-1"))
        (self.workflow / "tickets/T-1.md").unlink()
        self.assertIn("T-1 no longer exists. If this ticket does not need that work", self.board())
        self.assertIn("which waits for T-1", self.run_cli(
            self.cli, "new", "T-1", "--title", "Back", "--description", "D", "--acceptance", "A", "--depends-on", "T-3", status=1).stderr)
        self.run_cli(self.cli, "touch", "T-2", "--drop-dependency", "T-1")
        self.assertIn("Ready to start.", self.board())

    def test_board_notices_a_merge_that_was_not_recorded(self):
        def git(*arguments):
            self.run_cli("git", "-C", self.project, "-c", "user.name=F", "-c", "user.email=f@example.invalid", *arguments)

        for number, merge in enumerate((["merge", "-q", "--ff-only"], ["merge", "-q", "--no-ff", "-m", "Merge"], ["merge", "-q", "--squash"]), 1):
            with self.subTest(merge=merge):
                name = f"T-{number}"
                self.new_ticket(name)
                self.work(name, f"file-{number}")
                self.new_waiting(f"UI-{number}", "--depends-on", name)
                self.assertNotIn("already in the target branch", self.board())
                if number > 1:
                    git("commit", "--allow-empty", "-qm", "Before")
                git(*merge, self.attempt(name, 1)["branch"])
                if "--squash" in merge:
                    git("commit", "-qm", "Squashed")
                expected = self.commit_of("HEAD")
                git("commit", "--allow-empty", "-qm", "Later")
                board = self.board()
                self.assertIn(f"done {name} --merge-ref {expected[:12]}", board)
                self.assertIn(f"{name} is merged but not recorded", board)
                self.run_cli(self.cli, "done", name, "--merge-ref", expected[:12])
                self.assertNotIn("already in the target branch", self.board())

    def test_run_records_the_merge_it_waits_for(self):
        for name, option in (("T-1", "--depends-on"), ("T-2", "--starts-from")):
            with self.subTest(option=option):
                self.new_ticket(name)
                self.work(name, f"file-{name}")
                follower = f"UI-{name[-1]}"
                self.new_waiting(follower, option, name)
                self.run_cli("git", "-C", self.project, "merge", "-q", "--ff-only", self.attempt(name, 1)["branch"])
                self.work(follower, None, verdict="BLOCKED")
                self.assertEqual(self.ticket_data(name)["merge"]["cleanup"], "complete")
                self.assertEqual(self.attempt(follower, 1)["start_from"], "main")

    def test_board_records_merges_and_closes_tickets(self):
        (self.project / ".gitignore").write_text("build\n")
        self.run_cli("git", "-C", self.project, "add", ".gitignore")
        self.commit(self.project, "Ignore")
        self.new_ticket("T-1")
        self.work("T-1", "one", ignored="build")
        self.new_ticket("T-2")
        self.work("T-2", None)
        self.run_cli("git", "-C", self.project, "merge", "-q", "--ff-only", "feature/ticket-t-1-T-1-H-1")

        def wait_for(check):
            deadline = monotonic() + 20
            while not check() and monotonic() < deadline:
                sleep(.1)
            self.assertTrue(check())
        with subprocess.Popen([self.cli, "serve", "--port", "0"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as board:
            try:
                url = board.stdout.readline().strip().split()[-1]
                wait_for(lambda: (self.ticket_data("T-1")["merge"] or {}).get("cleanup") == "blocked")
                self.assertTrue((self.workflow / ".worktrees/T-1/H-1/build").exists())  # Ignored files are never deleted unasked.
                self.assertIsNone(self.ticket_data("T-2")["merge"])  # Without a merge there is no approval.
                with urlopen(url, timeout=10) as response:
                    html = response.read().decode()
                self.assertIn("data-ticket-action='clean' data-ticket-id='T-1'", html)
                self.assertIn("data-ticket-action='close' data-ticket-id='T-2'", html)
                token = re.search(r"name='token' value='([^']+)'", html)[1]

                def change(action, **fields):
                    return urlopen(Request(f"{url}/tickets/{action}", data=urlencode({"token": token, **fields}).encode()), timeout=30).close()
                with self.assertRaises(HTTPError) as outdated:
                    change("close", ticket="T-2", needed="2")
                self.assertEqual(outdated.exception.code, 409)
                outdated.exception.close()
                change("close", ticket="T-2", needed="1")
                self.assertTrue(self.ticket_data("T-2")["merge"]["no_changes"])
                change("clean", clean="T-1")
                wait_for(lambda: self.ticket_data("T-1")["merge"]["cleanup"] == "complete")
                self.assertFalse((self.workflow / ".worktrees/T-1/H-1").exists())
            finally:
                board.terminate()
                board.wait(timeout=10)

    def test_refused_merge_is_explained(self):
        self.new_ticket("T-1")
        self.work("T-1", "one")
        self.run_cli("git", "-C", self.project, "merge", "-q", "--ff-only", "feature/ticket-t-1-T-1-H-1")
        self.run_cli("git", "-C", self.project, "remote", "add", "origin", "https://github.com/example/project.git")
        root = self.workflow.resolve()
        self.assertIn("full GitHub pull request URL", record_merges(root)["T-1"])
        self.assertIsNone(self.ticket_data("T-1")["merge"])
        self.assertIn("full GitHub pull request URL", render_board(root, live=True, control_token="x"))
        self.run_cli("git", "-C", self.project, "remote", "remove", "origin")
        self.assertEqual(record_merges(root), {"T-1": None})
        self.assertEqual(merge_refusals(root), {})

    def test_main_branch_follows_the_remote(self):
        project, env = project_git(self.workflow.resolve())
        self.assertEqual(main_branch(project, env), "refs/heads/main")
        self.run_cli("git", "-C", self.project, "branch", "develop")
        self.run_cli("git", "-C", self.project, "update-ref", "refs/remotes/origin/develop", "HEAD")
        self.run_cli("git", "-C", self.project, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
        self.assertEqual(main_branch(project, env), "refs/heads/develop")
        self.run_cli("git", "-C", self.project, "branch", "-D", "develop")
        self.assertIsNone(main_branch(project, env))
        self.new_ticket("T-1")
        self.assertEqual(start_options(self.workflow.resolve(), "T-1")["options"][0]["value"], "current")

    def test_rerun_continues_the_work_and_cleans_up(self):
        (self.project / ".gitignore").write_text(".env\nbuild\n")
        self.run_cli("git", "-C", self.project, "add", ".gitignore")
        self.run_cli("git", "-C", self.project, "-c", "user.name=F", "-c", "user.email=f@example.invalid", "commit", "-qm", "Ignore")
        trees = self.workflow / ".worktrees/T-1"

        def branches():
            return self.run_cli("git", "-C", self.project, "branch", "--list", "feature/*", "--format=%(refname:short)").stdout.split()

        self.new_ticket("T-1")
        self.work("T-1", None, verdict="BLOCKED", ignored=".env")
        options = start_options(self.workflow.resolve(), "T-1")
        self.assertEqual([item["value"] for item in options["options"]], ["main"])
        self.assertEqual((options["cleanup"]["names"], options["cleanup"]["ignored"], options["cleanup"]["private"]), (["H-1"], [".env"], True))

        # Nothing was committed, so H-1 goes completely. Its handoff stays.
        self.work("T-1", "two", "--clean-previous", verdict="BLOCKED", ignored="build")
        self.assertFalse((trees / "H-1").exists())
        self.assertEqual(branches(), ["feature/ticket-t-1-T-1-H-2"])
        self.assertEqual((self.attempt("T-1", 1)["result"], self.attempt("T-1", 1)["worktree_removed"]), ("BLOCKED", True))
        self.assertFalse(start_options(self.workflow.resolve(), "T-1")["cleanup"]["private"])

        # The next attempt continues from the commits of H-2.
        self.work("T-1", "three", "--clean-previous", verdict="BLOCKED")
        self.assertTrue((trees / "H-3/two").exists())
        self.assertEqual(self.attempt("T-1", 3)["start_from"], "previous")
        self.assertEqual(branches(), ["feature/ticket-t-1-T-1-H-3"])

        # Starting over keeps the branch with the unused commits, and a worktree with uncommitted work.
        (trees / "H-3/draft").write_text("unsaved")
        self.work("T-1", "four", "--start-from", "current", "--clean-previous", verdict="BLOCKED")
        self.assertFalse((trees / "H-4/two").exists())
        self.assertTrue((trees / "H-3/draft").exists())
        self.assertIn("uncommitted changes", self.attempt("T-1", 3)["cleanup_note"])
        (trees / "H-3/draft").unlink()
        self.work("T-1", "five", "--clean-previous")
        self.assertEqual([path.name for path in trees.iterdir()], ["H-5"])
        self.assertEqual(self.attempt("T-1", 3)["kept_branch"], "feature/ticket-t-1-T-1-H-3")
        self.assertNotIn("cleanup_note", self.attempt("T-1", 3))
        self.assertEqual(branches(), ["feature/ticket-t-1-T-1-H-3", "feature/ticket-t-1-T-1-H-5"])

        self.run_cli("git", "-C", self.project, "merge", "-q", "--ff-only", "feature/ticket-t-1-T-1-H-5")
        done = self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD")
        self.assertIn("Kept branch feature/ticket-t-1-T-1-H-3", done.stdout)
        self.assertEqual(self.ticket_data("T-1")["merge"]["cleanup"], "complete")
        self.assertEqual(branches(), ["feature/ticket-t-1-T-1-H-3"])

    def test_worker_commands_follow_each_cli(self):
        catalog = {"providers": {
            "codex": {"models": [{"id": "gpt-x", "effort_levels": ["low"], "default_effort": "low"}, "broken"]},
            "antigravity": {"models": [{"id": "gemini-x", "effort_levels": ["high"], "effort_model_ids": {"high": "gemini-x-high"}},
                                       {"id": "gemini-y", "effort_levels": []}]},
            "claude-code": {"models": None}}}
        self.assertEqual([item["provider"] for item in worker_choices(catalog)], ["codex", "antigravity"])
        self.assertEqual(worker_choices({"providers": []}), [])
        self.assertEqual(worker_command(catalog, "codex", "gpt-x", "low")[4:8], ["--model", "gpt-x", "--effort", "low"])
        self.assertEqual(worker_command(catalog, "antigravity", "gemini-x", "high")[-2:], ["--model", "gemini-x-high"])
        self.assertEqual(worker_command(catalog, "antigravity", "gemini-y", "")[-2:], ["--model", "gemini-y"])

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

    def test_update_removes_retired_queue_files_with_current_manifest(self):
        retired = self.workflow / "workflow_queue.py"
        retired.write_bytes(b"# Former queue module\n")
        unrelated = self.workflow / "local_module.py"
        unrelated.write_bytes(b"# Local tool\n")
        queue_dir = self.workflow / ".queue"
        queue_dir.mkdir()
        (queue_dir / "state.json").write_text('{"items": []}')
        (queue_dir / ".gitignore").write_text("*\n")
        lock_dir = self.workflow / ".monitor-locks"
        lock_dir.mkdir()
        (lock_dir / "board-queue.lock").touch()
        (lock_dir / "T-1.lock").touch()

        self.run_cli(ROOT / "bb", "update", self.project)
        self.assertFalse(retired.exists())
        self.assertFalse(queue_dir.exists())
        self.assertFalse((lock_dir / "board-queue.lock").exists())
        self.assertTrue((lock_dir / "T-1.lock").is_file())
        self.assertFalse((self.workflow / "backups").exists())
        self.assertEqual(unrelated.read_bytes(), b"# Local tool\n")
        result = self.run_cli(ROOT / "bb", "update", self.project)
        self.assertIn("already up to date", result.stdout)

    def test_update_backs_up_and_removes_legacy_package_files(self):
        manifest = self.workflow / "install-manifest.txt"
        legacy = self.workflow / "workflow_board.py"
        legacy.write_text("# Local modification to an old managed file\n")
        custom = self.workflow / "worker_trace.py"
        custom.write_text("# A local file absent from the old manifest\n")
        vendor = self.workflow / "vendor"
        vendor.mkdir()
        (vendor / "highlight.min.js").write_text("// bundled legacy asset\n")
        manifest.write_text(manifest.read_text() + "workflow_board.py\nvendor/highlight.min.js\n")
        self.new_ticket("T-1")
        ticket = self.workflow / "tickets/T-1.md"
        original = ticket.read_bytes()

        self.run_cli(ROOT / "bb", "update", self.project)

        backup, = (self.workflow / "backups").glob("update-*")
        self.assertEqual((backup / legacy.name).read_text(), "# Local modification to an old managed file\n")
        self.assertEqual((backup / "vendor/highlight.min.js").read_text(), "// bundled legacy asset\n")
        self.assertFalse(legacy.exists())
        self.assertFalse(vendor.exists())
        self.assertEqual(custom.read_text(), "# A local file absent from the old manifest\n")
        self.assertEqual(ticket.read_bytes(), original)
        output = self.project / "board.html"
        self.run_cli(self.cli, "board", "--output", output)
        self.assertIn("Ticket T-1", output.read_text())
        self.assertIn("already up to date", self.run_cli(ROOT / "bb", "update", self.project).stdout)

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

    def test_workers_show_when_and_how_long_they_ran(self):
        self.new_ticket("T-1")
        self.work("T-1", "one", verdict="BLOCKED")
        self.work("T-1", "two")
        root, now = self.workflow.resolve(), time.time()
        for sequence, started, seconds in ((1, now - 3 * 86400, 1500), (2, now - 1, 0.5)):
            path = root / f"handoffs/T-1/H-{sequence}.runtime.json"
            path.write_text(json.dumps({**json.loads(path.read_text()), "started_at": started, "finished_at": started + seconds}))
        attempts = {"T-1": load_attempts(root, "T-1")}
        times = worker_times(root, attempts)
        self.assertEqual([(key, round(seconds, 1), active) for key, (_, seconds, active) in times.items()],
                         [(("T-1", 1), 1500, False), (("T-1", 2), 0.5, False)])
        used = {("T-1", 1): {"usage": {"input_tokens": 1_200_000, "output_tokens": 100_000, "reported_cost_usd": 1.5}},
                ("T-1", 2): {"usage": {"input_tokens": 40_000, "estimated_cost_usd": 0.25}}}
        overview = times_overview(times, used)
        self.assertIn("<dd class='worker-usage'>1.3M tokens · $1.75</dd>", overview)
        self.assertIn("<dd class='worker-usage'>1.3M tokens · $1.50 for 1 of 2 runs</dd>",
                      times_overview(times, {**used, ("T-1", 2): {"usage": {}}}))
        self.assertIn("<dt>Running now</dt><dd>0</dd>", overview)
        self.assertIn("<dt>Last 7 days</dt><dd>25 min <small>2 runs</small></dd>", overview)
        self.assertIn("<dt>Usual run</dt><dd>12 min", overview)
        html = render_monitors(root, attempts, runs=used)
        self.assertIn("<span class='worker-time'>40K<span class='unit'> tokens</span><small>2 runs: 1.3M</small></span>"
                      "<span class='worker-time'>$0.25<small>estimate</small><small>2 runs: $1.75</small></span>", html)
        self.assertIn("<span class='worker-time'>—</span><span class='worker-time'>—</span>", render_monitors(root, attempts, runs={}))
        self.assertIn("<span class='worker-time'>&lt; 1 min<small>2 runs: 25 min</small></span>", html)
        self.assertIn("data-short", html)

        # A record without times, or that cannot be read, must not hide the other workers.
        for text in ("{}", "broken"):
            (root / "handoffs/T-1/H-1.runtime.json").write_text(text)
            self.assertEqual(list(worker_times(root, attempts)), [("T-1", 2)])
        self.assertIn("<dt>Usual run</dt><dd>—", times_overview({}, {}))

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
                    self.assertIn("Needs attention", html)
                    self.assertIn("Not monitored", html)
                    self.assertEqual(html.count(">Stop worker</button>"), 4)  # Two workers, each in its ticket and under Workers.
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
                        self.assertIn("2 output", response.read().decode())
                finally:
                    board.terminate()
        finally:
            for handoff in (first, second):
                handoff.with_suffix(".release").touch()
            for process in processes:
                process.wait(timeout=5)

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
            "subprocess.run([os.environ['BB_CLI_PATH'], 'check', 'Unit tests', '--', 'true'], check=True)\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Checked', "
            "'--criterion', '1', 'Unit tests cover it', '--reference', sys.argv[1], '--evidence', 'https://example.invalid/evidence'], check=True)\n", pr,
        ]
        self.run_cli(self.cli, "run", "T-1", "worker", "--", *command)
        self.run_cli("git", "-C", self.project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                     "merge", "--no-ff", "-m", "Merge pull request #12",
                     "feature/ticket-t-1-T-1-H-1")
        branch = self.run_cli("git", "-C", self.project, "symbolic-ref", "--short", "HEAD").stdout.strip()
        head = self.run_cli("git", "-C", self.project, "rev-parse", "feature/ticket-t-1-T-1-H-1").stdout.strip()
        merged = self.run_cli("git", "-C", self.project, "rev-parse", "HEAD").stdout.strip()
        response = self.project / "pr.json"
        runs = self.project / "runs.json"
        statuses = self.project / "statuses.json"
        gh = self.project / "gh"
        gh.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
                      f"if sys.argv[1:4] == ['pr', 'view', {pr!r}]:\n"
                      "    assert sys.argv[4] == '--json'\n"
                      "    path = 'pr.json'\n"
                      "elif '/branches/' in sys.argv[2]:\n"
                      "    sys.exit('gh: Not Found (HTTP 404)')\n"
                      "else:\n"
                      "    assert sys.argv[1] == 'api' and '--paginate' in sys.argv and '--slurp' in sys.argv\n"
                      f"    assert sys.argv[2].startswith('repos/example/project/commits/{head}/')\n"
                      "    path = 'runs.json' if '/check-runs?' in sys.argv[2] else 'statuses.json'\n"
                      "print(Path(path).read_text())\n", encoding="utf-8")
        gh.chmod(0o700)
        record = {
            "url": pr, "state": "MERGED", "baseRefName": branch, "headRefName": "feature/ticket-t-1-T-1-H-1",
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
                ([{**check, "conclusion": "skipped"}], "no successful CI check"),
            ):
                runs.write_text(json.dumps([{"check_runs": checks}]), encoding="utf-8")
                result = self.run_cli(self.cli, "done", "T-1", "--merge-ref", merged, status=1)
                self.assertIn(reason, result.stderr)
                self.assertTrue(worktree.is_dir())
            runs.write_text(json.dumps([{"check_runs": [check]}]), encoding="utf-8")
            statuses.write_text(json.dumps([{"sha": head, "statuses": [{"context": "External CI", "state": "failure"}]}]),
                                encoding="utf-8")
            rejected = self.run_cli(self.cli, "done", "T-1", "--merge-ref", merged, status=1)
            self.assertIn("These GitHub checks failed: External CI.", rejected.stderr)
            self.run_cli(self.cli, "done", "T-1", "--merge-ref", merged, "--allow-failed-check", "Tests", status=1)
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
            "subprocess.run([os.environ['BB_CLI_PATH'], 'check', 'Unit tests', '--', 'true'], check=True)\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Checked', "
            "'--criterion', '1', 'Unit tests cover it', '--reference', 'fixture', '--evidence', 'https://example.invalid/evidence'], check=True)\n"
            "subprocess.run(['git', 'checkout', '-qb', 'fixture/changed-branch'], check=True)\n",
        ]
        result = self.run_cli(self.cli, "run", "T-1", "worker", "--", *command, status=1)
        self.assertIn("does not match worker branch feature/ticket-t-1-T-1-H-1", result.stderr)
        handoff = self.workflow / "handoffs/T-1/H-1.md"
        self.assertIsNone(json.loads(handoff.read_text().splitlines()[1])["result"])
        self.run_cli(self.cli, "board")
        board = (self.workflow / "board.html").read_text()
        self.assertIn("Worker report staged · not applied", board)
        self.assertIn("<strong>PASS</strong>", board)
        self.assertIn("does not match worker branch", board)
        self.assertIn("then use <code>bb result</code>", board)
        self.assertTrue(handoff.with_suffix(".result.runtime.json").exists())

    def test_uncommitted_worker_changes_cannot_pass_or_mark_ticket_done(self):
        self.new_ticket("T-1")
        worker = (
            "import os, subprocess\n"
            "from pathlib import Path\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'check', 'Unit tests', '--', 'true'], check=True)\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Checked', "
            "'--criterion', '1', 'Unit tests cover it', '--reference', 'HEAD', '--evidence', 'https://example.invalid/evidence'], check=True)\n"
            "Path('feature').write_text('uncommitted')\n"
        )
        run = self.run_cli(self.cli, "run", "T-1", "worker", "--", sys.executable, "-c", worker, status=1)
        self.assertIn("contains uncommitted changes", run.stderr)
        handoff = self.workflow / "handoffs/T-1/H-1.md"
        self.assertIsNone(json.loads(handoff.read_text().splitlines()[1])["result"])
        self.run_cli(self.cli, "board")
        board = (self.workflow / "board.html").read_text()
        self.assertIn("Worker report staged · not applied", board)
        self.assertIn("contains uncommitted changes", board)
        manual = self.run_cli(self.cli, "result", "T-1", "1", "PASS", "--summary", "Checked",
                              "--check", "Verified", "--reference", "HEAD",
                              "--evidence", "https://example.invalid/evidence", status=1)
        self.assertIn("contains uncommitted changes", manual.stderr)

        # Simulate a passing handoff accepted by an earlier version.
        lines = handoff.read_text().splitlines(keepends=True)
        recorded = json.loads(lines[1])
        recorded.update(result="PASS", worker_head=self.run_cli("git", "-C", self.project, "rev-parse", "HEAD").stdout.strip())
        handoff.write_text("".join([lines[0], json.dumps(recorded) + "\n", *lines[2:]]))
        done = self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD", status=1)
        self.assertIn("contains uncommitted changes", done.stderr)
        self.assertIsNone(json.loads((self.workflow / "tickets/T-1.md").read_text().splitlines()[1])["merge"])
        self.assertEqual((self.workflow / ".worktrees/T-1/H-1/feature").read_text(), "uncommitted")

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
            "subprocess.run([os.environ['BB_CLI_PATH'], 'check', 'Unit tests', '--', 'true'], check=True)\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Checked', "
            "'--criterion', '1', 'Unit tests cover it', '--reference', 'fixture', '--evidence', 'https://example.invalid/evidence'], check=True)\n",
        ]
        self.run_cli(self.cli, "run", "T-1", "worker", "--", *command)
        worktree = self.workflow / ".worktrees/T-1/H-1"
        self.run_cli("git", "-C", self.project, "merge", "--squash", "feature/ticket-t-1-T-1-H-1")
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
        self.run_cli("git", "-C", self.project, "show-ref", "--verify", "--quiet", "refs/heads/feature/ticket-t-1-T-1-H-1", status=1)

    def test_cleanup_discards_ignored_files_only_on_request(self):
        self.new_ticket("T-1")
        worker = (
            "import os, subprocess\n"
            "from pathlib import Path\n"
            "Path('.gitignore').write_text('build/\\n')\n"
            "subprocess.run(['git', 'add', '.gitignore'], check=True)\n"
            "subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', "
            "'commit', '-qm', 'Worker change'], check=True)\n"
            "Path('build').mkdir()\n"
            "Path('build/output').write_text('generated')\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'check', 'Unit tests', '--', 'true'], check=True)\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Checked', "
            "'--criterion', '1', 'Unit tests cover it', '--reference', 'fixture', '--evidence', 'https://example.invalid/evidence'], check=True)\n"
        )
        run = self.run_cli(self.cli, "run", "T-1", "worker", "--", sys.executable, "-c", worker)
        self.assertNotIn("Review warning", run.stderr)
        self.run_cli("git", "-C", self.project, "merge", "-q", "--ff-only", "feature/ticket-t-1-T-1-H-1")
        worktree = self.workflow / ".worktrees/T-1/H-1"
        blocked = self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD", status=1)
        self.assertIn("build/", blocked.stderr)
        self.assertIn("--discard-ignored", blocked.stderr)
        self.assertTrue((worktree / "build/output").is_file())
        (worktree / "notes.txt").write_text("unsaved")
        blocked = self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD", "--discard-ignored", status=1)
        self.assertIn("contains local changes or files", blocked.stderr)
        (worktree / "notes.txt").unlink()
        self.run_cli(self.cli, "done", "T-1", "--merge-ref", "HEAD", "--discard-ignored")
        self.assertFalse(worktree.exists())

    def test_passing_report_warns_about_missing_commits_and_failed_process(self):
        self.new_ticket("T-1")
        worker = (
            "import os, subprocess, sys\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'check', 'Unit tests', '--', 'true'], check=True)\n"
            "subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'PASS', '--summary', 'Checked', "
            "'--criterion', '1', 'Unit tests cover it', '--reference', 'fixture', '--evidence', 'https://example.invalid/evidence'], check=True)\n"
            "sys.exit(3)\n"
        )
        run = self.run_cli(self.cli, "run", "T-1", "worker", "--", sys.executable, "-c", worker, status=3)
        self.assertIn("made no commits", run.stderr)
        record = json.loads((self.workflow / "handoffs/T-1/H-1.md").read_text().splitlines()[1])
        self.assertEqual(record["result"], "PASS")
        self.assertEqual(len(record["warnings"]), 2)
        self.run_cli(self.cli, "board")
        self.assertIn("ended with exit code 3", (self.workflow / "board.html").read_text())

    def test_worker_does_not_inherit_an_open_stdin(self):
        self.new_ticket("T-1")
        with subprocess.Popen([self.cli, "run", "T-1", "worker", "--", sys.executable, "-c",
                               "import sys; assert sys.stdin.read() == ''"],
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as monitor:
            try:
                self.assertEqual(monitor.wait(timeout=10), 0)
            finally:
                if monitor.poll() is None:
                    monitor.terminate()

    def test_prune_previews_then_removes_only_done_ticket_logs(self):
        for name in ("T-1", "T-2"):
            self.new_ticket(name)
            self.run_cli(self.cli, "assign", name, "worker")
            for kind in ("streams", "traces"):
                folder = self.workflow / ".telemetry" / kind / name / "H-1"
                folder.mkdir(parents=True)
                (folder / "log").write_text("output")
        self.record_pass("T-1")
        self.run_cli(self.cli, "done", "T-1", "--merge-ref", "commit")
        telemetry = self.workflow / ".telemetry"
        self.assertIn("Would remove 0 bytes", self.run_cli(self.cli, "prune").stdout)
        self.assertIn("streams/T-1", self.run_cli(self.cli, "prune", "--days", "0").stdout)
        self.assertTrue((telemetry / "streams/T-1").is_dir())
        self.run_cli(self.cli, "prune", "--days", "0", "--apply")
        self.assertFalse((telemetry / "streams/T-1").exists())
        self.assertTrue((telemetry / "traces/T-1").is_dir())
        self.run_cli(self.cli, "prune", "--days", "0", "--traces", "--apply")
        self.assertFalse((telemetry / "traces/T-1").exists())
        for kind in ("streams", "traces"):
            self.assertTrue((telemetry / kind / "T-2/H-1/log").is_file())
        self.assertIn("is not done", self.run_cli(self.cli, "prune", "T-2", "--apply", status=1).stderr)

    def test_command_names_and_version_are_consistent(self):
        self.assertIn("bb assign", self.run_cli(self.cli, "assign", "--help").stdout)
        self.assertIn("bb result", self.run_cli(self.cli, "result", "--help").stdout)
        self.assertRegex(self.run_cli(self.cli, "--version").stdout, r"^bb_mini \d+\.\d+\.\d+\n$")
        self.new_ticket("T-1")
        self.run_cli(self.cli, "--root", self.workflow, "assign", "T-1", "worker")

    def test_board_shows_the_next_step_and_review_feedback(self):
        self.new_ticket("T-1")
        self.run_cli(self.cli, "assign", "T-1", "worker")
        self.record_pass("T-1")
        board = self.workflow / "board.html"
        self.run_cli(self.cli, "board")
        self.assertIn("bb done T-1 --merge-ref COMMIT", board.read_text())
        self.run_cli(self.cli, "request-changes", "T-1", "--attempt", "1", "--notes", "Handle <empty> input")
        self.run_cli(self.cli, "board")
        html = board.read_text()
        self.assertIn("<p class='card-note'>Handle &lt;empty&gt; input</p>", html)
        self.assertIn("<strong>Your feedback</strong> Handle &lt;empty&gt; input", html)
        self.assertIn("bb run T-1 MODEL-EFFORT", html)
        self.assertNotIn("bb done T-1", html)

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
from bb_mini import models as sync_models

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
sync_models.fetch_prices = lambda name: {'models': {name: {}}, 'source': 'fixture'}
sys.exit(sync_models.sync([provider], output))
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
        for field in ("providers", "prices"):
            self.assertEqual(set(json.loads(output.read_text())[field]), set(providers))

    def test_partial_model_refresh_preserves_failed_provider(self):
        output = self.project / "provider_models.json"
        previous = {"models": [{"id": "prior-codex"}], "source": "fixture"}
        output.write_text(json.dumps({"providers": {"codex": previous}, "prices": {"claude-code": {"models": {"kept": {}}}}}))
        updated = {"models": [{"id": "new-claude"}], "source": "fixture"}
        with patch.object(
            sync_models, "refresh", side_effect=[RuntimeError("unavailable"), updated],
        ), patch.object(sync_models, "fetch_prices", side_effect=[{"models": {"new": {}}, "source": "page"}, RuntimeError("offline")]):
            self.assertEqual(sync_models.sync(["codex", "claude-code"], output), 1)
        self.assertEqual(json.loads(output.read_text())["providers"], {"codex": previous, "claude-code": updated})
        self.assertEqual({key: list(value["models"]) for key, value in json.loads(output.read_text())["prices"].items()},
                         {"codex": ["new"], "claude-code": ["kept"]})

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
