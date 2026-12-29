"""Build the worker commands that the Board can launch, and run its ticket actions through bb."""

from contextlib import suppress
import json
import re
import shutil
import subprocess
from threading import Thread
from time import monotonic, sleep

from bb_mini.blockers import record_merges
from bb_mini.github import delete_remote_branch, merge_pull_request
from bb_mini.start import clean_earlier_worktrees, refresh
from bb_mini.store import (
    ROOT, WorkflowError, attempt_path, load_attempts, load_project_records, load_ticket, monitor_lock, passed_attempt, pending_dependencies,
    pending_start, ticket_path, ticket_state, write_lock, write_record,
)
from bb_mini.worktree import project_git
from bb_mini.workers.monitor import process_start_marker, read_runtime, worktree_setup_failed

START_SECONDS = 20
SYNC_SECONDS = 180
CLIS = {"claude-code": ("claude", "Claude Code"), "codex": ("codex", "Codex"), "antigravity": ("agy", "Antigravity")}
PROMPT = ("Read the guide, ticket, and handoff at BB_GUIDE_PATH, BB_TICKET_PATH, and BB_HANDOFF_PATH. Work in BB_WORKTREE_PATH, "
          "run every check with BB_CLI_PATH check, commit, and submit the verdict with BB_CLI_PATH report.")


def worker_choices(catalog):
    """The installed CLIs with the models and effort levels of the synced catalog."""
    providers = catalog.get("providers")
    choices = []
    for provider, (executable, label) in CLIS.items():
        entry = providers.get(provider) if isinstance(providers, dict) else None
        rows = entry.get("models") if isinstance(entry, dict) else None
        models = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            levels = row.get("effort_levels")
            models.append({"id": row["id"], "efforts": [level for level in levels if isinstance(level, str)] if isinstance(levels, list) else [],
                           "default": row.get("default_effort")})
        if models and shutil.which(executable):
            choices.append({"provider": provider, "label": label, "models": models})
    return choices


def worker_command(catalog, provider, model, effort):
    """The documented command for a listed choice. Anything else is refused, so a request cannot add flags."""
    choice = next((item for item in worker_choices(catalog) if item["provider"] == provider), None)
    listed = next((item for item in choice["models"] if item["id"] == model), None) if choice else None
    if not listed or (effort not in listed["efforts"] if listed["efforts"] else effort):
        raise WorkflowError("This model or effort is no longer available. Reload the Board and choose again.")
    if provider == "codex":
        return ["codex", "exec", "--json", "--dangerously-bypass-approvals-and-sandbox", "--model", model,
                *(["--effort", effort] if effort else []), PROMPT]
    if provider == "claude-code":
        return ["claude", "-p", "--verbose", "--output-format", "stream-json", "--include-partial-messages", "--include-hook-events",
                "--forward-subagent-text", "--dangerously-skip-permissions", "--model", model, *(["--effort", effort] if effort else []), PROMPT]
    row = next(item for item in catalog["providers"][provider]["models"] if isinstance(item, dict) and item.get("id") == model)
    slug = (row.get("effort_model_ids") or {}).get(effort, model)  # Antigravity names the effort in the model ID.
    return ["agy", "-p", PROMPT, "--output-format", "stream-json", "--dangerously-skip-permissions", "--model", slug]


