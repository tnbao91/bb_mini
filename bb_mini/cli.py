"""Track tickets, worker attempts, verification and merge decisions in Markdown."""

import argparse
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Thread
from time import time

from bb_mini import __version__, models
from bb_mini.performance import load_policy, read_metrics, recommendation
from bb_mini.prune import prune_logs
from bb_mini.workers.questions import ask_worker
from bb_mini.workers.monitor import monitor_command, new_runtime, read_runtime, runtime_path, worktree_setup_failed
from bb_mini.workers.audit import audit_summary, collect, load_audit, report_text, save_audit
from bb_mini.workers.telemetry import PROVIDERS, flush_recording, load_telemetry, record_audit, start_recording
from bb_mini.workers.trace import follow_recovery, recover_trace, snapshot
from bb_mini.evidence import cleanup_evidence, evidence_dir, normalize_evidence
from bb_mini.board.server import render_board, serve_board, stop_board
from bb_mini.checks import (
    SKIPS, acceptance_criteria, check_line, check_logs, check_warnings, head_tree, missing_proof, parse_proofs, parse_skips, passing_problems, read_checks, run_check,
)
from bb_mini.github import verify_github_pr
from bb_mini.install import init_project, update_project
from bb_mini.blockers import needed_tickets, record_merges, refuse_loop
from bb_mini.start import clean_earlier_worktrees, folder_size, made_no_commits, refresh, resolve_start, undeclared_tickets
from bb_mini.workers.investigation import allowed_paths
from bb_mini.worktree import (
    IgnoredFilesRemain,     clean_merged_worktrees, managed_worktree_path, prepare_worktree, project_git, resolve_commit,
    verify_committed_work, verify_merge, verify_worktree,
)
from bb_mini.store import (
    HANDOFF_FILE, ROOT, RESULT_STATES, WorkflowError, atomic_write, attempt_path, load_attempts,
    load_ticket, monitor_lock, pending_start, ticket_id, ticket_path, ticket_paths, ticket_state, timestamp,
    write_lock, write_record,
)


HELP = """\
Usage: bb COMMAND [OPTIONS]

Tickets and workers
  new TICKET [OPTIONS]                    Create a ticket.
  touch TICKET                            Record a Markdown edit.
  assign TICKET WORKER [OPTIONS]          Create a worker handoff.
  run [OPTIONS] TICKET WORKER -- COMMAND  Assign and launch with monitoring.
  monitor TICKET ATTEMPT -- COMMAND       Launch a previously assigned worker.
  ask QUESTION [--option TEXT ...]        Ask the user from a monitored worker.
  check NAME -- COMMAND                   Run and record a check from a monitored worker.
  report RESULT [OPTIONS]                 Submit the current worker's verdict.
  evidence-dir TICKET ATTEMPT             Locate temporary evidence for an attempt.
  result TICKET ATTEMPT RESULT [OPTIONS]  Record a verdict manually.
  request-changes TICKET [OPTIONS]        Return a passing handoff for changes.
  done TICKET --merge-ref REF             Record a reviewed merge, or --no-merge without commits.
  cancel TICKET --reason TEXT             Close a ticket that is no longer needed, or --undo.
  audit TICKET [ATTEMPT] [--json]         Show what a worker CLI did, with evidence.
  prune [TICKET] [OPTIONS]                Remove old raw worker logs of done tickets.

Board and model data
  serve [--port PORT] [--stop]            Open or stop the local Board server.
  board [--output PATH]                   Export an offline Board snapshot.
  recover-trace TICKET ATTEMPT            Recover available output without restarting.
  performance [OPTIONS]                   Compare model configurations by ticket.
  models [OPTIONS]                        Sync the CLI model catalog.

Installation
  init [PROJECT]                          Install bb_mini from this checkout.
  update [PROJECT]                        Update an existing installation.

Run bb COMMAND --help for options.
"""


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
    if args.starts_from:
        load_ticket(root, args.starts_from)
    created_at = timestamp()
    ticket = {
        "id": args.ticket,
        "title": args.title,
        "created_at": created_at,
        "updated_at": created_at,
        "dependencies": dependencies,
        "merge": None,
    }
    if args.starts_from:
        ticket["starts_from"] = args.starts_from
    refuse_loop(root, ticket)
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
    for name in undeclared_tickets(root, ticket, body):
        print(f"The description names {name}, but the ticket does not declare it. If it needs {name}'s code after {name} passes, run: "
              f"bb touch {args.ticket} --starts-from {name}. If it must start before that, run it with --start-from {name}.", file=sys.stderr)


