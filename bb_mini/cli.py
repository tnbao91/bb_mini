#!/usr/bin/env python3
"""Track tickets, worker attempts, verification and merge decisions in Markdown."""

import argparse
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from time import time

from bb_mini.workers.questions import ask_worker
from bb_mini.workers.monitor import monitor_command, new_runtime, read_runtime, runtime_path, worktree_setup_failed
from bb_mini.workers.telemetry import flush_recording, start_recording
from bb_mini.workers.trace import follow_recovery, recover_trace, snapshot
from bb_mini.evidence import cleanup_evidence, evidence_dir, normalize_evidence
from bb_mini.board.server import render_board, serve_board
from bb_mini.github import verify_github_pr
from bb_mini.install import init_project, update_project
from bb_mini.workers.investigation import allowed_paths
from bb_mini.worktree import (
    clean_merged_worktrees, managed_worktree_path, prepare_worktree, project_git, resolve_commit,
    verify_committed_work, verify_merge, verify_worktree,
)
from bb_mini.store import (
    HANDOFF_FILE, ROOT, RESULT_STATES, WorkflowError, atomic_write, attempt_path, load_attempts,
    load_ticket, monitor_lock, ticket_id, ticket_path, ticket_state, timestamp,
    write_lock, write_record,
)


def list_section(title, items):
    if not items:
        return ""
    return f"\n\n## {title}\n\n" + "\n".join(f"- {item}" for item in items)


def create_ticket(root, args):
    path = ticket_path(root, args.ticket)
    if path.exists():
        raise WorkflowError(f"Ticket {args.ticket} already exists.")
    dependencies = list(dict.fromkeys(args.depends_on))
    for dependency in dependencies:
        load_ticket(root, dependency)
    created_at = timestamp()
    ticket = {
        "id": args.ticket,
        "title": args.title,
        "created_at": created_at,
        "updated_at": created_at,
        "dependencies": dependencies,
        "merge": None,
    }
    if args.type:
        ticket["type"] = args.type
    if args.domain:
        ticket["domain"] = args.domain
    if args.difficulty:
        ticket["difficulty"] = args.difficulty
    body = f"# {args.title}\n\n## Description\n\n{args.description}"
    body += list_section("Acceptance Criteria", args.acceptance)
    body += list_section("Verification Plan", args.check)
    body += list_section("Allowed Files", args.allowed_file)
    body += list_section("Attachments", args.attach)
    body += list_section("Specification", [args.spec] if args.spec else [])
    write_record(path, ticket, body)
    print(f"Created {path.relative_to(root)}")


def touch_ticket(root, args):
    ticket, body = load_ticket(root, args.ticket)
    ticket["updated_at"] = timestamp()
    write_record(ticket_path(root, args.ticket), ticket, body)
    print(f"Recorded update for {args.ticket}.")


def start_attempt(root, args):
    ticket, _ = load_ticket(root, args.ticket)
    attempts = load_attempts(root, args.ticket)
    if ticket.get("merge"):
        raise WorkflowError(f"Ticket {args.ticket} is already done.")
    if attempts:
        latest = attempts[-1][0]
        if latest["result"] is None or (latest["result"] == "PASS" and not latest.get("review")):
            raise WorkflowError(f"Ticket {args.ticket} already has an active attempt or awaits review.")
    waiting = [
        dependency for dependency in ticket.get("dependencies", [])
        if not load_ticket(root, dependency)[0].get("merge")
    ]
    if waiting:
        raise WorkflowError(f"Waiting for dependencies: {', '.join(waiting)}.")
    previous = attempts[-1][0]["attempt"] if attempts else None
    sequence = previous + 1 if previous is not None else 1
    data = {
        "ticket_id": args.ticket,
        "attempt": sequence,
        "worker": args.worker,
        "provider": args.provider,
        "model": args.model,
        "effort": args.effort,
        "started_at": timestamp(),
        "finished_at": None,
        "result": None,
        "summary": None,
        "checks": [],
        "branch": args.branch,
        "reference": None,
        "blocker": None,
    }
    path = attempt_path(root, args.ticket, sequence)
    body = f"# {args.ticket} Handoff {path.stem}\n\n"
    body += f"[Read the ticket](../../tickets/{args.ticket}.md)"
    if previous is not None:
        previous_path = attempt_path(root, args.ticket, previous)
        body += f"\n\n[Read the previous handoff]({previous_path.name})"
    if args.note:
        body += f"\n\n## Assignment Notes\n\n{args.note}"
    body += list_section("Additional Attachments", args.attach)
    write_record(path, data, body)
    print(f"Started {path.relative_to(root)}", flush=True)
    return data


