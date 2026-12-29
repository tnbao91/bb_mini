"""Find why a ticket cannot move on: loops, cancelled or missing tickets, and merges that nobody recorded."""

from contextlib import suppress
from functools import lru_cache
import json
import subprocess

from bb_mini.cleanup import forget_deleted_branches
from bb_mini.start import FETCH_AGAIN_SECONDS, find_commit, made_no_commits, refresh, remote_branch
from bb_mini.store import (
    ROOT, WorkflowError, atomic_write, load_project_records, load_ticket, monitor_lock, passed_attempt, ticket_path,
)
from bb_mini.worktree import ancestor, git, merged_content, project_git

SEARCH_LIMIT = 200  # Commits of the main branch searched for a squash merge.


def needed_tickets(ticket):
    return list(dict.fromkeys([*ticket.get("dependencies", []), *filter(None, [ticket.get("starts_from")])]))


def waiting_tickets(tickets):
    """For each ticket, the open tickets that need it directly, and the number that wait for it directly or through others."""
    direct = {identifier: [] for identifier in tickets}
    for identifier, ticket in tickets.items():
        if not ticket.get("merge") and not ticket.get("cancelled"):
            for needed in needed_tickets(ticket):
                direct.setdefault(needed, []).append(identifier)
    totals = {}
    for identifier in tickets:
        seen, following = set(), list(direct[identifier])
        while following:
            if (other := following.pop()) not in seen:
                seen.add(other)
                following.extend(direct[other])
        totals[identifier] = len(seen - {identifier})
    return direct, totals


def refuse_loop(root, ticket):
    """Refuse a ticket that would wait for itself, directly or through others."""
    for needed in needed_tickets(ticket):
        seen, open_tickets = set(), [needed]
        while open_tickets:
            identifier = open_tickets.pop()
            if identifier == ticket["id"]:
                raise WorkflowError(f"{ticket['id']} cannot wait for {needed}, which waits for {ticket['id']}.")
            if identifier in seen or not ticket_path(root, identifier).exists():
                continue
            seen.add(identifier)
            other = load_ticket(root, identifier)[0]
            if not other.get("merge"):
                open_tickets.extend(needed_tickets(other))


@lru_cache(maxsize=512)
def merge_commit(root, head, tip):
    """The commit that brought a worker's commit into a branch by merge, squash or fast-forward, or None."""
    project, env = project_git(root)
    base = git(project, env, "merge-base", head, tip, accepted=(0, 1)).stdout.strip()
    if not base:
        return None
    mainline = git(project, env, "rev-list", "--first-parent", f"{base}..{tip}").stdout.split()
    if base == head:
        after = set(git(project, env, "rev-list", "--ancestry-path", f"{head}..{tip}").stdout.split())
        first = next((commit for commit in reversed(mainline) if commit in after), None)
        return first if first and not ancestor(project, env, head, f"{first}^1") else head
    # A squash or rebase leaves nothing more to merge, although the commits differ.
    tree = git(project, env, "merge-tree", "--write-tree", tip, head, accepted=(0, 1, 129))
    if tree.returncode or tree.stdout.strip() != git(project, env, "rev-parse", f"{tip}^{{tree}}").stdout.strip():
        return None
    return next((commit for commit in reversed(mainline[-SEARCH_LIMIT:]) if merged_content(project, env, head, commit)
                 and git(project, env, "diff", "--quiet", f"{commit}^1", commit, accepted=(0, 1)).returncode), None)


def awaiting_merge(tickets, attempts):
    """The passing attempt of every open ticket that has commits to merge."""
    waiting = {}
    for identifier, ticket in tickets.items():
        attempt = passed_attempt(attempts.get(identifier))
        if (attempt and not ticket.get("merge") and not ticket.get("cancelled") and attempt.get("worktree")
                and attempt.get("worker_head") and attempt.get("base_ref") and not made_no_commits(attempt)):
            waiting[identifier] = attempt
    return waiting


def unrecorded_merges(root, tickets, attempts):
    """Passed tickets whose work is already in their target branch, with the commit to record."""
    waiting = awaiting_merge(tickets, attempts)
    if not waiting:
        return {}
    found, tips = {}, {}
    try:
        project, env = project_git(root)
        for identifier, attempt in waiting.items():
            ref = attempt["base_ref"]
            if ref not in tips:
                remote = remote_branch(project, env, ref)
                tips[ref] = [tip for tip in (find_commit(project, env, ref), remote and find_commit(project, env, remote[0])) if tip]
            head = find_commit(project, env, attempt["worker_head"])
            commit = next(filter(None, (merge_commit(root, head, tip) for tip in tips[ref])), None) if head else None
            if commit:
                found[identifier] = commit
    except (OSError, WorkflowError):
        pass  # Only a hint: the Board must load without it.
    return found


def refusals_path(root):
    return root / ".monitor-locks" / "merge-refusals.json"


def merge_refusals(root):
    """Why merges that were found could not be recorded, by ticket."""
    try:
        refusals = json.loads(refusals_path(root).read_text(encoding="utf-8"))
        return refusals if isinstance(refusals, dict) else {}
    except (OSError, ValueError):
        return {}


def record_merges(root, identifiers=None, *, max_age=FETCH_AGAIN_SECONDS, accepted=()):
    """Fetch, then record finished merges with every check of bb done. Returns the tickets tried and any refusal."""
    with monitor_lock(root, "record-merges", blocking=True):
        records, attempts, _ = load_project_records(root)
        tickets = {key: ticket for key, (ticket, _) in records.items() if identifiers is None or key in identifiers}
        waiting = awaiting_merge(tickets, attempts)
        refusals = {key: value for key, value in merge_refusals(root).items() if identifiers is not None and key not in tickets}
        tried = {}
        if waiting:
            with suppress(OSError, WorkflowError):
                project, env = project_git(root)
                for ref in {attempt["base_ref"] for attempt in waiting.values()}:
                    if find_commit(project, env, ref):
                        refresh(root, project, env, ref, max_age=max_age)
        for identifier, commit in unrecorded_merges(root, tickets, attempts).items():
            command = [ROOT / "bb", "--root", root, "done", identifier, "--merge-ref", commit, "--attempt", str(waiting[identifier]["attempt"]),
                       *(f"--allow-failed-check={name}" for name in accepted)]
            try:
                # In a session of its own, a cleanup that has begun can finish when the Board stops.
                done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300, check=False,
                                      start_new_session=True)
                error = done.stderr.strip().removeprefix("Error: ") or "bb done failed."
            except (OSError, subprocess.SubprocessError) as problem:
                error = str(problem)
            # A blocked cleanup is shown on the ticket; its merge is recorded all the same.
            tried[identifier] = None if load_ticket(root, identifier)[0].get("merge") else error
        if recorded := [key for key, error in tried.items() if not error]:
            forget_deleted_branches(root, recorded)
        refusals.update({key: error for key, error in tried.items() if error})
        atomic_write(refusals_path(root), json.dumps(refusals))
        return tried
