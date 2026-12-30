"""Use the Board in a real Chrome. Kept out of the default suite, because it needs Chrome and Playwright:

uvx --python 3.12 --with playwright python -B -m unittest tests.browser_board
"""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import unittest

from playwright.sync_api import expect, sync_playwright

from bb_mini import __version__
from tests.support import fake_github, stub_provider_clis

setUpModule = stub_provider_clis

ROOT = Path(__file__).resolve().parents[1]
ASK = """
import os, subprocess, sys
answer = subprocess.check_output([os.environ['BB_CLI_PATH'], 'ask', 'Keep the old field?',
    '--option', 'Keep it: No data is lost', '--option', 'Drop it'], text=True).strip()
open(sys.argv[1], 'w').write(answer)
subprocess.run([os.environ['BB_CLI_PATH'], 'report', 'BLOCKED', '--summary', 'Asked', '--blocker', answer], check=True)
"""

PASS_WITH_COMMIT = """
import os, subprocess, sys
subprocess.run(['git', '-c', 'user.name=F', '-c', 'user.email=f@example.invalid', 'commit', '--allow-empty', '-qm', 'Empty'], check=True)
open('one', 'w').write('one')
subprocess.run(['git', 'add', 'one'], check=True)
subprocess.run(['git', '-c', 'user.name=F', '-c', 'user.email=f@example.invalid', 'commit', '-qm', 'Work'], check=True)
cli = os.environ['BB_CLI_PATH']
subprocess.run([cli, 'check', 'Tests', '--', 'true'], check=True)
subprocess.run([cli, 'report', 'PASS', '--summary', 'Done', '--criterion', '1', 'Tests cover it', '--reference', sys.argv[1],
                '--evidence', 'https://example.invalid/e'], check=True)
"""


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch(channel="chrome")
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        # The monitor of a worker that has just ended can write its last record during the cleanup.
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.context = self.browser.new_context(viewport={"width": 1360, "height": 900})
        self.addCleanup(self.context.close)
        self.context.set_default_timeout(10_000)
        self.problems = []
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda error: self.problems.append(str(error)))
        self.page.on("console", lambda message: self.problems.append(message.text)
                     if message.type == "error" and "favicon" not in str(message.location) else None)
        self.cli = self.project("my-app")
        for number, title in enumerate(("Export <b>reports</b>", "Fix the login"), 1):
            self.ticket(self.cli, f"T-{number}", title)

    def tearDown(self):
        self.assertEqual(self.problems, [], "The page reported errors.")

    def run_command(self, *command):
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def project(self, name):
        path = self.home / name
        self.run_command("git", "init", "-q", "-b", "main", path)
        self.run_command("git", "-C", path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                         "commit", "--allow-empty", "-qm", "Initial commit")
        self.run_command(ROOT / "bb", "init", path)
        return path / ".bb/bb"

    def ticket(self, cli, identifier, title):
        self.run_command(cli, "new", identifier, "--title", title, "--description", "Example", "--acceptance", "It works")

    def start(self, *command, **options):
        process = subprocess.Popen(command, text=True, **options)

        def stop():
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process.stdout:
                process.stdout.close()
        self.addCleanup(stop)
        return process

    def serve(self, cli):
        board = self.start(cli, "serve", "--port", "0", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return board.stdout.readline().split()[-1]

    def work(self, cli, identifier, script, *arguments):
        return self.start(cli, "run", identifier, "worker", "--", sys.executable, "-c", script, *arguments,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_tabs_search_and_ticket_details(self):
        page = self.page
        page.goto(self.serve(self.cli))
        expect(page.locator(".version").first).to_have_text(f"bb_mini {__version__}")
        cards = page.locator("#ticket-board .ticket-card:visible")
        expect(cards).to_have_count(2)
        page.get_by_label("Search tickets").fill("login")
        expect(cards).to_have_count(1)
        page.get_by_label("Search tickets").fill("nothing like this")
        expect(page.locator("#no-matches")).to_be_visible()
        page.get_by_label("Search tickets").fill("")
        page.get_by_role("button", name="List", exact=True).click()
        expect(page.locator("#ticket-board")).to_have_class(re.compile(r"\blist\b"))
        cards.filter(has_text="reports").get_by_role("link").first.click()
        # Ticket text is shown as written, never as markup.
        expect(page.locator("#drawer-title")).to_have_text("Export <b>reports</b>")
        expect(page.locator("#ticket-drawer")).to_contain_text("It works")
        page.keyboard.press("Escape")
        expect(page.locator("#ticket-drawer")).to_be_hidden()
        for name, section in (("Workers", "#monitors"), ("Performance", "#performance"), ("Tickets", "#tickets")):
            page.get_by_role("navigation").get_by_role("link", name=name).click()
            expect(page.locator(section)).to_be_visible()
            expect(page.locator("main > section:visible")).to_have_count(1)

    def test_answer_a_worker_with_an_option(self):
        answer = self.home / "answer.txt"
        worker = self.work(self.cli, "T-1", ASK, str(answer))
        page = self.page
        page.goto(self.serve(self.cli) + "/#monitors")
        card = page.locator(".worker-card[data-attention]")
        expect(card).to_contain_text("Keep the old field?", timeout=20_000)
        expect(page.locator("#worker-count")).to_have_text("1")
        expect(card).to_contain_text(re.compile(r"started .+ · running for .+ · waiting for you for "))
        expect(page.locator(".worker-totals div").first).to_contain_text("Running now1")
        # A half-written answer survives a refresh that redraws the list, here because another worker appears.
        card.get_by_label("Answer", exact=True).fill("Let me think")
        page.get_by_role("heading", name="Workers", exact=True).click()
        self.work(self.cli, "T-2", "import time; time.sleep(120)")
        expect(page.locator(".worker-card")).to_have_count(2, timeout=20_000)
        expect(card.get_by_label("Answer", exact=True)).to_have_value("Let me think")
        card.get_by_role("button", name="Keep it").click()
        expect(page.locator("#monitor-status")).to_have_text("Answer sent.")
        self.assertEqual(worker.wait(timeout=20), 0)
        self.assertEqual(answer.read_text(), "Keep it: No data is lost")

    def test_stop_a_worker_only_after_confirmation(self):
        worker = self.work(self.cli, "T-1", "import time; print('working', flush=True); time.sleep(120)")
        page = self.page
        page.goto(self.serve(self.cli) + "/#monitors")
        stop = page.locator(".worker-card").get_by_role("button", name="Stop worker")
        expect(stop).to_be_visible(timeout=20_000)
        stop.click()
        page.get_by_role("button", name="Cancel").click()
        expect(page.locator("#confirm-dialog")).to_be_hidden()
        self.assertIsNone(worker.poll())
        stop.click()
        page.locator("[data-confirm-accept]").click()
        worker.wait(timeout=20)

    def test_bars_of_a_model_are_level(self):
        self.assertEqual(self.work(self.cli, "T-1", "pass").wait(timeout=20), 0)
        page = self.page
        page.goto(self.serve(self.cli) + "/#performance")
        for width in (1360, 1000):
            page.set_viewport_size({"width": width, "height": 900})
            boxes = page.evaluate("""() => {
                const root = document.getElementById('ticket-performance'), data = JSON.parse(root.dataset.performance);
                const audit = {context_tokens: 20000, context_window: 200000};
                data.runs = ['first', 'second'].map((model, index) => ({...data.runs[0], model, seconds: 60 + index, audit: index ? audit : {context_tokens: 9},
                    input_tokens: 1000, output_tokens: 10, cache_read_tokens: 5, cost: 0.1 + index, cost_estimated: Boolean(index)}));
                root.dataset.performance = JSON.stringify(data);
                initPerformance();
                return [...root.querySelectorAll('[data-perf-models] tr')].map(row => [...row.querySelectorAll('.perf-bar')].map(bar => {
                    const {top, width} = bar.getBoundingClientRect();
                    return [Math.round(top), Math.round(width)];
                }));
            }""")
            self.assertEqual([len(row) for row in boxes], [4, 4])
            for row in boxes:
                self.assertEqual(len({tuple(bar) for bar in row}), 1, f"The bars are not level at {width} px: {row}")

    def test_run_a_ready_ticket_and_show_local_times(self):
        (self.cli.parent / "provider_models.json").write_text(json.dumps({"providers": {
            "codex": {"models": [{"id": "gpt-x", "effort_levels": ["low", "high"], "default_effort": "low"}]},
            "claude-code": {"models": [{"id": "claude-x", "effort_levels": ["low", "high"]}]}}}), encoding="utf-8")
        tools = self.home / "tools"
        tools.mkdir()
        (tools / "claude").write_text("#!/bin/sh\necho '{\"type\":\"system\"}'\n", encoding="utf-8")
        (tools / "claude").chmod(0o755)
        path = os.environ["PATH"]
        os.environ["PATH"] = f"{tools}{os.pathsep}{path}"
        self.addCleanup(os.environ.__setitem__, "PATH", path)
        context = self.browser.new_context(viewport={"width": 1360, "height": 900}, timezone_id="Asia/Ho_Chi_Minh", locale="en-GB")
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.problems.append(str(error)))
        page.goto(self.serve(self.cli))
        ready = page.locator("[data-lane=ready] .ticket-card")
        expect(ready).to_have_count(2)
        dialog = page.locator("#run-dialog")
        expect(page.locator("[data-run]:visible")).to_have_count(0)  # Only an open ticket offers to run.
        ready.get_by_role("link", name="reports").click()
        page.locator("#ticket-drawer [data-run]").click()
        expect(dialog).to_contain_text("Run T-1")
        # Nothing is chosen for the user the first time.
        self.assertFalse(page.evaluate("document.getElementById('run-form').checkValidity()"))
        dialog.get_by_label("CLI").select_option("Codex")
        dialog.get_by_label("Model").select_option("gpt-x")
        expect(dialog.get_by_label("Effort")).to_have_value("low")
        dialog.get_by_label("CLI").select_option("Claude Code")
        expect(dialog.get_by_label("Model")).to_have_value("")
        dialog.get_by_label("Model").select_option("claude-x")
        dialog.get_by_label("Effort").select_option("high")
        expect(dialog.get_by_label("Start from")).to_have_value("main")
        expect(dialog.locator("#run-cleanup")).to_be_hidden()
        dialog.get_by_role("button", name="Run worker").click()
        expect(dialog).to_be_hidden(timeout=25_000)
        expect(ready).to_have_count(1)
        expect(page.locator("[data-lane=in-progress] .ticket-id").first).to_have_text("T-1")
        # The open ticket follows, and the last choice is ready for the next one.
        expect(page.locator("#drawer-meta")).to_contain_text("In Progress")
        expect(page.locator("#ticket-drawer [data-run]")).to_have_count(0)
        page.keyboard.press("Escape")
        page.get_by_role("link", name="Fix the login").click()
        page.locator("#ticket-drawer [data-run]").click()
        expect(dialog.get_by_label("Model")).to_have_value("claude-x")
        expect(dialog.get_by_label("Effort")).to_have_value("high")
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        expect(page.locator("#ticket-drawer")).to_be_hidden()

        # Raw events are read once, when opened, so the worker has to be finished by then.
        runtime = self.cli.parent / "handoffs/T-1/H-1.runtime.json"
        deadline = monotonic() + 20
        while json.loads(runtime.read_text())["phase"] in ("starting", "running") and monotonic() < deadline:
            sleep(.1)
        page.locator("[data-lane=in-progress] h3 a").click()
        page.locator("#ticket-drawer").get_by_text("Worker activity", exact=True).click()
        page.locator("#ticket-drawer").get_by_text("Raw events", exact=True).click()
        moment = page.locator("#ticket-drawer .trace-events time").first
        expect(moment).to_be_visible()
        utc = datetime.fromisoformat(moment.get_attribute("datetime"))
        self.assertEqual(moment.text_content(), f"{utc + timedelta(hours=7):%H:%M:%S}")
        self.assertNotIn(" UTC", page.locator("#ticket-drawer").inner_text())

    def test_run_again_on_the_work_of_another_ticket(self):
        commit = ["git", "-c", "user.name=F", "-c", "user.email=f@example.invalid", "commit", "--allow-empty", "-qm", "Work"]
        report = "import os, subprocess, sys; subprocess.run(sys.argv[2:], check=True) if sys.argv[1] == 'PASS' else None; " \
                 "cli = os.environ['BB_CLI_PATH']; subprocess.run([cli, 'check', 'Tests', '--', 'true'], check=True); " \
                 "subprocess.run([cli, 'report', sys.argv[1], '--summary', 'Done', *(['--blocker', 'Stuck'] if sys.argv[1] == 'BLOCKED' else " \
                 "['--criterion', '1', 'Tests cover it', '--reference', 'commit', '--evidence', 'https://example.invalid/e'])], check=True)"
        self.run_command(self.cli, "run", "T-1", "worker", "--", sys.executable, "-c", report, "PASS", *commit)
        self.run_command(self.cli, "touch", "T-2", "--starts-from", "T-1")
        self.run_command(self.cli, "new", "T-3", "--title", "Undeclared", "--description", "Use the code of T-1", "--acceptance", "It works")
        self.run_command(self.cli, "run", "--start-from", "current", "T-2", "worker", "--", sys.executable, "-c", report, "BLOCKED")
        (self.cli.parent / "provider_models.json").write_text(json.dumps({"providers": {
            "claude-code": {"models": [{"id": "claude-x", "effort_levels": ["low"]}]}}}), encoding="utf-8")
        page = self.page
        page.goto(self.serve(self.cli))
        dialog = page.locator("#run-dialog")
        start, note = dialog.get_by_label("Start from"), dialog.locator("#run-start-note")
        page.get_by_role("link", name="Undeclared").click()
        page.locator("#ticket-drawer [data-run]").click()
        expect(note).to_contain_text("The description names T-1")
        expect(page.locator("#ticket-drawer .ticket-about")).to_contain_text("The description names T-1")
        expect(start).to_have_value("")  # Only the user knows if the ticket needs the work that it names.
        self.assertFalse(page.evaluate("document.getElementById('run-form').elements.start.checkValidity()"))
        start.select_option("main")
        expect(note).to_contain_text("Check that the starting point has the code")
        start.select_option("T-1")
        expect(note).to_be_hidden()
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        page.get_by_role("link", name="Fix the login").click()
        about = page.locator("#ticket-drawer .ticket-links")
        expect(about).to_contain_text("T-1 · In Review")
        about.get_by_role("link", name="T-1").click()  # A link goes to the other ticket, and that one links back.
        expect(about).to_contain_text("Needed by")
        about.get_by_role("link", name="T-2").click()
        page.locator("#ticket-drawer [data-run]").click()
        expect(start).to_have_value("T-1")
        expect(note).to_be_hidden()
        start.select_option("main")
        expect(note).to_contain_text("This ticket builds on T-1")
        start.select_option("T-1")
        expect(dialog.get_by_label("Delete the old worktree of H-1")).to_be_checked()
        dialog.get_by_label("CLI").select_option("Claude Code")
        dialog.get_by_label("Model").select_option("claude-x")
        dialog.get_by_label("Effort").select_option("low")
        dialog.get_by_role("button", name="Run worker").click()
        expect(dialog).to_be_hidden(timeout=25_000)
        record = json.loads((self.cli.parent / "handoffs/T-2/H-2.md").read_text().splitlines()[1])
        self.assertEqual((record["start_from"], record["clean_previous"]), ("T-1", True))

    def test_cancel_release_and_reopen_a_ticket(self):
        self.run_command(self.cli, "new", "T-3", "--title", "Follow up", "--description", "Later", "--acceptance", "Works", "--depends-on", "T-2")
        page = self.page
        page.goto(self.serve(self.cli))
        drawer, dialog = page.locator("#ticket-drawer"), page.locator("#ticket-dialog")
        expect(page.locator("[data-ticket-action]:visible")).to_have_count(0)  # Only an open ticket offers to change it.
        page.get_by_role("link", name="Fix the login").click()
        drawer.get_by_role("button", name="Cancel ticket").click()
        dialog.get_by_role("button", name="Keep as is").click()
        expect(dialog).to_be_hidden()
        drawer.get_by_role("button", name="Cancel ticket").click()
        dialog.get_by_role("button", name="Cancel ticket").click()  # Without a reason, nothing is sent.
        expect(dialog).to_be_visible()
        dialog.get_by_label("Reason").fill("No longer <needed>")
        dialog.get_by_role("button", name="Cancel ticket").click()
        expect(dialog).to_be_hidden()
        expect(page.locator("#drawer-meta")).to_contain_text("Cancelled")
        page.keyboard.press("Escape")
        expect(page.locator("[data-lane=done] .ticket-card")).to_contain_text("No longer <needed>")

        page.locator("[data-lane=blocked]").get_by_role("link", name="Follow up").click()
        drawer.get_by_role("button", name="Stop waiting for T-2").click()
        dialog.get_by_role("button", name="Stop waiting", exact=True).click()
        expect(page.locator("#drawer-meta")).to_contain_text("Ready")
        page.keyboard.press("Escape")
        page.get_by_role("link", name="Fix the login").click()
        drawer.get_by_role("button", name="Reopen ticket").click()
        expect(dialog.get_by_label("Reason")).to_be_hidden()
        dialog.get_by_role("button", name="Reopen ticket").click()
        expect(page.locator("#drawer-meta")).to_contain_text("Ready")

    def test_close_a_ticket_and_delete_its_worktree(self):
        (self.cli.parent.parent / ".git/info/exclude").write_text(".bb/\nbuild\n")
        script = "import os, subprocess; open('build', 'w').write('x'); cli = os.environ['BB_CLI_PATH']; " \
                 "subprocess.run([cli, 'check', 'Tests', '--', 'true'], check=True); subprocess.run([cli, 'report', 'PASS', '--summary', 'Tried it', " \
                 "'--criterion', '1', 'Tests cover it', '--reference', 'none', '--evidence', 'https://example.invalid/e'], check=True)"
        self.run_command(self.cli, "run", "T-2", "worker", "--", sys.executable, "-c", script)
        page = self.page
        page.goto(self.serve(self.cli))
        drawer, dialog = page.locator("#ticket-drawer"), page.locator("#ticket-dialog")
        page.get_by_role("link", name="Fix the login").click()
        drawer.get_by_role("button", name="Close ticket").click()
        clean = dialog.get_by_label("Delete the old worktree of H-1")
        expect(clean).to_be_checked()
        expect(dialog).to_contain_text("The evidence files of the worker are also deleted.")
        clean.uncheck()
        dialog.get_by_role("button", name="Close ticket").click()
        expect(page.locator("#drawer-meta")).to_contain_text("Done")
        expect(page.locator("[data-lane=done] .ticket-card")).to_contain_text("Worktree kept")
        page.keyboard.press("Escape")
        page.locator("#ticket-cleanup").get_by_role("button", name="Clean up").click()  # The list of all finished tickets.
        expect(dialog).to_contain_text("T-2 · Fix the login")
        expect(dialog).to_contain_text("Also deletes files that Git ignores: build.")
        expect(clean).to_be_checked()
        clean.uncheck()
        expect(dialog.get_by_role("button", name="Delete selected")).to_be_disabled()
        clean.check()
        tree = self.cli.parent / ".worktrees/T-2/H-1"
        self.assertTrue(tree.exists())
        dialog.get_by_role("button", name="Delete selected").click()
        expect(dialog).to_be_hidden()
        # It is deleted in the background, and recorded last.
        record = self.cli.parent / "tickets/T-2.md"
        deadline = monotonic() + 15
        while '"cleanup": "complete"' not in record.read_text() and monotonic() < deadline:
            sleep(.1)
        self.assertIn('"cleanup": "complete"', record.read_text())
        self.assertFalse(tree.exists())
        page.get_by_role("button", name="Refresh").click()
        expect(page.locator("#ticket-cleanup button")).to_have_count(0)

    def test_delete_a_branch_that_a_cancelled_ticket_left_on_this_computer(self):
        self.run_command(self.cli, "run", "T-2", "worker", "--", sys.executable, "-c", PASS_WITH_COMMIT, "commit")
        page = self.page
        page.goto(self.serve(self.cli))
        drawer, dialog = page.locator("#ticket-drawer"), page.locator("#ticket-dialog")
        page.get_by_role("link", name="Fix the login").click()
        drawer.get_by_role("button", name="Cancel ticket").click()
        dialog.get_by_label("Reason").fill("Not necessary")
        dialog.get_by_label("Delete the old worktree of H-1").check()
        dialog.get_by_role("button", name="Cancel ticket").click()
        card = page.locator("[data-lane=done] .ticket-card")
        deadline = monotonic() + 15
        while (self.cli.parent / ".worktrees/T-2/H-1").exists() and monotonic() < deadline:
            sleep(.1)
        page.keyboard.press("Escape")
        page.get_by_role("button", name="Refresh").click()
        expect(card).to_contain_text("Branch kept on this computer", timeout=20_000)
        page.locator("#ticket-cleanup").get_by_role("button", name="Clean up").click()
        branch = dialog.get_by_label("Delete the branch feature/fix-the-login-T-2-H-1 on this computer")
        expect(branch).not_to_be_checked()
        expect(dialog).to_contain_text("It has commits that are not merged. This can be the only copy.")
        branch.check()
        dialog.get_by_role("button", name="Delete selected").click()
        expect(dialog).to_be_hidden()
        expect(page.locator("#ticket-cleanup button")).to_have_count(0)
        expect(card).not_to_contain_text("Branch kept")

    def test_answer_and_stop_a_worker_inside_its_ticket(self):
        answer = self.home / "answer.txt"
        worker = self.work(self.cli, "T-1", ASK, str(answer))
        page = self.page
        page.goto(self.serve(self.cli))
        drawer = page.locator("#ticket-drawer")
        page.locator("[data-lane=in-progress]").get_by_role("link", name="reports").click(timeout=20_000)
        expect(drawer).to_contain_text("Keep the old field?", timeout=20_000)  # The ticket follows its worker without a reload.
        drawer.get_by_label("Answer", exact=True).fill("Let me think")
        page.locator("#drawer-title").click()
        page.get_by_role("button", name="Refresh").dispatch_event("click")
        self.work(self.cli, "T-2", "import time; print('working', flush=True); time.sleep(120)")
        expect(page.locator("[data-lane=in-progress] .ticket-id")).to_have_count(2, timeout=20_000)
        expect(drawer.get_by_label("Answer", exact=True)).to_have_value("Let me think")
        drawer.get_by_role("button", name="Send answer").click()
        self.assertEqual(worker.wait(timeout=20), 0)
        self.assertEqual(answer.read_text(), "Let me think")
        expect(page.locator("#drawer-meta")).to_contain_text("Blocked", timeout=20_000)
        page.keyboard.press("Escape")

        page.get_by_role("link", name="Fix the login").click()
        drawer.get_by_role("button", name="Stop worker").click()
        page.locator("[data-confirm-accept]").click()
        drawer.get_by_role("button", name="Record result").click(timeout=20_000)
        dialog = page.locator("#ticket-dialog")
        dialog.get_by_label("Result").select_option("FAIL")
        dialog.get_by_label("What occurred?").fill("I stopped the worker")
        dialog.get_by_role("button", name="Record result").click()
        expect(page.locator("#drawer-meta")).to_contain_text("Needs Work")

    def test_request_changes_then_run_again_with_a_note(self):
        (self.cli.parent / "provider_models.json").write_text(json.dumps({"providers": {
            "codex": {"models": [{"id": "gpt-x", "effort_levels": ["low"]}]}}}), encoding="utf-8")
        self.run_command(self.cli, "run", "T-2", "worker", "--", sys.executable, "-c", PASS_WITH_COMMIT, "commit")
        page = self.page
        page.goto(self.serve(self.cli))
        drawer, dialog, run = page.locator("#ticket-drawer"), page.locator("#ticket-dialog"), page.locator("#run-dialog")
        page.get_by_role("link", name="Fix the login").click()
        expect(drawer.get_by_role("button", name="Merge pull request")).to_have_count(0)
        drawer.get_by_role("button", name="Check for a merge now").click()
        expect(dialog).to_contain_text("did not find this work in main", timeout=20_000)
        self.problems.clear()  # The browser logs the refusal, which is the expected answer.
        dialog.get_by_role("button", name="Close").click()
        drawer.get_by_role("button", name="Request changes").click()
        dialog.get_by_label("What must change?").fill("Handle <empty> names")
        dialog.get_by_role("button", name="Save and run again").click()
        expect(run).to_contain_text("Run T-2")
        expect(run.get_by_label("Start from")).to_have_value("previous")
        expect(page.locator("#drawer-meta")).to_contain_text("Needs Work")
        run.get_by_label("CLI").select_option("Codex")
        run.get_by_label("Model").select_option("gpt-x")
        run.get_by_label("Effort").select_option("low")
        run.get_by_label("Note for the worker").fill("Start with the form")
        run.get_by_role("button", name="Run worker").click()
        expect(run).to_be_hidden(timeout=25_000)
        self.assertIn("Start with the form", (self.cli.parent / "handoffs/T-2/H-2.md").read_text())

    def test_merge_the_pull_request_of_a_ticket(self):
        url = "https://github.com/example/project/pull/12"
        project = self.cli.parent.parent
        (project / ".git/info/exclude").write_text(".bb/\nbuild\n.env\n")
        self.run_command(self.cli, "run", "T-2", "worker", "--", sys.executable, "-c", PASS_WITH_COMMIT, url)
        tree = self.cli.parent / ".worktrees/T-2/H-1"
        (tree / "build").write_text("x")
        (tree / ".env").write_text("x")
        home = self.home.resolve() / "github"
        state = fake_github(home, self.cli.parent.parent, "feature/fix-the-login-T-2-H-1", url)
        path = os.environ["PATH"]
        os.environ["PATH"] = f"{home}{os.pathsep}{path}"
        self.addCleanup(os.environ.__setitem__, "PATH", path)
        page = self.page
        page.goto(self.serve(self.cli))
        drawer, dialog = page.locator("#ticket-drawer"), page.locator("#ticket-dialog")
        page.get_by_role("link", name="Fix the login").click()
        expect(drawer.get_by_role("link", name="Open pull request")).to_have_attribute("href", url)
        good = state.read_text().replace('"lint": null', '"lint": "failure"')
        state.write_text(good.replace('"MERGEABLE"', '"CONFLICTING"'))
        drawer.get_by_role("button", name="Merge pull request").click()
        accept = dialog.get_by_role("button", name="Merge pull request")
        expect(dialog).to_contain_text("The pull request has merge conflicts.", timeout=20_000)
        expect(accept).to_be_disabled()
        dialog.get_by_role("button", name="Cancel").click()
        state.write_text(good)
        # A file that can be private is not deleted without a decision.
        clean, remote = dialog.get_by_label("Delete the old worktree of H-1"), dialog.get_by_label("on GitHub")
        drawer.get_by_role("button", name="Merge pull request").click()
        expect(dialog).to_contain_text("Check first: some files look private.", timeout=20_000)
        expect(clean).not_to_be_checked()
        dialog.get_by_role("button", name="Cancel").click()
        (tree / ".env").unlink()
        drawer.get_by_role("button", name="Merge pull request").click()
        expect(clean).to_be_checked(timeout=20_000)
        expect(remote).to_be_checked()
        remote.uncheck()
        expect(dialog).to_contain_text("“Add <b>one</b>” (#12) goes into main", timeout=20_000)
        expect(dialog.get_by_label("Merge method")).to_have_value("squash")
        accept.click()  # A failed check needs a decision first, so nothing is sent.
        self.assertIn('"state": "OPEN"', state.read_text())
        dialog.get_by_label("Merge with failed checks: Lint, docs").check()
        accept.click()
        expect(dialog).to_be_hidden(timeout=30_000)
        expect(page.locator("#drawer-meta")).to_contain_text("Done", timeout=20_000)
        expect(drawer).to_contain_text("Merged with failed checks: Lint, docs")
        deadline = monotonic() + 15
        while tree.exists() and monotonic() < deadline:
            sleep(.1)
        self.assertFalse(tree.exists())
        drawer.get_by_role("button", name="Clean up").click()
        expect(remote).to_be_checked(timeout=20_000)
        dialog.get_by_role("button", name="Delete selected").click()
        expect(dialog).to_be_hidden(timeout=20_000)
        expect(drawer.get_by_role("button", name="Clean up")).to_have_count(0, timeout=20_000)
        self.assertNotIn("T-2-H-1", self.run_command("git", "-C", project, "ls-remote", "origin"))

    def test_switch_boards_and_share_the_theme(self):
        other = self.project("other-app")
        self.ticket(other, "T-9", "Elsewhere")
        self.run_command(other, "assign", "T-9", "worker")
        first, second = self.serve(self.cli), self.serve(other)
        page, root = self.page, self.page.locator("html")
        page.goto(first)
        expect(root).to_have_attribute("data-theme", "dark")
        page.locator("[data-theme-toggle]").click()
        expect(root).to_have_attribute("data-theme", "light")
        expect(page.locator("#boards-count")).to_have_text("1")
        page.locator("#board-switch").click()
        page.locator("#board-menu").get_by_role("link", name="other-app").click()
        expect(page).to_have_url(second + "/#monitors")
        expect(page.locator("#board-switch .project")).to_have_text("other-app")
        expect(root).to_have_attribute("data-theme", "light")

    def test_snapshot_works_offline_and_phone_layout_fits(self):
        snapshot = self.home / "board.html"
        self.run_command(self.cli, "board", "--output", snapshot)
        self.context.set_offline(True)
        self.page.goto(snapshot.as_uri())
        expect(self.page.locator("#ticket-board .ticket-card:visible")).to_have_count(2)
        expect(self.page.locator(".mode")).to_contain_text("Snapshot")
        self.assertEqual(self.page.locator("#board-switch, #refresh-board").count(), 0)
        self.page.set_viewport_size({"width": 390, "height": 800})
        for view in ("tickets", "monitors", "performance"):
            self.page.goto(f"{snapshot.as_uri()}#{view}")
            with self.subTest(view=view):
                self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)


if __name__ == "__main__":
    os.chdir(ROOT)
    unittest.main()