def active_attempt(root, identifier, sequence):
    ticket, _ = load_ticket(root, identifier)
    attempts = load_attempts(root, identifier)
    if ticket.get("merge") or not attempts:
        raise WorkflowError(f"Ticket {identifier} has no active attempt.")
    attempt, body = attempts[-1]
    if attempt["attempt"] != sequence or attempt["result"] is not None:
        raise WorkflowError(f"Attempt {sequence} is not the active attempt for {identifier}.")
    return attempt, body


RESULT_FIELDS = ("result", "summary", "check", "reference", "blocker", "branch", "evidence", "next_step")


def validate_result(args):
    if args.result in ("PASS", "FAIL") and not args.evidence:
        raise WorkflowError(f"{args.result} requires evidence; use BLOCKED if no evidence can be produced.")
    if args.result == "PASS" and (not args.check or not args.reference):
        raise WorkflowError("PASS requires a recorded check, a PR or commit reference, and evidence.")
    if args.result == "BLOCKED" and not args.blocker:
        raise WorkflowError("BLOCKED requires a description of the blocker.")
    if args.result != "BLOCKED" and args.blocker:
        raise WorkflowError("Use a blocker description with the BLOCKED result.")


def finish_attempt(root, args, *, reported_by_worker=False):
    attempt, body = active_attempt(root, args.ticket, args.attempt)
    validate_result(args)
    args.evidence = normalize_evidence(root, args.ticket, args.attempt, args.evidence)
    if attempt.get("worktree") and args.branch and args.branch != attempt["branch"]:
        raise WorkflowError(f"Attempt {args.attempt} ran on branch {attempt['branch']}.")
    attempt.update(
        finished_at=timestamp(), result=args.result, summary=args.summary,
        checks=args.check, reference=args.reference, blocker=args.blocker, evidence=args.evidence,
        branch=args.branch or attempt.get("branch"),
    )
    body += f"\n\n## Result\n\n**{args.result}**\n\n{args.summary}"
    if reported_by_worker:
        attempt["result_source"] = "worker"
        attempt["worker_head"] = args.worker_head
        body += "\n\nSubmitted by the monitored worker."
    body += list_section("Checks Run", args.check)
    body += list_section("Branch", [attempt["branch"]] if attempt["branch"] else [])
    body += list_section("PR or Commit", [args.reference] if args.reference else [])
    body += list_section("Blocker", [args.blocker] if args.blocker else [])
    body += list_section("Evidence", args.evidence)
    body += list_section("Next Step", [args.next_step] if args.next_step else [])
    path = attempt_path(root, args.ticket, args.attempt)
    with (nullcontext() if reported_by_worker else monitor_lock(root, args.ticket)):
        if args.result == "PASS" and attempt.get("worktree"):
            project, env = project_git(root)
            checkout = managed_worktree_path(root, attempt)
            head = verify_committed_work(project, checkout, attempt["branch"], env)
            if reported_by_worker and head != args.worker_head:
                raise WorkflowError("Worker HEAD changed before the passing report could be recorded.")
            attempt["worker_head"] = head
        write_record(path, attempt, body)
    print(f"Recorded {args.result} in {path.relative_to(root)}")


def worker_result_path(handoff):
    return handoff.with_suffix(".result.runtime.json")