def touch_ticket(root, args):
    ticket, body = load_ticket(root, args.ticket)
    if args.starts_from == "none":
        ticket.pop("starts_from", None)
    elif args.starts_from:
        load_ticket(root, args.starts_from)
        ticket["starts_from"] = args.starts_from
        refuse_loop(root, ticket)
    for dependency in args.drop_dependency:
        if dependency not in ticket.get("dependencies", []):
            raise WorkflowError(f"{args.ticket} does not depend on {dependency}.")
        ticket["dependencies"].remove(dependency)
    ticket["updated_at"] = timestamp()
    write_record(ticket_path(root, args.ticket), ticket, body)
    print(f"Recorded update for {args.ticket}.")


def cancel_ticket(root, args):
    """Close a ticket that is no longer needed. Its records stay, and tickets that wait for it are not released."""
    path = ticket_path(root, args.ticket)
    with monitor_lock(root, args.ticket):
        with write_lock(root):
            ticket, body = load_ticket(root, args.ticket)
            attempts = load_attempts(root, args.ticket)
            if args.undo:
                if not ticket.pop("cancelled", None):
                    raise WorkflowError(f"Ticket {args.ticket} is not cancelled.")
                ticket.pop("cleanup_note", None)
                body += "\n\n## Reopened"
            else:
                if ticket.get("merge"):
                    raise WorkflowError(f"Ticket {args.ticket} is already done.")
                if ticket.get("cancelled"):
                    raise WorkflowError(f"Ticket {args.ticket} is already cancelled.")
                if attempts and attempts[-1][0]["result"] is None:
                    raise WorkflowError(f"Attempt {attempts[-1][0]['attempt']} has no result yet. Stop its worker and record one with bb result first.")
                ticket["cancelled"] = {"reason": args.reason, "recorded_at": timestamp()}
                kept = [tree for attempt, _ in attempts if attempt.get("worktree") and (tree := root / attempt["worktree"]).is_dir()]
                if size := folder_size(kept):
                    ticket["cancelled"]["kept_bytes"] = size
                body += f"\n\n## Cancelled\n\n{args.reason}"
            ticket["updated_at"] = timestamp()
            write_record(path, ticket, body)
        print(f"{'Reopened' if args.undo else 'Cancelled'} {args.ticket}.", flush=True)
        if args.clean:
            clean_earlier_worktrees(root, args.ticket, float("inf"))
            for attempt, _ in load_attempts(root, args.ticket):
                if attempt.get("kept_branch"):
                    print(f"Kept the branch {attempt['kept_branch']} on this computer. {attempt.get('kept_reason') or ''}".rstrip())
    if args.undo:
        return
    for other in ticket_paths(root):
        try:
            waiting = load_ticket(root, other.stem)[0]
        except WorkflowError:
            continue
        if waiting.get("merge") or waiting.get("cancelled"):
            continue
        for needed, option in ((args.ticket in waiting.get("dependencies", []), f"--drop-dependency {args.ticket}"),
                               (waiting.get("starts_from") == args.ticket, "--starts-from none")):
            if needed:
                print(f"{other.stem} still waits for {args.ticket}. If it does not need that work, run: bb touch {other.stem} {option}")