def sync_models(root):
    """Sync the catalogs of the installed CLIs. Returns the new choices and the problem, if there was one."""
    installed = [provider for provider, (executable, _) in CLIS.items() if shutil.which(executable)]
    if not installed:
        raise WorkflowError("No CLI is installed. Install Codex, Claude Code, or Antigravity.")
    try:
        synced = subprocess.run([ROOT / "bb", "--root", root, "models", *(part for name in installed for part in ("--provider", name))],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=SYNC_SECONDS, check=False)
    except subprocess.TimeoutExpired as error:
        raise WorkflowError("The sync did not finish in 3 minutes. Run bb models in a terminal.") from error
    try:
        catalog = json.loads((root / "provider_models.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        catalog = {}
    return {"choices": worker_choices(catalog if isinstance(catalog, dict) else {}),
            "problem": (synced.stderr.strip()[-600:] or "The sync failed.") if synced.returncode else None}


def check_merge(root, identifier, accepted=()):
    """Look for a merge of this ticket now, and record it."""
    attempt = passed_attempt(load_attempts(root, identifier))
    if not attempt or not attempt.get("base_ref"):
        raise WorkflowError(f"{identifier} is not in review.")
    project, env = project_git(root)
    warning = refresh(root, project, env, attempt["base_ref"], max_age=0)
    found = record_merges(root, [identifier], accepted=accepted)
    if load_ticket(root, identifier)[0].get("merge"):
        return
    branch = attempt["base_ref"].removeprefix("refs/heads/")
    raise WorkflowError(found.get(identifier) or warning or f"bb_mini did not find this work in {branch}. Merge it, then try again.")


def delete_kept_worktree(root, identifier):
    """Delete a worktree that only its ignored files kept. Large build folders take a while, so nobody waits for it."""
    merge = load_ticket(root, identifier)[0].get("merge") or {}
    if merge.get("cleanup") not in ("blocked", "pending"):
        return False
    subprocess.Popen([ROOT / "bb", "--root", root, "done", identifier, "--discard-ignored",
                      *(["--no-merge"] if merge.get("no_changes") else ["--merge-ref", merge["commit"]])],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


def change_ticket(root, identifier, action, *, reason="", needed="", clean=False, choice="", accepted=(), remote=False):
    """Change a ticket through bb and its checks. For a review or a result, needed is the attempt that the user saw."""
    if action in ("check", "accept"):
        check_merge(root, identifier, accepted)
        if clean:
            delete_kept_worktree(root, identifier)
        return
    if action == "merge":
        merge_pull_request(root, identifier, int(needed), choice, accepted)
        # The merge itself is done. If its record is refused, the ticket shows the reason.
        with suppress(OSError, WorkflowError):
            record_merges(root, [identifier], max_age=0, accepted=accepted)
            note = delete_remote_branch(root, identifier) if remote else None
            if note:
                with write_lock(root):
                    ticket, body = load_ticket(root, identifier)
                    ticket["merge"]["remote_branch_note"] = note
                    write_record(ticket_path(root, identifier), ticket, body)
            if clean:
                delete_kept_worktree(root, identifier)
        return
    if action == "clean":
        if not delete_kept_worktree(root, identifier):
            raise WorkflowError(f"{identifier} has no worktree left to delete.")
        return
    if action == "cancel":
        options = ["cancel", identifier, f"--reason={reason}"]
    elif action == "request-changes":
        options = [action, identifier, "--attempt", needed, f"--notes={reason}"]
    elif action == "result":
        runtime = read_runtime(attempt_path(root, identifier, int(needed)))
        pid, marker = (runtime or {}).get("worker_pid"), (runtime or {}).get("worker_start_marker")
        if marker and type(pid) is int and process_start_marker(pid) == marker:
            raise WorkflowError(f"The worker process {pid} continues to run. Stop it before you record a result.")
        options = [action, identifier, needed, choice, f"--summary={reason}", *([f"--blocker={reason}"] if choice == "BLOCKED" else [])]
    elif action == "close":
        options = ["done", identifier, "--no-merge", "--attempt", needed]
    elif action == "reopen":
        options = ["cancel", identifier, "--undo"]
    else:
        ticket, _ = load_ticket(root, identifier)
        options = ["touch", identifier, *(["--drop-dependency", needed] if needed in ticket.get("dependencies", []) else []),
                   *(["--starts-from", "none"] if ticket.get("starts_from") == needed else [])]
        if len(options) == 2:
            raise WorkflowError(f"{identifier} no longer waits for {needed}.")
    changed = subprocess.run([ROOT / "bb", "--root", root, *options], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=30, check=False)
    # Closing succeeds even if the worktree is kept, which the ticket then shows.
    if changed.returncode and not (action == "close" and load_ticket(root, identifier)[0].get("merge")):
        raise WorkflowError(changed.stderr.strip().removeprefix("Error: ") or f"Could not change {identifier}.")
    if clean and action == "close":
        delete_kept_worktree(root, identifier)
    if clean and action == "cancel":
        # Large build folders take a while to delete, so the Board does not wait for it.
        def remove():
            with suppress(OSError, WorkflowError), monitor_lock(root, identifier):
                clean_earlier_worktrees(root, identifier, float("inf"))
        Thread(target=remove).start()


STARTABLE = ("Ready", "Needs Work", "Blocked")


def launch_worker(root, identifier, catalog, provider, model, effort, start_from, *, clean_previous=False, note=""):
    """Assign a ticket that can start and start its monitored worker in a session that outlives the Board."""
    command = worker_command(catalog, provider, model, effort)
    records, attempts, _ = load_project_records(root)
    tickets = {key: ticket for key, (ticket, _) in records.items()}
    if (identifier not in records or ticket_state(tickets[identifier], attempts[identifier], tickets, attempts) not in STARTABLE
            or pending_dependencies(tickets[identifier], tickets) or pending_start(tickets[identifier], tickets, attempts)):
        raise WorkflowError(f"Ticket {identifier} is no longer ready to start.")
    cli = [ROOT / "bb", "--root", root]
    options = ["--provider", provider, "--model", model, *(["--effort", effort] if effort else []),
               "--start-from", start_from, *(["--clean-previous"] if clean_previous else []),
               *([f"--note={note}"] if note else [])]
    # The assignment refuses a second launch, so two clicks cannot start two workers.
    assigned = subprocess.run([*cli, "assign", *options, identifier, "-".join(filter(None, (model, effort)))], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30, check=False)
    started = re.search(r"/H-(\d+)\.md", assigned.stdout)
    if assigned.returncode or not started:
        raise WorkflowError(assigned.stderr.strip().removeprefix("Error: ") or f"Could not assign {identifier}.")
    sequence = int(started[1])
    monitor = subprocess.Popen([*cli, "monitor", identifier, str(sequence), "--", *command], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    deadline = monotonic() + START_SECONDS
    while monotonic() < deadline:
        ended = monitor.poll() is not None
        runtime = read_runtime(attempt_path(root, identifier, sequence))
        if worktree_setup_failed(runtime):
            raise WorkflowError(f"The worker did not start. {runtime['worktree_error']} "
                                f"Fix this, then launch attempt {sequence} with bb monitor.")
        if runtime and runtime["phase"] != "starting":  # From here on, its activity is recorded.
            break
        if ended:
            raise WorkflowError(f"The worker did not start. Launch attempt {sequence} with bb monitor to see why.")
        sleep(0.1)
    return sequence
