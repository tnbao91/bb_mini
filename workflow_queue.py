"""Run a local Board queue through the normal monitored worker commands."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
from threading import Event, Lock, Thread
from uuid import uuid4

from worker_health import TERMINAL_HEALTH, read_runtime, worktree_setup_failed
from workflow_store import (
    ROOT, WorkflowError, atomic_write, attempt_path, load_attempts, load_ticket, monitor_lock,
    pending_dependencies, ticket_id,
)

PROVIDERS = {
    "codex": ("Codex", "codex", ("exec", "--json", "--dangerously-bypass-approvals-and-sandbox")),
    "claude-code": ("Claude Code", "claude", ("-p", "--verbose", "--output-format", "stream-json",
                                          "--dangerously-skip-permissions")),
    "antigravity": ("Antigravity", "agy", ("--dangerously-skip-permissions", "-p")),
}


@dataclass
class QueueItem:
    ticket: str
    state: str = "Waiting"
    attempt: int | None = None
    detail: str = ""
    awaiting_review: bool = False
    dispatch: str | None = None
    provider: str = ""
    model: str = ""
    effort: str = ""


class QueueHeld(Exception):
    pass


class BoardQueue:
    def __init__(self, root):
        self.root = root
        self.lock = Lock()
        self.closed = Event()
        self.items = []
        self.position = 0
        self.provider = ""
        self.default_model = ""
        self.default_effort = ""
        self.worker = ""
        self.base_commit = None
        self.revision = uuid4().hex
        self.path = root / ".queue" / "state.json"
        self.paused = False
        self.cancelled = False
        self.thread = None
        self.thread_exiting = False

    def restore(self):
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except ValueError as error:
            raise WorkflowError(f"Invalid saved ticket queue at {self.path}.") from error
        try:
            if state["version"] != 1 or state["provider"] not in PROVIDERS:
                raise ValueError
            items = [QueueItem(**item) for item in state["items"]]
            position = state["position"]
            worker, revision, base = state["worker"], state["revision"], state["base_commit"]
            if (type(position) is not int or not 0 <= position <= len(items)
                    or not isinstance(worker, str) or not worker.strip() or worker.startswith("-")
                    or not re.fullmatch(r"[0-9a-f]{32}", revision)
                    or (base is not None and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base))):
                raise ValueError
            for item in items:
                ticket_id(item.ticket)
                if (item.state not in {"Waiting", "Running", "Paused", "Awaiting merge", "Awaiting changes",
                                       "Retry requested", "Done", "Skipped", "Cancelled"}
                        or (item.dispatch is not None and not re.fullmatch(r"[0-9a-f]{32}", item.dispatch))
                        or (item.attempt is not None and (type(item.attempt) is not int or item.attempt < 1))
                        or type(item.awaiting_review) is not bool or not isinstance(item.detail, str)
                        or item.provider not in ("", *PROVIDERS)
                        or not isinstance(item.model, str) or not isinstance(item.effort, str)):
                    raise ValueError
            self.items, self.position = items, position
            self.provider, self.worker = state["provider"], state["worker"]
            self.base_commit, self.revision = state["base_commit"], state["revision"]
            self.paused, self.cancelled = state.get("paused", False), state.get("cancelled", False)
            self.default_model, self.default_effort = state.get("default_model", ""), state.get("default_effort", "")
            if type(self.paused) is not bool or type(self.cancelled) is not bool:
                raise ValueError
            if not isinstance(self.default_model, str) or not isinstance(self.default_effort, str):
                raise ValueError
        except (KeyError, TypeError, ValueError, WorkflowError) as error:
            raise WorkflowError(f"Invalid saved ticket queue at {self.path}.") from error
        if position < len(items) and items[position].state != "Paused" and (not self.paused or items[position].dispatch):
            self.start_thread()

    def persist_locked(self):
        if self.closed.is_set():
            return
        ignore = self.path.parent / ".gitignore"
        if not ignore.exists():
            atomic_write(ignore, "*\n")
        state = {
            "version": 1, "position": self.position, "provider": self.provider, "worker": self.worker,
            "base_commit": self.base_commit, "revision": self.revision, "items": [asdict(item) for item in self.items],
            "paused": self.paused, "cancelled": self.cancelled,
            "default_model": self.default_model, "default_effort": self.default_effort,
        }
        atomic_write(self.path, json.dumps(state) + "\n", mode=0o600, durable=True)

    def close(self):
        with self.lock:
            self.closed.set()

    def snapshot(self):
        with self.lock:
            return (
                self.revision, self.position, self.provider, self.worker,
                [(item.ticket, item.state, item.attempt, item.detail, item.awaiting_review) for item in self.items],
                [asdict(item) for item in self.items], self.paused, self.cancelled,
            )

    def validate_order(self, tickets):
        positions = {identifier: index for index, identifier in enumerate(tickets)}
        for index, identifier in enumerate(tickets):
            ticket, _ = load_ticket(self.root, ticket_id(identifier))
            for dependency in ticket.get("dependencies", []):
                required, _ = load_ticket(self.root, dependency)
                merge = required.get("merge")
                if merge and merge.get("cleanup") not in ("pending", "blocked"):
                    continue
                if dependency not in positions:
                    raise WorkflowError(f"{identifier} requires {dependency}, which is not Done or in the queue.")
                if positions[dependency] >= index:
                    raise WorkflowError(f"{identifier} requires {dependency} earlier in the queue.")

    def validate_config(self, provider, model, effort):
        if provider not in PROVIDERS:
            raise WorkflowError("Select a valid provider.")
        if not isinstance(model, str) or not isinstance(effort, str) or any(
            value and (len(value) > 120 or value.startswith("-") or not re.fullmatch(r"[\w+.:@/-]+", value))
            for value in (model, effort)
        ):
            raise WorkflowError("Use valid catalog model and effort identifiers.")
        if not model and not effort:
            return
        if not model:
            raise WorkflowError("Select a catalog model before specifying effort.")
        try:
            catalog = json.loads((self.root / "provider_models.json").read_text(encoding="utf-8"))
            models = catalog["providers"][provider]["models"]
            matches = [entry for entry in models if model in (entry.get("id"), entry.get("cli_alias"))]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise WorkflowError(f"Model catalog unavailable for {provider}; run bb models.") from error
        if len(matches) != 1:
            raise WorkflowError(f"Model {model} is missing or ambiguous for {provider}; sync the catalog.")
        levels = matches[0].get("effort_levels")
        if effort and (not isinstance(levels, list) or effort not in levels):
            raise WorkflowError(f"Effort {effort} is not confirmed for {provider} / {model}.")
        variants = matches[0].get("effort_model_ids", {})
        if not isinstance(variants, dict) or (effort in variants and (
                not isinstance(variants[effort], str) or not re.fullmatch(r"[\w+.:@/-]{1,120}", variants[effort])
                or variants[effort].startswith("-"))):
            raise WorkflowError(f"Invalid effort-specific model ID for {provider} / {model}; sync the catalog.")
        return matches[0]

    def start(self, provider, worker, tickets, model="", effort="", overrides=None):
        worker = worker.strip()
        if (provider not in PROVIDERS or not worker or worker.startswith("-")
                or len(worker) > 100 or not worker.isprintable()):
            raise WorkflowError("Select a provider and enter a worker name.")
        if not tickets or len(tickets) > 100 or len(tickets) != len(set(tickets)):
            raise WorkflowError("Select between 1 and 100 distinct tickets.")
        self.validate_order(tickets)
        self.validate_config(provider, model, effort)
        overrides = overrides or {}
        entries = []
        for identifier in tickets:
            config = overrides.get(identifier, {})
            p = config.get("provider", "") or provider
            m = config.get("model", "") if config.get("provider") else config.get("model", "") or model
            e = config.get("effort", "") if config.get("provider") else config.get("effort", "") or effort
            self.validate_config(p, m, e)
            entries.append(QueueItem(identifier, provider=p, model=m, effort=e))
        with self.lock:
            if self.position < len(self.items):
                raise WorkflowError("The current queue is still running or paused.")
            self.items = entries
            self.position = 0
            self.base_commit = None
            self.paused = self.cancelled = False
            self.default_model, self.default_effort = model, effort
            self.provider, self.worker = provider, worker
            self.resume_locked()

    def resolve(self, action, revision):
        with self.lock:
            if action not in ("retry", "skip"):
                raise WorkflowError("Unknown queue action.")
            if revision != self.revision or self.position == len(self.items):
                raise WorkflowError("The queue has changed. Check its current status.")
            item = self.items[self.position]
            if item.state == "Awaiting changes" and action == "retry":
                item.state, item.detail = "Retry requested", ""
                self.persist_locked()
                return
            if item.state != "Paused":
                raise WorkflowError("The queue has changed. Check its current status.")
            if item.attempt:
                attempts = load_attempts(self.root, item.ticket)
                record = next((record for record, _ in attempts if record["attempt"] == item.attempt), None)
                runtime = read_runtime(attempt_path(self.root, item.ticket, item.attempt))
                if record and record.get("result") is None and runtime and runtime.get("phase") in ("starting", "running"):
                    raise WorkflowError("Worker status is unknown after monitor loss. Review the worker and record its result before retrying or skipping.")
            if action == "skip":
                ticket, _ = load_ticket(self.root, self.items[self.position].ticket)
                if ticket.get("merge") or self.items[self.position].awaiting_review:
                    raise WorkflowError("Finish review and cleanup before advancing the queue.")
                remaining = [entry.ticket for index, entry in enumerate(self.items)
                             if index != self.position and entry.state not in ("Skipped", "Cancelled")]
                self.validate_order(remaining)
                self.items[self.position].state = "Skipped"
                self.position += 1
            else:
                item.dispatch = None
            self.resume_locked()

    def resume_locked(self):
        self.revision = uuid4().hex
        if self.position < len(self.items):
            item = self.items[self.position]
            item.state, item.detail = "Running", ""
        self.persist_locked()
        if self.position < len(self.items) and not self.closed.is_set():
            self.start_thread()

    def start_thread(self):
        if self.thread is None or not self.thread.is_alive() or self.thread_exiting:
            self.thread = Thread(target=self.run, daemon=True)
            self.thread_exiting = False
            self.thread.start()

    def control(self, action, revision):
        with self.lock:
            if revision != self.revision or self.position >= len(self.items):
                raise WorkflowError("The queue has changed. Check its current status.")
            if action == "pause":
                self.paused = True
            elif action == "continue":
                if self.cancelled:
                    raise WorkflowError("This queue was cancelled.")
                self.paused = False
            elif action == "cancel":
                self.cancelled = True
                item = self.items[self.position]
                if not item.dispatch and not item.attempt and not item.awaiting_review:
                    self.items = self.items[:self.position]
                    self.position = len(self.items)
                elif item.awaiting_review:
                    self.items = self.items[:self.position + 1]
                    item.state = "Cancelled"
                    self.position = len(self.items)
                else:
                    self.items = self.items[:self.position + 1]
                    if item.state == "Paused" and item.attempt:
                        runtime = read_runtime(attempt_path(self.root, item.ticket, item.attempt))
                        if runtime and runtime.get("phase") in TERMINAL_HEALTH:
                            item.state = "Cancelled"
                            self.position = len(self.items)
            else:
                raise WorkflowError("Unknown queue action.")
            self.revision = uuid4().hex
            self.persist_locked()
            if action == "continue":
                self.start_thread()

    def update_waiting(self, revision, entries):
        with self.lock:
            if revision != self.revision or self.position >= len(self.items) or self.cancelled:
                raise WorkflowError("The queue has changed. Check its current status.")
            current = self.items[self.position]
            first = self.position + (1 if current.dispatch or current.attempt or current.awaiting_review else 0)
            prefix = self.items[:first]
            ids = [entry.ticket for entry in prefix] + [entry["ticket"] for entry in entries]
            if len(ids) > 100 or len(ids) != len(set(ids)):
                raise WorkflowError("Queue tickets must be distinct and contain at most 100 tickets.")
            self.validate_order([entry.ticket for entry in prefix if entry.state not in ("Skipped", "Cancelled")]
                                + [entry["ticket"] for entry in entries])
            items = []
            for entry in entries:
                provider = entry.get("provider") or self.provider
                model, effort = entry.get("model", ""), entry.get("effort", "")
                self.validate_config(provider, model, effort)
                items.append(QueueItem(entry["ticket"], provider=provider, model=model, effort=effort))
            self.items = prefix + items
            self.revision = uuid4().hex
            self.persist_locked()

    def edit(self, revision, action, identifier, provider="", model="", effort=""):
        with self.lock:
            if revision != self.revision or self.position >= len(self.items):
                raise WorkflowError("The queue has changed. Check its current status.")
            current = self.items[self.position]
            first = self.position + (1 if current.dispatch or current.attempt or current.awaiting_review else 0)
            entries = [asdict(item) for item in self.items[first:]]
            matches = [i for i, item in enumerate(entries) if item["ticket"] == identifier]
            if action == "add":
                entries.append({"ticket": ticket_id(identifier), "provider": provider or self.provider,
                                "model": model if provider else self.default_model,
                                "effort": effort if provider else self.default_effort})
            elif len(matches) != 1:
                raise WorkflowError("Only tickets that have not started can be edited.")
            elif action == "remove":
                entries.pop(matches[0])
            elif action in ("up", "down"):
                index = matches[0]
                target = index + (-1 if action == "up" else 1)
                if not 0 <= target < len(entries):
                    raise WorkflowError("Ticket cannot move further in that direction.")
                entries[index], entries[target] = entries[target], entries[index]
            elif action == "configure":
                entries[matches[0]].update(provider=provider or self.provider, model=model, effort=effort)
            else:
                raise WorkflowError("Unknown queue edit.")
        self.update_waiting(revision, entries)

    def run(self):
        try:
            with monitor_lock(self.root, "board-queue", blocking=True) as queue_fd:
                while not self.closed.is_set():
                    with self.lock:
                        if self.position >= len(self.items):
                            return
                        item = self.items[self.position]
                        held = self.paused and not item.dispatch and not item.awaiting_review
                        if self.cancelled and not item.dispatch and not item.awaiting_review:
                            self.position = len(self.items)
                            self.persist_locked()
                            return
                    if held:
                        self.closed.wait(0.25)
                        continue
                    ticket, _ = load_ticket(self.root, item.ticket)
                    attempts = load_attempts(self.root, item.ticket)
                    latest = attempts[-1][0] if attempts else None
                    if ticket.get("merge"):
                        commit = self.complete_merge(item, ticket["merge"])
                    else:
                        if item.state not in ("Awaiting merge", "Awaiting changes", "Retry requested"):
                            if not item.dispatch or not self.dispatched_result(item, attempts):
                                if latest and latest["result"] == "PASS" and not latest.get("review"):
                                    with self.lock:
                                        item.attempt = latest["attempt"]
                                        self.persist_locked()
                                else:
                                    self.run_ticket(item, queue_fd)
                        with self.lock:
                            if self.cancelled:
                                item.state = "Cancelled"
                                self.position = len(self.items)
                                self.persist_locked()
                                return
                        commit = self.wait_for_merge(item)
                    if commit is None:
                        return
                    if not commit:
                        continue
                    with self.lock:
                        self.base_commit = commit
                        item.state, item.detail = "Done", ""
                        self.position += 1
                        if self.position < len(self.items):
                            self.items[self.position].state = "Waiting" if self.paused else "Running"
                        self.persist_locked()
                        if self.position == len(self.items):
                            return
        except QueueHeld:
            with self.lock:
                self.thread = None
                if self.cancelled and self.position < len(self.items):
                    self.items[self.position].state = "Cancelled"
                    self.position = len(self.items)
                    self.persist_locked()
                if not self.closed.is_set() and not self.cancelled and self.position < len(self.items):
                    self.start_thread()
            return
        except (OSError, ValueError, WorkflowError) as error:
            with self.lock:
                self.thread_exiting = True
                if self.position < len(self.items):
                    item = self.items[self.position]
                    item.state, item.detail = ("Cancelled" if self.cancelled else "Paused"), str(error)
                    if self.cancelled:
                        self.position = len(self.items)
                    try:
                        self.persist_locked()
                    except OSError as save_error:
                        item.detail += f" Queue checkpoint failed: {save_error}"

    def record_merge(self, revision, reference):
        with self.lock:
            if (revision != self.revision or self.position == len(self.items)
                    or self.items[self.position].state != "Awaiting merge"):
                raise WorkflowError("The queue has changed. Check its current status.")
            item = self.items[self.position]
            identifier, attempt = item.ticket, item.attempt
        self.done_command(identifier, reference, attempt)

    def done_command(self, identifier, reference, attempt):
        result = subprocess.run(
            [ROOT / "bb", "--root", self.root, "done", identifier, "--merge-ref", reference,
             "--attempt", str(attempt)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        )
        if result.returncode:
            raise WorkflowError(result.stderr.strip() or f"Could not record merge for {identifier}.")

    def complete_merge(self, item, merge):
        commit = merge.get("commit")
        if not commit:
            raise WorkflowError("This ticket has no verified merge commit for the next worker.")
        with self.lock:
            item.attempt = merge["attempt"]
            item.awaiting_review = True
        if merge.get("cleanup") in ("blocked", "pending"):
            self.done_command(item.ticket, commit, merge["attempt"])
        return commit

    def wait_for_merge(self, item):
        with self.lock:
            if item.state == "Running":
                item.state = "Awaiting merge"
                item.awaiting_review = True
                self.revision = uuid4().hex
                self.persist_locked()
        while not self.closed.is_set():
            with self.lock:
                if self.cancelled:
                    item.state = "Cancelled"
                    self.position = len(self.items)
                    self.persist_locked()
                    return None
                if item.state == "Retry requested":
                    item.state = "Running"
                    item.dispatch = None
                    self.persist_locked()
                    return ""
            ticket, _ = load_ticket(self.root, item.ticket)
            merge = ticket.get("merge")
            if merge:
                if merge.get("cleanup") == "blocked":
                    raise WorkflowError(merge["cleanup_error"])
                if merge.get("cleanup") == "complete" or not merge.get("commit"):
                    return self.complete_merge(item, merge)
            else:
                attempts = load_attempts(self.root, item.ticket)
                if not attempts:
                    raise WorkflowError("The reviewed handoff is missing.")
                latest = attempts[-1][0]
                awaiting = latest["result"] == "PASS" and not latest.get("review")
                state = "Awaiting merge" if awaiting else "Awaiting changes"
                detail = "" if awaiting else "Retry the ticket or wait for its next reviewed handoff."
                with self.lock:
                    if item.state != "Retry requested" and (item.state != state or item.attempt != latest["attempt"]):
                        item.state, item.attempt, item.detail = state, latest["attempt"], detail
                        self.revision = uuid4().hex
                        self.persist_locked()
            self.closed.wait(0.25)
        return None

    def run_ticket(self, item, queue_fd):
        identifier = item.ticket
        ticket, _ = load_ticket(self.root, identifier)
        attempts = load_attempts(self.root, identifier)
        latest = attempts[-1][0] if attempts else None
        if ticket.get("merge") or (latest and latest["result"] == "PASS" and not latest.get("review")):
            raise WorkflowError("Ticket is already done or awaiting review.")
        dependencies = {
            dependency: load_ticket(self.root, dependency)[0]
            for dependency in ticket.get("dependencies", [])
        }
        waiting = pending_dependencies(ticket, dependencies)
        waiting.extend(identifier for identifier, dependency in dependencies.items()
                       if dependency.get("merge") and dependency["merge"].get("cleanup") in ("pending", "blocked"))
        if waiting:
            raise WorkflowError(f"Waiting for merged dependencies: {', '.join(waiting)}.")

        worker_name = (f"worker-{identifier.lower()}-h{latest['attempt'] if latest and latest['result'] is None else (latest['attempt'] + 1 if latest else 1)}"
                       if self.worker == "__auto__" else self.worker)
        provider = item.provider or self.provider
        catalog_entry = self.validate_config(provider, item.model, item.effort)
        _, executable, flags = PROVIDERS[provider]
        command = shutil.which(executable)
        if command is None:
            raise WorkflowError(f"{executable} is unavailable on the Board server's PATH.")
        project = self.root.parent if self.root.name == ".bb" else self.root
        prompt = (
            "Read the guide at BB_GUIDE_PATH, the ticket at BB_TICKET_PATH and the handoff at BB_HANDOFF_PATH. "
            "Work in BB_WORKTREE_PATH on BB_WORKER_BRANCH. "
            "If you need the user to decide something, run \"$BB_CLI_PATH\" ask \"your question\" and wait for the answer before continuing. "
            "Complete the ticket, run its required checks and submit your verdict using BB_CLI_PATH report before exiting. "
            "For a GitHub project, include the full pull request URL in the passing report."
        )
        flags = list(flags)
        if provider == "antigravity":
            flags.remove("-p")
        effort_in_model = False
        if item.model:
            model = item.model
            if provider == "antigravity" and item.effort:
                variant = catalog_entry.get("effort_model_ids", {}).get(item.effort)
                if variant:
                    model, effort_in_model = variant, True
            flags += ["--model", model]
        if item.effort and not effort_in_model:
            flags += ["--effort", item.effort]
        if provider == "antigravity":
            flags.append("-p")
        worker_args = [str(Path(command).absolute()), *flags, prompt]
        if provider == "antigravity":
            worker_args += ["--output-format", "stream-json"]

        with self.lock:
            if (self.closed.is_set() or self.paused or self.cancelled or self.position >= len(self.items)
                    or self.items[self.position] is not item):
                raise QueueHeld()
            item.dispatch = uuid4().hex
            self.persist_locked()
        dispatch = ["--dispatch-id", item.dispatch]
        base = ["--base-commit", self.base_commit] if self.base_commit else []
        if latest and latest["result"] is None:
            sequence = latest["attempt"]
            with self.lock:
                item.attempt = sequence
            existing_runtime = read_runtime(attempt_path(self.root, identifier, sequence))
            if existing_runtime is not None and not worktree_setup_failed(existing_runtime):
                raise WorkflowError(
                    "This handoff already has a monitor record. If the worker has exited without a verdict, "
                    "review its evidence and use bb result before retrying."
                )
            if (latest["worker"] != worker_name or latest.get("provider") not in (None, provider, executable)
                    or latest.get("model") != (item.model or None)
                    or latest.get("effort") != (item.effort or None)):
                raise WorkflowError("This handoff requires its assigned worker or CLI settings. Use bb monitor for it.")
            arguments = ["monitor", *base, *dispatch, identifier, str(sequence)]
        else:
            arguments = ["run", *base, *dispatch, "--provider", provider]
            if item.model:
                arguments += ["--model", item.model]
            if item.effort:
                arguments += ["--effort", item.effort]
            arguments += [identifier, worker_name]

        with self.lock:
            if self.closed.is_set() or self.paused or self.cancelled:
                item.dispatch = None
                self.persist_locked()
                raise QueueHeld()
            monitor = subprocess.Popen(
                [ROOT / "bb", "--root", self.root, *arguments, "--", *worker_args],
                cwd=project, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                start_new_session=True, pass_fds=(queue_fd,),
            )
        with monitor:
            # Publish the handoff link while the worker runs. The dispatch ID is also recoverable on restart.
            while monitor.poll() is None and not self.closed.is_set():
                records = load_attempts(self.root, identifier)
                match = next((record for record, _ in reversed(records)
                              if record.get("queue_dispatch") == item.dispatch), None)
                if match:
                    with self.lock:
                        item.attempt = match["attempt"]
                        self.persist_locked()
                    break
                self.closed.wait(0.05)
            status = monitor.wait()

        if not self.dispatched_result(item, load_attempts(self.root, identifier), status=status):
            raise WorkflowError(f"bb did not start the saved handoff (exit {status}). Check the ticket and monitors.")

    def dispatched_result(self, item, attempts, status=None):
        matches = [record for record, _ in attempts if record.get("queue_dispatch") == item.dispatch]
        if not matches:
            return False
        if len(matches) != 1:
            raise WorkflowError("More than one handoff matches the saved worker launch.")
        attempt = matches[0]
        sequence = attempt["attempt"]
        handoff = attempt_path(self.root, item.ticket, sequence)
        runtime = read_runtime(handoff)
        if runtime is None and attempt["result"] is None:
            return False
        with self.lock:
            item.attempt = sequence
            self.persist_locked()
        if runtime and runtime.get("worktree_error"):
            raise WorkflowError(runtime["worktree_error"])
        verdict = attempt.get("result")
        if verdict in ("FAIL", "BLOCKED"):
            detail = attempt.get("blocker") or attempt.get("summary") or ""
            raise WorkflowError(f"Worker reported {verdict}. {detail}".rstrip())
        phase = (runtime or {}).get("phase")
        if status or phase != "exited" or runtime.get("exit_code") != 0:
            label = TERMINAL_HEALTH.get(phase, ("Monitor did not finish successfully",))[0]
            exit_code = status if status is not None else (runtime or {}).get("exit_code")
            detail = f" (exit {exit_code})" if exit_code is not None else ""
            raise WorkflowError(f"{label}{detail}. Review the handoff and monitor.")
        if verdict != "PASS" or attempt.get("result_source") != "worker":
            raise WorkflowError("The monitor exited without a passing worker verdict. Review the handoff before retrying.")
        if runtime.get("telemetry_error") or runtime.get("telemetry_truncated"):
            with self.lock:
                item.detail = "Worker telemetry is incomplete. Open the handoff for details."
        return True