def start_attempt(root, args):
    ticket, _ = load_ticket(root, args.ticket)
    attempts = load_attempts(root, args.ticket)
    if ticket.get("merge"):
        raise WorkflowError(f"Ticket {args.ticket} is already done.")
    if ticket.get("cancelled"):
        raise WorkflowError(f"Ticket {args.ticket} is cancelled. To reopen it, run: bb cancel {args.ticket} --undo")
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
    base = ticket.get("starts_from")
    if getattr(args, "base_commit", None):
        if args.start_from:
            raise WorkflowError("Use either --start-from or --base-commit, not both.")
    elif not args.start_from and base and pending_start(ticket, {base: load_ticket(root, base)[0]}, {base: load_attempts(root, base)}):
        raise WorkflowError(f"Waiting for {base} to pass. To start without it, use --start-from main.")
    elif args.start_from or args.command == "run":
        # Refuse before there is an attempt to clean up.
        resolve_start(root, ticket, [attempt for attempt, _ in attempts], args.start_from, branch=args.branch)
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
        **({"start_from": args.start_from} if args.start_from else {}),
        **({"clean_previous": True} if args.clean_previous else {}),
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


RESULT_FIELDS = ("result", "summary", "check", "reference", "blocker", "branch", "evidence", "next_step", "criterion", "skip")


def pass_warnings(root, attempt, head):
    """List reasons for the reviewer to double-check a passing verdict."""
    warnings = []
    if head and head == attempt.get("base_commit"):
        warnings.append("The worker made no commits after launch.")
    try:
        runtime = read_runtime(attempt_path(root, attempt["ticket_id"], attempt["attempt"])) or {}
    except ValueError:
        runtime = {}
    exit_code = runtime.get("exit_code")
    if type(exit_code) is int and exit_code != 0:
        warnings.append(f"The worker process ended with exit code {exit_code}.")
    elif runtime.get("phase") in ("interrupted", "rate_limited", "waiting"):
        warnings.append(f"The worker process ended in the {runtime['phase'].replace('_', ' ')} state.")
    return warnings


def validate_result(args, *, logged=False):
    if not args.evidence and (args.result == "PASS" or args.result == "FAIL" and not logged):
        raise WorkflowError(f"{args.result} requires evidence; use BLOCKED if no evidence can be produced.")
    if args.result == "PASS" and (not args.check or not args.reference):
        raise WorkflowError("PASS requires a recorded check, a PR or commit reference, and evidence.")
    if args.result == "BLOCKED" and not args.blocker:
        raise WorkflowError("BLOCKED requires a description of the blocker.")
    if args.result != "BLOCKED" and args.blocker:
        raise WorkflowError("Use a blocker description with the BLOCKED result.")


def verify_worker_pass(root, attempt, handoff, args):
    """Refuse a worker's PASS unless recorded checks of the committed code and named proofs back it."""
    project, env = project_git(root)
    checkout = managed_worktree_path(root, attempt)
    verify_committed_work(project, checkout, attempt["branch"], env)
    criteria = attempt.get("acceptance_at_launch") or []
    problems = [] if args.reference else ["Add --reference with the pull request URL or commit."]
    checks = read_checks(handoff)
    missing = missing_proof(load_ticket(root, attempt["ticket_id"])[0], checks, args.evidence) - set(parse_skips(args.skip))
    problems += passing_problems(checks, criteria, parse_proofs(args.criterion, criteria), args.evidence,
                                 head_tree(checkout, env), missing=missing)
    if problems:
        raise WorkflowError("PASS is not proven yet:\n- " + "\n- ".join(problems))