def report_worker_result(args):
    context = os.environ.get("BB_HANDOFF_PATH")
    if not context:
        raise WorkflowError("Use bb report from a worker launched by bb run or bb monitor.")
    handoff = Path(context)
    name = HANDOFF_FILE.fullmatch(handoff.name)
    if not handoff.is_absolute() or len(handoff.parents) < 3 or name is None:
        raise WorkflowError("Invalid worker handoff context.")
    identifier = ticket_id(handoff.parent.name)
    attempt = int(name[1])
    root = handoff.parents[2]
    if handoff != attempt_path(root, identifier, attempt):
        raise WorkflowError("Invalid worker handoff context.")
    validate_result(args)
    with write_lock(root):
        active, _ = active_attempt(root, identifier, attempt)
        if active.get("worktree") and args.branch and args.branch != active["branch"]:
            raise WorkflowError(f"Attempt {attempt} runs on branch {active['branch']}.")
        try:
            runtime = read_runtime(handoff)
        except ValueError as error:
            raise WorkflowError(f"Invalid monitor record for {identifier} attempt {attempt}.") from error
        if not runtime or runtime.get("phase") not in ("starting", "running"):
            raise WorkflowError(f"The monitor for {identifier} attempt {attempt} is no longer running.")
        args.evidence = normalize_evidence(root, identifier, attempt, args.evidence)
        payload = {key: getattr(args, key) for key in RESULT_FIELDS}
        atomic_write(worker_result_path(handoff), json.dumps(payload) + "\n", mode=0o600)
    print(f"Submitted {args.result} for {identifier} H-{attempt}. The monitor records it after exit.")


def apply_worker_result(root, ticket, attempt, handoff, *, worker_head):
    path = worker_result_path(handoff)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    if not isinstance(payload, dict) or set(payload) != set(RESULT_FIELDS):
        raise WorkflowError("Invalid worker result. Review the staged report and use bb result to record the outcome.")
    if payload["result"] not in ("PASS", "FAIL", "BLOCKED") or not (
        isinstance(payload["summary"], str) and payload["summary"].strip()
    ):
        raise WorkflowError("Invalid worker verdict or summary.")
    for key in ("reference", "blocker", "branch", "next_step"):
        if payload[key] is not None and not (isinstance(payload[key], str) and payload[key].strip()):
            raise WorkflowError(f"Invalid worker result field {key}.")
    for key in ("check", "evidence"):
        if not isinstance(payload[key], list) or not all(isinstance(text, str) and text.strip() for text in payload[key]):
            raise WorkflowError(f"Invalid worker result field {key}.")
    result = argparse.Namespace(ticket=ticket, attempt=attempt, worker_head=worker_head, **payload)
    finish_attempt(root, result, reported_by_worker=True)


def request_changes(root, args):
    ticket, _ = load_ticket(root, args.ticket)
    attempts = load_attempts(root, args.ticket)
    if ticket.get("merge") or not attempts:
        raise WorkflowError(f"Ticket {args.ticket} is not awaiting review.")
    attempt, body = attempts[-1]
    if attempt["attempt"] != args.attempt or attempt["result"] != "PASS" or attempt.get("review"):
        raise WorkflowError(f"Attempt {args.attempt} is not awaiting review for {args.ticket}.")
    attempt["review"] = {"decision": "changes_requested", "notes": args.notes, "recorded_at": timestamp()}
    body += f"\n\n## Review — Changes Requested\n\n{args.notes}"
    path = attempt_path(root, args.ticket, args.attempt)
    write_record(path, attempt, body)
    print(f"Recorded review feedback in {path.relative_to(root)}")


