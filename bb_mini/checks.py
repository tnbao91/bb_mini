"""Run a worker's checks and decide whether a passing verdict is backed by them."""

import json
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from time import monotonic, time
from uuid import uuid4

from bb_mini.evidence import PREFIX, evidence_dir
from bb_mini.store import WorkflowError, atomic_write, load_attempts, write_lock
from bb_mini.workers.monitor import monitor_active, read_runtime
from bb_mini.workers.questions import worker_context
from bb_mini.workers.trace import redact_text
from bb_mini.worktree import git, managed_worktree_path, project_git

LOG_HEAD, LOG_TAIL = 1_000_000, 4_000_000
PICTURES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".webm")
SKIPS = {"checks": "No check was run", "before-fix": "The bug was not shown before the fix", "screenshot": "No screenshot"}
SLOW_SECONDS = 60  # After a failure that took this long, the worker first runs only what failed.
OLD_RUNS, OLD_LOGS = 20, 3  # Earlier runs of a check, and the logs of its earlier failures, that bb_mini keeps.
CANNOT_SHOW = 'If you cannot show the bug, for example because it occurs only sometimes, report with --skip before-fix "WHY".'
NOT_RUN = (126, 127, 130)  # Not executable, not found, or interrupted: a failure like this shows nothing about a bug.


def checks_path(handoff):
    return handoff.with_suffix(".checks.runtime.json")