def finish_attempt(root, args, *, reported_by_worker=False):
    attempt, body = active_attempt(root, args.ticket, args.attempt)
    output = root / ".telemetry/streams" / args.ticket / f"H-{args.attempt}" / "stdout.log"
    # The recorded output of a worker is evidence of its failure.
    validate_result(args, logged=not reported_by_worker and output.is_file() and output.stat().st_size > 0)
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
        checks = read_checks(attempt_path(root, args.ticket, args.attempt))
        attempt["verified_checks"] = [{key: check.get(key) for key in ("name", "command", "before_fix", "for", "exit_code", "seconds", "runs", "log", "tree", "anyway", "history")
                                         if key in check} for check in checks]
        criteria = attempt.get("acceptance_at_launch") or []
        proofs = parse_proofs(args.criterion, criteria)
        attempt["criteria"] = [{"criterion": criterion, "proof": proofs.get(number)} for number, criterion in enumerate(criteria, 1)]
        body += list_section("Acceptance Criteria", [f"{item['criterion']} Proof: {item['proof']}" for item in attempt["criteria"] if item["proof"]])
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
            if reported_by_worker:
                verify_worker_pass(root, attempt, path, args)
        warnings = pass_warnings(root, attempt, attempt.get("worker_head")) if args.result == "PASS" else []
        if args.result == "PASS" and reported_by_worker:
            skips, missing = parse_skips(args.skip), missing_proof(load_ticket(root, args.ticket)[0], checks, args.evidence)
            warnings += [f"{label}: {skips[kind]}" for kind, label in SKIPS.items() if kind in missing and kind in skips]
            warnings += check_warnings(checks)
        if warnings:
            attempt["warnings"] = warnings
            body += list_section("Review Warnings", warnings)
        write_record(path, attempt, body)
    print(f"Recorded {args.result} in {path.relative_to(root)}")
    for warning in warnings:
        print(f"Review warning: {warning}", file=sys.stderr)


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
        checks = read_checks(handoff)
        logs = [str(evidence_dir(root, identifier, attempt) / log) for check in checks for log in check_logs(check)]
        args.evidence = list(dict.fromkeys(normalize_evidence(root, identifier, attempt, [*args.evidence, *logs])))
        if args.result == "PASS":
            verify_worker_pass(root, active, handoff, args)
        args.check = [check_line(check) for check in checks] + args.check
        args.check += [f"{SKIPS[kind]}: {reason}" for kind, reason in parse_skips(args.skip).items()
                       if kind in missing_proof(load_ticket(root, identifier)[0], checks, args.evidence)]
        validate_result(args)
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
    for key in ("criterion", "skip"):
        if not isinstance(payload[key], list) or not all(
            isinstance(pair, list) and len(pair) == 2 and all(isinstance(text, str) for text in pair) for pair in payload[key]
        ):
            raise WorkflowError(f"Invalid worker result field {key}.")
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
    if ticket.get("merge") or ticket.get("cancelled") or not attempts:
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
            if args.no_merge != bool(merge.get("no_changes")):
                raise WorkflowError(f"This ticket was closed {'without' if merge.get('no_changes') else 'with'} a merge. Repeat that command to retry cleanup.")
            if not args.no_merge and resolve_commit(project, env, args.merge_ref) != merge["commit"]:
                raise WorkflowError("Use the recorded merge commit to retry cleanup.")
            if merge["cleanup"] == "complete":
                print(f"Ticket {args.ticket} is done and cleanup is complete.")
                return
            # The Board shows that the deletion runs, and not the reason of the last refusal.
            for key in ("cleanup_error", "only_ignored_files", "kept_bytes"):
                merge.pop(key, None)
            merge["cleanup"] = "pending"
            with write_lock(root):
                write_record(path, ticket, body)
        else:
            if ticket.get("cancelled"):
                raise WorkflowError(f"Ticket {args.ticket} is cancelled. To reopen it, run: bb cancel {args.ticket} --undo")
            tickets = {identifier: load_ticket(root, identifier)[0] for identifier in ticket.get("dependencies", [])}
            if ticket_state(ticket, attempts, tickets) != "In Review":
                raise WorkflowError(f"Ticket {args.ticket} needs a passing attempt before it can be marked done.")
            latest = attempts[-1][0]
            if args.attempt is not None and latest["attempt"] != args.attempt:
                raise WorkflowError("The reviewed handoff has changed.")
            reference = "No code changes" if args.no_merge else args.merge_ref
            merge = {"reference": reference, "attempt": latest["attempt"], "recorded_at": timestamp()}
            if args.no_merge:
                if not made_no_commits(latest):
                    raise WorkflowError("--no-merge is only for a monitored attempt without commits. Merge this work and use --merge-ref.")
                merge["no_changes"] = True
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
                if args.no_merge:
                    commit, github = reviewed_head, None
                else:
                    # A merge made on the remote is found without a pull.
                    warning = refresh(root, project, env, latest.get("base_ref"), max_age=0)
                    if warning:
                        print(warning, file=sys.stderr)
                    commit = verify_merge(project, env, latest, args.merge_ref)
                    github = verify_github_pr(project, env, latest, reviewed_head, commit, args.allow_failed_check)
                merge.update(commit=commit, worker_head=reviewed_head, cleanup="pending")
                if github:
                    merge["github"] = github
            with write_lock(root):
                if load_ticket(root, args.ticket) != (ticket, body) or load_attempts(root, args.ticket) != attempts:
                    raise WorkflowError("The reviewed ticket changed during merge verification. Try again.")
                ticket["merge"] = merge
                body += f"\n\n## Merge\n\n{reference}"
                write_record(path, ticket, body)
            print(f"Marked {args.ticket} done.", flush=True)
        if managed:
            try:
                clean_merged_worktrees(root, project, env, managed, merge["commit"], merge["worker_head"],
                                       discard_ignored=args.discard_ignored)
                with write_lock(root):
                    cleanup_evidence(root, load_attempts(root, args.ticket))
            except (OSError, WorkflowError) as error:
                merge.update(cleanup="blocked", cleanup_error=str(error), only_ignored_files=isinstance(error, IgnoredFilesRemain),
                             kept_bytes=folder_size([tree for attempt, _ in managed if (tree := root / attempt["worktree"]).is_dir()]))
                with write_lock(root):
                    write_record(path, ticket, body)
                raise WorkflowError(f"Merge recorded. Cleanup blocked: {error}") from error
            merge["cleanup"] = "complete"
            for key in ("cleanup_error", "only_ignored_files", "kept_bytes"):
                merge.pop(key, None)
            with write_lock(root):
                write_record(path, ticket, body)
            print(f"Cleaned worker branches and worktrees for {args.ticket}.")