def mark_done(root, args):
    path = ticket_path(root, args.ticket)
    with monitor_lock(root, args.ticket):
        with write_lock(root):
            ticket, body = load_ticket(root, args.ticket)
            attempts = load_attempts(root, args.ticket)
        merge = ticket.get("merge")
        managed = [attempt for attempt in attempts if attempt[0].get("worktree")]
        if merge:
            if args.attempt is not None and merge["attempt"] != args.attempt:
                raise WorkflowError("The merged handoff has changed.")
            if merge.get("cleanup") not in ("pending", "blocked", "complete"):
                raise WorkflowError(f"Ticket {args.ticket} is already done.")
            project, env = project_git(root)
            if resolve_commit(project, env, args.merge_ref) != merge["commit"]:
                raise WorkflowError("Use the recorded merge commit to retry cleanup.")
            if merge["cleanup"] == "complete":
                print(f"Ticket {args.ticket} is done and cleanup is complete.")
                return
        else:
            tickets = {identifier: load_ticket(root, identifier)[0] for identifier in ticket.get("dependencies", [])}
            if ticket_state(ticket, attempts, tickets) != "In Review":
                raise WorkflowError(f"Ticket {args.ticket} needs a passing attempt before it can be marked done.")
            latest = attempts[-1][0]
            if args.attempt is not None and latest["attempt"] != args.attempt:
                raise WorkflowError("The reviewed handoff has changed.")
            merge = {"reference": args.merge_ref, "attempt": latest["attempt"], "recorded_at": timestamp()}
            if managed:
                if not latest.get("worktree"):
                    raise WorkflowError("The passing handoff must identify the worker checkout to verify this merge.")
                project, env = project_git(root)
                checkout = managed_worktree_path(root, latest)
                if checkout.exists():
                    verify_committed_work(project, checkout, latest["branch"], env)
                reviewed_head = latest.get("worker_head") or resolve_commit(
                    project, env, f"refs/heads/{latest['branch']}",
                )
                commit = verify_merge(project, env, latest, args.merge_ref)
                github = verify_github_pr(project, env, latest, reviewed_head, commit)
                merge.update(commit=commit, worker_head=reviewed_head, cleanup="pending")
                if github:
                    merge["github"] = github
            with write_lock(root):
                if load_ticket(root, args.ticket) != (ticket, body) or load_attempts(root, args.ticket) != attempts:
                    raise WorkflowError("The reviewed ticket changed during merge verification. Try again.")
                ticket["merge"] = merge
                body += f"\n\n## Merge\n\n{args.merge_ref}"
                write_record(path, ticket, body)
            print(f"Marked {args.ticket} done.", flush=True)
        if managed:
            try:
                clean_merged_worktrees(root, project, env, managed, merge["commit"], merge["worker_head"])
                with write_lock(root):
                    cleanup_evidence(root, load_attempts(root, args.ticket))
            except (OSError, WorkflowError) as error:
                merge.update(cleanup="blocked", cleanup_error=str(error))
                with write_lock(root):
                    write_record(path, ticket, body)
                raise WorkflowError(f"Merge recorded. Cleanup blocked: {error}") from error
            merge["cleanup"] = "complete"
            merge.pop("cleanup_error", None)
            with write_lock(root):
                write_record(path, ticket, body)
            print(f"Cleaned worker branches and worktrees for {args.ticket}.")