def read_checks(handoff):
    """The latest run of each named check, in the order the names first appeared."""
    try:
        value = json.loads(checks_path(handoff).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except ValueError as error:
        raise WorkflowError("Invalid worker checks record.") from error
    if not isinstance(value, list) or not all(isinstance(item, dict) and isinstance(item.get("name"), str) for item in value):
        raise WorkflowError("Invalid worker checks record.")
    return value


def content_tree(worktree, env):
    """The Git tree of the checkout as it is now, committed or not, so a check stays valid when that content is committed."""
    index = Path(git(worktree, env, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.strip())
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / "index"
        if index.exists():
            shutil.copy2(index, copy)  # Git compares the index time with file times to notice quick edits.
        scratch = {**env, "GIT_INDEX_FILE": str(copy)}
        git(worktree, scratch, "add", "--all")
        return git(worktree, scratch, "write-tree").stdout.strip()


def acceptance_criteria(body):
    section = re.search(r"^## Acceptance Criteria[ \t]*\n(.*?)(?=^#{1,2} |\Z)", body, re.MULTILINE | re.DOTALL)
    return [" ".join(item.split()) for item in re.findall(r"^[-*][ \t]+(.+(?:\n[ \t]+\S.*)*)", section[1], re.MULTILINE)] if section else []


def trim_log(path):
    size = path.stat().st_size
    if size <= LOG_HEAD + LOG_TAIL:
        return
    with path.open("rb") as log:
        head = log.read(LOG_HEAD)
        log.seek(size - LOG_TAIL)
        tail = log.read()
    path.write_bytes(head + f"\n[bb_mini left out {size - LOG_HEAD - LOG_TAIL} bytes here]\n".encode() + tail)


def failed(run):
    """Whether a check ran and found a failure. A command that did not run or did not end says nothing about the code."""
    return type(run.get("exit_code")) is int and run["exit_code"] not in (0, *NOT_RUN)


def unstable(check):
    """Whether a check failed and later passed, although the code was the same."""
    broken = set()
    for run in [*(check.get("history") or []), check]:
        if failed(run):
            broken.add(run.get("tree"))
        elif run.get("exit_code") == 0 and run.get("tree") in broken - {None}:
            return not check.get("before_fix")
    return False


def check_logs(check):
    return [run["log"] for run in [check, *(check.get("history") or [])] if run.get("log")]


def check_warnings(checks):
    """What the reviewer must know about checks that passed in the end."""
    warnings = [f"{check_line({**check, 'seconds': None})}." for check in not_shown(checks)]
    for check in checks:
        if unstable(check):
            warnings.append(f"{check['name']}: failed, then passed on the same code. The test can be unstable.")
        warnings += [f"{check['name']}: run again without a separate check of the failure. {run['anyway']}"
                     for run in [*(check.get("history") or []), check] if run.get("anyway")]
    return warnings


def run_failed_part(name):
    return f'bb check --for {shlex.quote(name)} "NAME" -- COMMAND'


def refuse_early_repeat(checks, name, command, tree):
    """A slow check that failed runs again only after a check of the failure passed on the code as it is now."""
    slow = next((item for item in checks if not item.get("before_fix") and not item.get("for") and (item["name"] == name or item["command"] == command)
                 and failed(item) and (item.get("seconds") or 0) >= SLOW_SECONDS), None)
    if slow and not any(item.get("for") == slow["name"] and check_passed(item) and item.get("tree") == tree
                        and item["started_at"] > slow["started_at"] for item in checks):
        raise WorkflowError(f"{slow['name']} failed after {slow['seconds']:.0f} seconds. Do not run all of it again yet. Correct the failure, "
                            f"then run only what failed: {run_failed_part(slow['name'])}. After that passes on the code as it is now, run {slow['name']} again. "
                            'If you cannot run the failure separately, add --anyway "WHY".')


def keep_run(directory, previous):
    """Move the last run of a check into its history. The output of a failure stays, because the next run replaces the log."""
    history = previous.pop("history", [])
    run = {key: previous[key] for key in ("exit_code", "seconds", "tree", "command", "anyway") if previous.get(key) is not None}
    if failed(run) and not previous.get("before_fix") and (directory / previous["log"]).is_file():
        log = Path(previous["log"])
        run["log"] = f"{log.stem}-run-{previous.get('runs', 1)}{log.suffix}"
        (directory / log).replace(directory / run["log"])
    history = [*history, run]
    for old in [run for run in history if run.get("log")][:-OLD_LOGS]:
        (directory / old.pop("log")).unlink(missing_ok=True)
    return history[-OLD_RUNS:]


def run_check(name, command, *, before_fix=False, part_of=None, anyway=None):
    """Run a command in the worker's checkout and record what happened. Return the exit code for the worker."""
    if not 3 <= len(name) <= 120 or not name.isprintable():
        raise WorkflowError("Name the check in one line of 3 to 120 characters.")
    if not command:
        raise WorkflowError('Add the command after --, as in: bb check "Unit tests" -- npm test')
    if before_fix and part_of:
        raise WorkflowError("Use --before-fix or --for, not both.")
    root, identifier, sequence, handoff = worker_context()
    attempt = next((item for item, _ in load_attempts(root, identifier) if item["attempt"] == sequence), None)
    if attempt is None or attempt["result"] is not None or not attempt.get("worktree") or not monitor_active(read_runtime(handoff)):
        raise WorkflowError("The worker attempt or monitor is no longer active.")
    _, env = project_git(root)
    worktree = managed_worktree_path(root, attempt)
    if not Path.cwd().resolve().is_relative_to(worktree.resolve()):
        raise WorkflowError(f"Run checks inside the worker's checkout: {worktree}")
    entry = {"id": uuid4().hex, "name": name, "command": redact_text(" ".join(command)), "before_fix": before_fix,
             "tree": content_tree(worktree, env), "started_at": time(), "exit_code": None, "seconds": None, **({"for": part_of} if part_of else {})}
    directory = evidence_dir(root, identifier, sequence, create=True)
    with write_lock(root):
        checks = read_checks(handoff)
        if part_of:
            whole = next((item for item in checks if item["name"] == part_of and not item.get("before_fix") and not item.get("for")), None)
            if not whole or not failed(whole):
                raise WorkflowError(f"--for names a check whose last run failed, and {part_of} is not one. Run this check without --for.")
            if whole["command"] == entry["command"]:
                raise WorkflowError(f"This command is all of {part_of}. With --for, run only what failed.")
        elif not before_fix:
            try:
                refuse_early_repeat(checks, name, entry["command"], entry["tree"])
            except WorkflowError:
                if not anyway:
                    raise
                entry["anyway"] = " ".join(redact_text(anyway).split())
        position = next((index for index, item in enumerate(checks)
                         if (item["name"], bool(item.get("before_fix")), item.get("for")) == (name, before_fix, part_of)), len(checks))
        previous = checks[position] if position < len(checks) else {}
        entry.update(log=previous.get("log") or f"check-{position + 1}.log", runs=previous.get("runs", 0) + 1)
        if previous:
            entry["history"] = keep_run(directory, previous)
        checks[position:position + 1] = [entry]
        save_checks(handoff, checks)
    log_path = directory / entry["log"]
    started = monotonic()

    def interrupt(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    with log_path.open("w", encoding="utf-8", errors="replace") as log:
        log.write(f"$ {entry['command']}\n")
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, errors="replace", bufsize=1)
        except OSError as error:
            code = 127
            log.write(f"{error}\n")
            print(error, file=sys.stderr)
        else:
            with process:
                try:
                    for line in process.stdout:
                        log.write(redact_text(line))
                        sys.stdout.write(line)
                        sys.stdout.flush()
                    code = process.wait()
                except KeyboardInterrupt:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    code = 130
        seconds = monotonic() - started
        log.write(f"[exit {code} after {seconds:.1f} seconds]\n")
    trim_log(log_path)
    with write_lock(root):
        checks = read_checks(handoff)
        for item in checks:
            if item.get("id") == entry["id"]:
                item.update(exit_code=code, seconds=round(seconds, 1))
        save_checks(handoff, checks)
    if before_fix:
        shown = check_passed({"before_fix": True, "exit_code": code})
        outcome = ("failed before the fix, as it should" if shown else "passed, so it does not show the bug" if code == 0
                   else f"the command did not run (exit code {code}), so it does not show the bug")
        print(f"[bb] {name}: {outcome}{'' if shown else f'. {CANNOT_SHOW}'}", flush=True)
        return 0 if shown else 1
    print(f"[bb] {name}: {'passed' if code == 0 else f'failed with exit code {code}'}", flush=True)
    if part_of and code == 0:
        print(f"[bb] If {part_of} had other failures, run those in the same way. Then run {part_of} again.", flush=True)
    elif not part_of and failed({"exit_code": code}) and seconds >= SLOW_SECONDS:
        print(f"[bb] Correct the failure. Then run only what failed: {run_failed_part(name)}. After that passes, run {name} again.", flush=True)
    return code if 0 <= code < 256 else 1


def save_checks(handoff, checks):
    atomic_write(checks_path(handoff), json.dumps(checks, ensure_ascii=False) + "\n", mode=0o600)


def check_passed(check):
    code = check.get("exit_code")
    return type(code) is int and (code != 0 and code not in NOT_RUN if check.get("before_fix") else code == 0)


def check_line(check):
    code = check.get("exit_code")
    if code is None:
        outcome = "did not finish"
    elif check.get("before_fix"):
        outcome = ("failed before the fix, as expected" if check_passed(check) else "passed before the fix, so it does not show the bug"
                   if code == 0 else f"did not run before the fix (exit code {code})")
    else:
        outcome = "passed" if code == 0 else f"failed with exit code {code}"
    seconds = check.get("seconds")
    return f"{check['name']}: {outcome}{f' in {seconds:g} s' if seconds is not None else ''}"


def parse_proofs(pairs, criteria):
    proofs = {}
    for number, text in pairs:
        if not number.isdecimal() or not 1 <= int(number) <= max(len(criteria), 1):
            raise WorkflowError(f"Unknown criterion {number}. The ticket has {len(criteria)}.")
        if not text.strip():
            raise WorkflowError(f"Say what proves criterion {number}.")
        proofs[int(number)] = text.strip()
    return proofs


def parse_skips(pairs):
    skips = {}
    for kind, reason in pairs:
        if kind not in SKIPS or not reason.strip():
            raise WorkflowError(f"Use --skip with {', '.join(SKIPS)}, followed by the reason.")
        skips[kind] = reason.strip()
    return skips


def required_proof(ticket):
    """What this kind of ticket must show besides passing checks."""
    return ({"before-fix"} if str(ticket.get("type")).casefold() == "bug" else set()) | (
        {"screenshot"} if ticket.get("domain") in ("frontend", "full-stack") else set())


def not_shown(checks):
    """The checks that had to fail before the fix, but did not."""
    return [check for check in checks if check.get("before_fix") and not check_passed(check)]


def missing_proof(ticket, checks, evidence):
    """The kinds of proof in SKIPS that this ticket needs and the worker did not give."""
    missing = required_proof(ticket)
    if not_shown(checks):
        missing.add("before-fix")
    elif any(check.get("before_fix") for check in checks):
        missing.discard("before-fix")
    if any(entry.casefold().endswith(PICTURES) for entry in evidence):
        missing.discard("screenshot")
    return missing | (set() if any(not check.get("before_fix") for check in checks) else {"checks"})


def passing_problems(checks, criteria, proofs, evidence, tree, *, missing):
    """Everything that keeps a passing verdict from being accepted, so the worker can fix it in one round."""
    problems = []
    advice = {
        "checks": 'No check was run. Run the tests with: bb check "Unit tests" -- COMMAND.',
        "before-fix": 'This is a bug ticket, but no test failed before the fix. On the code without the fix, run: '
                      'bb check --before-fix "Regression test" -- COMMAND. Then run it on the fixed code under the same name.',
        "screenshot": "This ticket changes the interface, but the evidence has no screenshot or recording of it.",
    }
    problems += [f'{text} If that is impossible, add --skip {kind} "WHY".' for kind, text in advice.items()
                 if kind in missing and not (kind == "before-fix" and not_shown(checks))]
    # The whole check includes its parts. If it passed on the committed code, an old run of a part does not matter.
    parts, checks = [check for check in checks if check.get("for")], [check for check in checks if not check.get("for")]
    after = {check["name"] for check in checks if not check.get("before_fix")}
    problems += [f"{check['name']}: failed before the fix, but was not run after it. Run it again without --before-fix."
                 for check in checks if check.get("before_fix") and check_passed(check) and check["name"] not in after]
    if "before-fix" in missing:
        problems += [f"{check_line(check)}. Change the test until it shows the bug, and run it again with --before-fix on the code without the fix, "
                     f"under the same name. {CANNOT_SHOW}" for check in not_shown(checks)]
    for check in checks:
        if not check.get("before_fix") and not check_passed(check):
            problems.append(f"{check_line(check)}. Fix the cause and run this check again under the same name.")
        elif not check.get("before_fix") and check.get("tree") != tree:
            problems.append(f"{check['name']}: the code changed after this check. Run it again.")
    names = [check["name"] for check in checks if check_passed(check)]
    names += [check["name"] for check in parts if check_passed(check) and check.get("tree") == tree]
    names += [Path(entry.removeprefix(PREFIX)).name if entry.startswith(PREFIX) else entry for entry in evidence]
    for number, criterion in enumerate(criteria, 1):
        proof = proofs.get(number)
        if proof is None:
            problems.append(f'Criterion {number} has no proof: "{criterion}". Add --criterion {number} "CHECK OR EVIDENCE NAME: what it shows".')
        elif not any(name.casefold() in proof.casefold() for name in names):
            problems.append(f"The proof of criterion {number} must name a passing check or a submitted evidence file"
                            + (f": {', '.join(names)}." if names else "."))
    return problems


def head_tree(worktree, env):
    return git(worktree, env, "rev-parse", "--verify", "HEAD^{tree}").stdout.strip()
