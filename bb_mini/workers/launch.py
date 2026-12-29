"""Build the worker commands that the Board can launch, and launch them through bb."""

import re
import shutil
import subprocess
from time import monotonic, sleep

from bb_mini.store import ROOT, WorkflowError, attempt_path, load_project_records, pending_dependencies, pending_start, ticket_state
from bb_mini.workers.monitor import read_runtime, worktree_setup_failed

START_SECONDS = 20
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


STARTABLE = ("Ready", "Needs Work", "Blocked")


def launch_worker(root, identifier, catalog, provider, model, effort, start_from, *, clean_previous=False):
    """Assign a ticket that can start and start its monitored worker in a session that outlives the Board."""
    command = worker_command(catalog, provider, model, effort)
    records, attempts, _ = load_project_records(root)
    tickets = {key: ticket for key, (ticket, _) in records.items()}
    if (identifier not in records or ticket_state(tickets[identifier], attempts[identifier], tickets, attempts) not in STARTABLE
            or pending_dependencies(tickets[identifier], tickets) or pending_start(tickets[identifier], tickets, attempts)):
        raise WorkflowError(f"Ticket {identifier} is no longer ready to start.")
    cli = [ROOT / "bb", "--root", root]
    options = ["--provider", provider, "--model", model, *(["--effort", effort] if effort else []),
               "--start-from", start_from, *(["--clean-previous"] if clean_previous else [])]
    # The assignment refuses a second launch, so two clicks cannot start two workers.
    assigned = subprocess.run([*cli, "assign", *options, identifier, CLIS[provider][0]], stdin=subprocess.DEVNULL,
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