def monitor_attempt(root, args, *, assign=False):
    if not args.argv or not args.argv[0] or args.argv[0].startswith("-"):
        raise WorkflowError("Provide a headless worker command after --.")
    recorder = None

    def save(state):
        if recorder is not None:
            flush_recording(recorder, state)
        atomic_write(runtime, json.dumps(state, indent=2) + "\n")

    with monitor_lock(root, args.ticket) as lock_fd:
        with write_lock(root):
            if assign:
                latest = start_attempt(root, args)
            else:
                latest, _ = active_attempt(root, args.ticket, args.attempt)
            attempt = latest["attempt"]
            handoff = attempt_path(root, args.ticket, attempt)
            runtime = runtime_path(handoff)
            try:
                existing_runtime = read_runtime(handoff)
            except ValueError as error:
                raise WorkflowError(f"Invalid monitor record for {args.ticket} attempt {attempt}.") from error
            if existing_runtime is not None and not worktree_setup_failed(existing_runtime):
                raise WorkflowError(f"Attempt {attempt} already has a monitor record. Use a new attempt to rerun.")
            state = new_runtime()
            try:
                project, worktree, branch, worker_env, base_ref = prepare_worktree(root, latest, args.base_commit)
                evidence_path = evidence_dir(root, args.ticket, attempt, create=True)
            except (OSError, WorkflowError) as error:
                state.update(phase="launch_failed", finished_at=time(), worktree_error=str(error))
                save(state)
                raise
            latest, body = active_attempt(root, args.ticket, attempt)
            trace_base = resolve_commit(worktree, worker_env, "HEAD")
            _, ticket_body = load_ticket(root, args.ticket)
            latest.update(branch=branch, worktree=worktree.relative_to(root).as_posix(), base_ref=base_ref,
                          allowed_files_at_launch=allowed_paths(ticket_body))
            write_record(handoff, latest, body)
            save(state)
        recorder = start_recording(root, latest, args.argv, state, workspace=worktree)
        if recorder is not None and recorder.trace_error:
            state["telemetry_error"] = True
        env = {
            **worker_env, "BB_CLI_PATH": str(ROOT / "bb"), "BB_GUIDE_PATH": str(ROOT / "AI.md"),
            "BB_TICKET_PATH": str(ticket_path(root, args.ticket)), "BB_HANDOFF_PATH": str(handoff),
            "BB_WORKTREE_PATH": str(worktree), "BB_WORKER_BRANCH": branch,
            "BB_EVIDENCE_DIR": str(evidence_path),
        }
        try:
            status = monitor_command(
                args.argv, state, save, lock_fd=lock_fd, recorder=recorder, env=env, handoff=handoff, cwd=worktree,
            )
            try:
                verify_worktree(project, worktree, branch, worker_env)
                worker_head = resolve_commit(worktree, worker_env, "HEAD")
            except (OSError, WorkflowError) as error:
                state.update(phase="failed", worktree_error=str(error))
                save(state)
                raise
            try:
                with write_lock(root):
                    apply_worker_result(root, args.ticket, attempt, handoff, worker_head=worker_head)
            except (OSError, ValueError, WorkflowError) as error:
                state["result_error"] = str(error)
                save(state)
                print(f"Worker result not applied: {error}. Review {worker_result_path(handoff)}.", file=sys.stderr)
                return status or 1
            return status
        finally:
            if recorder is not None:
                if recorder.trace is not None:
                    try:
                        snapshot(recorder.trace, worktree, worker_env, trace_base)
                    except (OSError, ValueError, TypeError) as error:
                        state["telemetry_error"] = True
                        print(f"Worker trace evidence unavailable: {error}", file=sys.stderr)
                    finally:
                        if recorder.trace_error:
                            state["telemetry_error"] = True
                        try:
                            recorder.trace.close(state)
                        except OSError as error:
                            state["telemetry_error"] = True
                            print(f"Worker trace could not close: {error}", file=sys.stderr)
                    save(state)
                recorder.connection.close()


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("Use non-empty text.")
    return value.strip()


def port_number(value):
    try:
        port = int(value)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("Use a port number from 0 to 65535.")
    return port


def utc_date(value):
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use a date in YYYY-MM-DD format.") from error


def assignment_options(command):
    for option in ("provider", "model", "effort", "branch", "note"):
        command.add_argument(f"--{option}", type=nonempty)
    command.add_argument("--attach", action="append", default=[], type=nonempty)