def record_needed_merges(root, args):
    """Record finished merges that this ticket waits for, so that it can start."""
    needed = [item for item in needed_tickets(load_ticket(root, args.ticket)[0]) if ticket_path(root, item).exists()]
    if needed:
        for identifier, error in record_merges(root, needed).items():
            print(f"Could not record the merge of {identifier}: {error}" if error else f"Recorded the merge of {identifier}.", file=sys.stderr)


def monitor_attempt(root, args, *, assign=False):
    if not args.argv or not args.argv[0] or args.argv[0].startswith("-"):
        raise WorkflowError("Provide a headless worker command after --.")
    recorder = None

    def save(state):
        if recorder is not None:
            flush_recording(recorder, state)
        atomic_write(runtime, json.dumps(state, indent=2) + "\n")

    if assign:
        record_needed_merges(root, args)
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
                start, started = args.base_commit, {}
                if not start:
                    ticket = load_ticket(root, args.ticket)[0]
                    earlier = [item for item, _ in load_attempts(root, args.ticket) if item["attempt"] < attempt]
                    start, started = resolve_start(root, ticket, earlier, latest.get("start_from"), branch=latest.get("branch"))
                project, worktree, branch, worker_env, base_ref = prepare_worktree(root, latest, start)
                evidence_path = evidence_dir(root, args.ticket, attempt, create=True)
            except (OSError, WorkflowError) as error:
                state.update(phase="launch_failed", finished_at=time(), worktree_error=str(error))
                save(state)
                raise
            latest, body = active_attempt(root, args.ticket, attempt)
            trace_base = resolve_commit(worktree, worker_env, "HEAD")
            _, ticket_body = load_ticket(root, args.ticket)
            latest.update(base_commit=trace_base, branch=branch, worktree=worktree.relative_to(root).as_posix(), **{"base_ref": base_ref, **started},
                          allowed_files_at_launch=allowed_paths(ticket_body), acceptance_at_launch=acceptance_criteria(ticket_body))
            write_record(handoff, latest, body)
            save(state)
        cleaning = None
        if latest.get("clean_previous"):
            # Large build folders take a while to delete, so the worker does not wait for it.
            cleaning = Thread(target=clean_earlier_worktrees, args=(root, args.ticket, attempt))
            cleaning.start()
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
            if cleaning is not None:
                cleaning.join()
            try:
                cli = Path(args.argv[0]).name
                collect(root, args.ticket, attempt, cli if cli in PROVIDERS else None)
            except (OSError, ValueError) as error:
                print(f"CLI session log not collected: {error}", file=sys.stderr)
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
                try:
                    refresh_audit(root, latest, run_record(root, latest, state))
                except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as error:
                    print(f"Worker audit unavailable: {error}. Raw logs were kept.", file=sys.stderr)
                recorder.connection.close()


