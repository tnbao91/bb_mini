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
    "codex": ("Codex", "codex", ("exec", "--json")),
    "claude-code": ("Claude Code", "claude", ("-p", "--verbose", "--output-format", "stream-json")),
    "antigravity": ("Antigravity", "agy", ("-p",)),
}


@dataclass
class QueueItem:
    ticket: str
    state: str = "Waiting"
    attempt: int | None = None
    detail: str = ""
    awaiting_review: bool = False
    dispatch: str | None = None


class BoardQueue:
    def __init__(self, root):
        self.root = root
        self.lock = Lock()
        self.closed = Event()
        self.items = []
        self.position = 0
        self.provider = ""
        self.worker = ""
        self.base_commit = None
        self.revision = uuid4().hex
        self.path = root / ".queue" / "state.json"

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
                                       "Retry requested", "Done", "Skipped"}
                        or (item.dispatch is not None and not re.fullmatch(r"[0-9a-f]{32}", item.dispatch))):
                    raise ValueError
            self.items, self.position = items, position
            self.provider, self.worker = state["provider"], state["worker"]
            self.base_commit, self.revision = state["base_commit"], state["revision"]
        except (KeyError, TypeError, ValueError, WorkflowError) as error:
            raise WorkflowError(f"Invalid saved ticket queue at {self.path}.") from error
        if position < len(items) and items[position].state != "Paused":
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
            )

    def start(self, provider, worker, tickets):
        worker = worker.strip()
        if (provider not in PROVIDERS or not worker or worker.startswith("-")
                or len(worker) > 100 or not worker.isprintable()):
            raise WorkflowError("Select a provider and enter a worker name.")
        if not tickets or len(tickets) > 100 or len(tickets) != len(set(tickets)):
            raise WorkflowError("Select between 1 and 100 distinct tickets.")
        for identifier in tickets:
            load_ticket(self.root, ticket_id(identifier))
        with self.lock:
            if self.position < len(self.items):
                raise WorkflowError("The current queue is still running or paused.")
            self.items = [QueueItem(identifier) for identifier in tickets]
            self.position = 0
            self.base_commit = None
            self.provider, self.worker = provider, worker
            self.resume_locked()

    def resolve(self, action, revision):
        with self.lock:
            if revision != self.revision or self.position == len(self.items):
                raise WorkflowError("The queue has changed. Check its current status.")
            item = self.items[self.position]
            if item.state == "Awaiting changes" and action == "retry":
                item.state, item.detail = "Retry requested", ""
                self.persist_locked()
                return
            if item.state != "Paused":
                raise WorkflowError("The queue has changed. Check its current status.")
            if action == "skip":
                ticket, _ = load_ticket(self.root, self.items[self.position].ticket)
                if ticket.get("merge") or self.items[self.position].awaiting_review:
                    raise WorkflowError("Finish review and cleanup before advancing the queue.")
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
        Thread(target=self.run, daemon=True).start()

    def run(self):
        try:
            with monitor_lock(self.root, "board-queue", blocking=True) as queue_fd:
                while not self.closed.is_set():
                    with self.lock:
                        item = self.items[self.position]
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
                            self.items[self.position].state = "Running"
                        self.persist_locked()
                        if self.position == len(self.items):
                            return
        except (OSError, ValueError, WorkflowError) as error:
            with self.lock:
                if self.position < len(self.items):
                    item = self.items[self.position]
                    item.state, item.detail = "Paused", str(error)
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
        if waiting:
            raise WorkflowError(f"Waiting for merged dependencies: {', '.join(waiting)}.")

        _, executable, flags = PROVIDERS[self.provider]
        command = shutil.which(executable)
        if command is None:
            raise WorkflowError(f"{executable} is unavailable on the Board server's PATH.")
        project = self.root.parent if self.root.name == ".bb" else self.root
        prompt = (
            "Read the guide at BB_GUIDE_PATH, the ticket at BB_TICKET_PATH and the handoff at BB_HANDOFF_PATH. "
            "Work in BB_WORKTREE_PATH on BB_WORKER_BRANCH. "
            "Complete the ticket, run its required checks and submit your verdict using BB_CLI_PATH report before exiting. "
            "For a GitHub project, include the full pull request URL in the passing report."
        )
        worker_args = [str(Path(command).absolute()), *flags, prompt]
        if self.provider == "antigravity":
            worker_args += ["--output-format", "stream-json"]

        with self.lock:
            if self.closed.is_set():
                return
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
            if (latest["worker"] != self.worker or latest.get("provider") not in (None, self.provider, executable)
                    or latest.get("model") or latest.get("effort")):
                raise WorkflowError("This handoff requires its assigned worker or CLI settings. Use bb monitor for it.")
            arguments = ["monitor", *base, *dispatch, identifier, str(sequence)]
        else:
            arguments = ["run", *base, *dispatch, "--provider", self.provider, identifier, self.worker]

        with self.lock:
            if self.closed.is_set():
                return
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