def result_options(command):
    command.add_argument("--summary", required=True, type=nonempty)
    for option in ("branch", "reference", "blocker", "next-step"):
        command.add_argument(f"--{option}", type=nonempty)
    command.add_argument("--check", action="append", default=[], type=nonempty)
    command.add_argument("--evidence", action="append", default=[], type=nonempty)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Directory containing ticket and handoff files.")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="Install a clean workflow into an existing project.")
    init.add_argument("project", type=Path, nargs="?", default=Path.cwd())

    update = commands.add_parser("update", help="Update an installed workflow from this checkout.")
    update.add_argument("project", type=Path, nargs="?", default=Path.cwd())

    new = commands.add_parser("new", help="Create a ticket.")
    new.add_argument("ticket", help="Ticket ID such as T-1 or T-1000.")
    new.add_argument("--title", required=True, type=nonempty)
    new.add_argument("--description", required=True, type=nonempty)
    new.add_argument("--acceptance", action="append", required=True, type=nonempty)
    new.add_argument("--check", action="append", default=[], type=nonempty)
    new.add_argument("--depends-on", action="append", default=[])
    new.add_argument("--allowed-file", action="append", default=[], type=nonempty)
    new.add_argument("--attach", action="append", default=[], type=nonempty)
    new.add_argument("--spec", type=nonempty)
    new.add_argument("--type", type=nonempty, help="Ticket type for worker comparisons, such as bug or feature.")
    new.add_argument("--domain", type=lambda value: nonempty(value).casefold(),
                     choices=("frontend", "backend", "full-stack", "infrastructure", "data", "general"),
                     help="Primary work domain for Performance comparisons.")
    new.add_argument("--difficulty", type=lambda value: nonempty(value).casefold(),
                     choices=("easy", "medium", "hard"), help="Difficulty assigned before work starts.")

    touch = commands.add_parser("touch", help="Record a manual ticket content update.")
    touch.add_argument("ticket")

    start = commands.add_parser("start", help="Record an assignment and create its handoff.")
    start.add_argument("ticket")
    start.add_argument("--worker", required=True, type=nonempty)
    assignment_options(start)

    run = commands.add_parser(
        "run", help="Assign a ticket and run its worker with monitoring.",
        usage="%(prog)s [assignment options] TICKET WORKER -- COMMAND [ARGS ...]",
    )
    assignment_options(run)
    run.add_argument("--base-commit", type=nonempty, help="Start from this commit or require it on a selected branch.")
    run.add_argument("ticket")
    run.add_argument("worker", type=nonempty)
    run.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- COMMAND")

    monitor = commands.add_parser("monitor", help="Run and monitor one headless worker command.")
    monitor.add_argument("--base-commit", type=nonempty, help="Start from this commit or require it on the assigned branch.")
    monitor.add_argument("ticket")
    monitor.add_argument("attempt", type=int)
    monitor.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- COMMAND")
    recovery = commands.add_parser("recover-trace", help="Recover available output from an offline monitor without restarting a worker.")
    recovery.add_argument("ticket")
    recovery.add_argument("attempt", type=int)
    recovery.add_argument("--follow", action="store_true", help="Continue reading saved output until the worker is no longer observed.")

    evidence = commands.add_parser("evidence-dir", help="Create or locate the managed evidence directory for an attempt.")
    evidence.add_argument("ticket")
    evidence.add_argument("attempt", type=int)

    finish = commands.add_parser("finish", help="Record the result of a worker attempt.")
    finish.add_argument("ticket")
    finish.add_argument("--attempt", type=int, required=True)
    finish.add_argument("--result", choices=RESULT_STATES, required=True)
    result_options(finish)

    ask = commands.add_parser("ask", help="Ask the user a question and wait for the answer on the Board.")
    ask.add_argument("question", type=nonempty)

    report = commands.add_parser("report", help="Submit the current monitored worker's result for review.")
    report.add_argument("result", choices=RESULT_STATES)
    result_options(report)

    review = commands.add_parser("request-changes", help="Record review feedback and reopen the ticket for work.")
    review.add_argument("ticket")
    review.add_argument("--attempt", type=int, required=True)
    review.add_argument("--notes", required=True, type=nonempty)

    done = commands.add_parser("done", help="Record that a reviewed ticket has been merged.")
    done.add_argument("ticket")
    done.add_argument("--merge-ref", required=True, type=nonempty)
    done.add_argument("--attempt", type=int, help="Require the exact reviewed handoff.")

    board = commands.add_parser("board", help="Export a standalone HTML board.")
    board.add_argument("--output", type=Path, help="Destination. Defaults to board.html under the workflow root.")
    serve = commands.add_parser("serve", help="Serve the board on localhost.")
    serve.add_argument("--port", type=port_number, default=8765)

    performance = commands.add_parser("performance", help="Report ticket-level model performance and a conservative recommendation as JSON.")
    performance.add_argument("--type", dest="task_type", type=lambda value: nonempty(value).casefold())
    performance.add_argument("--domain", type=lambda value: nonempty(value).casefold(),
                             choices=("frontend", "backend", "full-stack", "infrastructure", "data", "general"))
    performance.add_argument("--difficulty", type=lambda value: nonempty(value).casefold(), choices=("easy", "medium", "hard"))
    performance.add_argument("--cost-basis", choices=("reported", "estimated"), default="estimated")
    performance.add_argument("--since", type=utc_date, help="First monitored attempt on or after this UTC date.")
    performance.add_argument("--until", type=utc_date, help="First monitored attempt on or before this UTC date.")
    performance.add_argument("--all-time", action="store_true", help="Use all historical data rather than the default recent window.")
    performance.add_argument("--details", action="store_true", help="Include per-ticket evidence in JSON output.")

    args = parser.parse_args()
    root = args.root.resolve()
    actions = {
        "new": create_ticket, "touch": touch_ticket, "start": start_attempt, "finish": finish_attempt,
        "request-changes": request_changes,
    }
    try:
        if args.command in actions:
            ticket_id(args.ticket)
            with write_lock(root):
                actions[args.command](root, args)
        elif args.command == "done":
            ticket_id(args.ticket)
            mark_done(root, args)
        elif args.command == "init":
            init_project(args.project)
        elif args.command == "update":
            update_project(args.project)
        elif args.command == "ask":
            print(ask_worker(args.question), flush=True)
        elif args.command == "report":
            report_worker_result(args)
        elif args.command in ("monitor", "run"):
            ticket_id(args.ticket)
            return monitor_attempt(root, args, assign=args.command == "run")
        elif args.command == "recover-trace":
            ticket_id(args.ticket)
            result = recover_trace(root, args.ticket, args.attempt)
            print(f"Recovered {len(result['events'])} events through byte {result['recovered_to']} of {result['source_size']}; worker status unknown.")
            if args.follow:
                follow_recovery(root, args.ticket, args.attempt)
        elif args.command == "evidence-dir":
            ticket_id(args.ticket)
            if load_ticket(root, args.ticket)[0].get("merge"):
                raise WorkflowError("The ticket is already done; its temporary evidence directory cannot be reopened.")
            if not any(handoff["attempt"] == args.attempt for handoff, _ in load_attempts(root, args.ticket)):
                raise WorkflowError("The requested handoff does not exist.")
            print(evidence_dir(root, args.ticket, args.attempt, create=True))
        elif args.command == "board":
            path = args.output or root / "board.html"
            atomic_write(path, render_board(root))
            print(f"Board written to {path}")
        elif args.command == "performance":
            from bb_mini.performance import load_policy, read_metrics, recommendation
            if args.all_time and args.since:
                raise WorkflowError("Use either --all-time or --since, not both.")
            start = args.since
            if not start and not args.all_time:
                start = datetime.now(timezone.utc).date() - timedelta(days=load_policy(root)["recent_days"] - 1)
            if start and args.until and start > args.until:
                raise WorkflowError("The start date must not be after the end date.")
            metrics = read_metrics(root, since=start, until=args.until)
            try:
                catalog = json.loads((root / "provider_models.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                catalog = {}
            decision = recommendation(metrics, catalog, args.task_type, args.domain, args.difficulty, args.cost_basis + "_cost")
            metrics["groups"] = [group for group in metrics["groups"] if all(
                not requested or group[field] == requested for field, requested in
                (("type", args.task_type), ("domain", args.domain), ("difficulty", args.difficulty)))]
            if not args.details:
                metrics.pop("mixed_tickets", None)
                for group in metrics["groups"]:
                    group.pop("tickets", None)
                for group in decision.get("candidates", []):
                    group.pop("tickets", None)
                if isinstance(decision.get("selection"), dict):
                    decision["selection"].pop("tickets", None)
            print(json.dumps({"metrics": metrics, "recommendation": decision}, ensure_ascii=False, indent=2))
        else:
            serve_board(root, args.port)
    except (OSError, WorkflowError, KeyError, TypeError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