def run_record(root, handoff, runtime):
    """The telemetry row of an attempt, or what its monitor record knows."""
    key = (handoff["ticket_id"], handoff["attempt"])
    return load_telemetry(root, {key[0]: [(handoff, "")]}).get(key) or {
        "cli": None, "started": runtime.get("started_at", runtime.get("started")),
        "finished": runtime.get("finished_at", runtime.get("finished")),
        "phase": runtime.get("phase"), "exit_code": runtime.get("exit_code"),
    }


def refresh_audit(root, handoff, run):
    audit = save_audit(root, handoff["ticket_id"], handoff["attempt"], run)
    if audit is not None and "id" in run:
        record_audit(root, run, audit, audit_summary(audit))


def show_audit(root, args):
    attempts = [handoff for handoff, _ in load_attempts(root, args.ticket)]
    handoff = next((item for item in attempts if item["attempt"] == args.attempt), None) if args.attempt else (attempts or [None])[-1]
    if handoff is None:
        raise WorkflowError("The requested handoff does not exist.")
    attempt = handoff["attempt"]
    try:
        run = run_record(root, handoff, read_runtime(attempt_path(root, args.ticket, attempt)) or {})
    except ValueError as error:
        raise WorkflowError(f"Invalid monitor record for {args.ticket} attempt {attempt}.") from error
    if args.collect:
        if not (root / ".telemetry/streams" / args.ticket / f"H-{attempt}" / "stdout.log").is_file():
            raise WorkflowError(f"No raw logs exist for {args.ticket} attempt {attempt}.")
        with monitor_lock(root, args.ticket):
            collect(root, args.ticket, attempt, run["cli"])
            refresh_audit(root, handoff, run)
        run = run_record(root, handoff, run)
    audit = load_audit(root, args.ticket, attempt, run)
    if audit is None:
        raise WorkflowError(f"No worker logs exist for {args.ticket} attempt {attempt}.")
    print(json.dumps(audit, ensure_ascii=False, indent=2) if args.json else report_text(audit), end="\n" if args.json else "")


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("Use non-empty text.")
    return value.strip()


def ticket_argument(value):
    try:
        return ticket_id(value)
    except WorkflowError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def port_number(value):
    try:
        port = int(value)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("Use a port number from 0 to 65535.")
    return port


def day_count(value):
    try:
        days = int(value)
    except ValueError:
        days = -1
    if not 0 <= days <= 36500:
        raise argparse.ArgumentTypeError("Use a number of days from 0 to 36500.")
    return days


def utc_date(value):
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use a date in YYYY-MM-DD format.") from error


def assignment_options(command):
    for option in ("provider", "model", "effort", "branch", "note"):
        command.add_argument(f"--{option}", type=nonempty)
    command.add_argument("--attach", action="append", default=[], type=nonempty)
    command.add_argument("--start-from", type=nonempty, metavar="START",
                         help="Start from 'main' (the latest main branch), 'local' or 'remote' (one side of a main branch that has diverged), 'current' (what is checked out now), "
                              "'previous' (the last attempt's work), or a ticket with commits that are not merged. The default follows the ticket.")
    command.add_argument("--clean-previous", action="store_true",
                         help="Delete the worktrees of earlier attempts, with files ignored by Git, once the new one exists.")


def result_options(command):
    command.add_argument("--summary", required=True, type=nonempty)
    for option in ("branch", "reference", "blocker", "next-step"):
        command.add_argument(f"--{option}", type=nonempty)
    command.add_argument("--check", action="append", default=[], type=nonempty)
    command.add_argument("--evidence", action="append", default=[], type=nonempty)


def main():
    if sys.argv[1:] in ([], ["-h"], ["--help"]):
        print(HELP, end="")
        return 0
    parser = argparse.ArgumentParser(prog="bb", description=__doc__)
    parser.add_argument("--version", action="version", version=f"bb_mini {__version__}")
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
    new.add_argument("--starts-from", type=ticket_argument, metavar="TICKET",
                     help="Build on this ticket's work as soon as it passes, without waiting for its merge.")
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
    touch.add_argument("--starts-from", type=lambda value: value if value == "none" else ticket_argument(value), metavar="TICKET",
                       help="Set the ticket whose work this one builds on, or none.")

    touch.add_argument("--drop-dependency", action="append", default=[], metavar="TICKET", help="Stop waiting for this ticket.")

    cancel = commands.add_parser("cancel", help="Close a ticket that is no longer needed and keep its records.")
    cancel.add_argument("ticket")
    decision = cancel.add_mutually_exclusive_group(required=True)
    decision.add_argument("--reason", type=nonempty, help="Why it is no longer needed. Shown on the Board.")
    decision.add_argument("--undo", action="store_true", help="Reopen a cancelled ticket.")
    cancel.add_argument("--clean", action="store_true",
                        help="Delete its worktrees, with files ignored by Git. Uncommitted work and branches with unmerged commits are kept.")

    assign = commands.add_parser("assign", help="Record an assignment and create its handoff.")
    assign.add_argument("ticket")
    assign.add_argument("worker", type=nonempty)
    assignment_options(assign)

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

    result = commands.add_parser("result", help="Record the result of a worker attempt.")
    result.add_argument("ticket")
    result.add_argument("attempt", type=int)
    result.add_argument("result", choices=RESULT_STATES)
    result_options(result)

    ask = commands.add_parser("ask", help="Ask the user a question and wait for the answer on the Board.")
    ask.add_argument("question", type=nonempty)
    ask.add_argument("--option", action="append", type=nonempty, default=[], metavar="TEXT",
                     help="A choice, as 'Label' or 'Label: what it means'. Repeat for 2 to 6 choices, recommended first.")

    report = commands.add_parser("report", help="Submit the current monitored worker's result for review.")
    report.add_argument("result", choices=RESULT_STATES)
    result_options(report)
    report.add_argument("--criterion", nargs=2, action="append", default=[], metavar=("NUMBER", "PROOF"),
                        help="What proves this acceptance criterion. Name a passing check or an evidence file.")
    report.add_argument("--skip", nargs=2, action="append", default=[], metavar=("KIND", "REASON"),
                        help="Why proof is impossible, for checks, before-fix, or screenshot. The reviewer sees a warning.")

    check = commands.add_parser("check", help="Run a command in the worker's checkout and record its output and result as evidence.")
    check.add_argument("name", type=nonempty, help="Short name, such as 'Unit tests'. Reuse it to run the check again.")
    check.add_argument("--before-fix", action="store_true", help="Record that a new test fails before the bug is fixed.")
    check.add_argument("--for", dest="part_of", metavar="CHECK", type=nonempty, help="Run only what failed in this check, before you run all of it again.")
    check.add_argument("--anyway", metavar="WHY", type=nonempty, help="Run a slow check again although no separate check of its failure passed. The reviewer sees the reason.")
    check.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- COMMAND")

    review = commands.add_parser("request-changes", help="Record review feedback and reopen the ticket for work.")
    review.add_argument("ticket")
    review.add_argument("--attempt", type=int, required=True)
    review.add_argument("--notes", required=True, type=nonempty)

    done = commands.add_parser("done", help="Record that a reviewed ticket has been merged.")
    done.add_argument("ticket")
    outcome = done.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--merge-ref", type=nonempty)
    outcome.add_argument("--no-merge", action="store_true", help="Close a reviewed ticket whose worker made no commits.")
    done.add_argument("--attempt", type=int, help="Require the exact reviewed handoff.")
    done.add_argument("--allow-failed-check", action="append", default=[], metavar="NAME",
                      help="Record the merge although this GitHub check failed. Repeat for more checks. Only the user can decide this.")
    done.add_argument("--discard-ignored", action="store_true",
                      help="Delete files ignored by Git, such as build output, along with the merged worktree.")

    audit = commands.add_parser("audit", help="Show what a worker CLI did in one attempt, with evidence.")
    audit.add_argument("ticket")
    audit.add_argument("attempt", type=int, nargs="?", help="Defaults to the latest attempt.")
    audit.add_argument("--json", action="store_true", help="Print every collected field for analysis.")
    audit.add_argument("--collect", action="store_true", help="Copy the CLI's own session logs now, for attempts run before this was automatic.")

    prune = commands.add_parser("prune", help="Preview or remove raw worker logs of done tickets.")
    prune.add_argument("ticket", nargs="?", help="Limit to one done ticket.")
    prune.add_argument("--days", type=day_count, default=30, help="Keep logs of tickets merged within this many days. Defaults to 30.")
    prune.add_argument("--traces", action="store_true", help="Also remove redacted traces and Git evidence shown on the Board.")
    prune.add_argument("--apply", action="store_true", help="Delete the listed logs. Without it, only list them.")

    board = commands.add_parser("board", help="Export a standalone HTML board.")
    board.add_argument("--output", type=Path, help="Destination. Defaults to board.html under the workflow root.")
    board.add_argument("--no-activity", action="store_true", help="Leave out worker traces for a much smaller file.")
    serve = commands.add_parser("serve", help="Serve the board on localhost.")
    serve.add_argument("--port", type=port_number, help="Use exactly this port. The default is the first free one from 8765.")
    serve.add_argument("--stop", action="store_true", help="Stop this project's Board. Workers keep running.")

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

    catalog = commands.add_parser("models", help="Sync the CLI model catalog.")
    models.add_arguments(catalog)

    args = parser.parse_args()
    root = args.root.resolve()
    actions = {
        "new": create_ticket, "touch": touch_ticket, "assign": start_attempt, "result": finish_attempt,
        "request-changes": request_changes,
    }
    try:
        if args.command in actions:
            ticket_id(args.ticket)
            if args.command == "assign":
                record_needed_merges(root, args)
            with write_lock(root):
                actions[args.command](root, args)
        elif args.command == "done":
            ticket_id(args.ticket)
            mark_done(root, args)
        elif args.command == "cancel":
            ticket_id(args.ticket)
            if args.undo and args.clean:
                raise WorkflowError("Use --clean only when you cancel a ticket.")
            cancel_ticket(root, args)
        elif args.command == "audit":
            ticket_id(args.ticket)
            show_audit(root, args)
        elif args.command == "prune":
            if args.ticket:
                ticket_id(args.ticket)
            prune_logs(root, ticket=args.ticket, days=args.days, traces=args.traces, apply=args.apply)
        elif args.command == "models":
            return models.sync(args.provider, args.output or root / "provider_models.json")
        elif args.command == "init":
            init_project(args.project)
        elif args.command == "update":
            update_project(args.project)
        elif args.command == "ask":
            print(ask_worker(args.question, args.option), flush=True)
        elif args.command == "check":
            command, options = list(args.argv), {"before_fix": args.before_fix, "part_of": args.part_of, "anyway": args.anyway}
            while command and command[0] in ("--before-fix", "--for", "--anyway"):  # argparse leaves an option after the name in the command.
                option = command.pop(0)
                if option != "--before-fix" and (not command or not command[0].strip() or command[0] == "--"):
                    raise WorkflowError(f"Add a value after {option}.")
                options[{"--before-fix": "before_fix", "--for": "part_of", "--anyway": "anyway"}[option]] = True if option == "--before-fix" else command.pop(0)
            return run_check(args.name, command[1:] if command[:1] == ["--"] else command, **options)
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
            atomic_write(path, render_board(root, activity=not args.no_activity))
            print(f"Board written to {path}")
        elif args.command == "performance":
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
            print(stop_board(root)) if args.stop else serve_board(root, args.port)
    except (OSError, WorkflowError, KeyError, TypeError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
