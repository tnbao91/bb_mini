"""Decide which commit a new attempt starts from, and what to do with the worktrees of earlier attempts."""

import re
import subprocess

from bb_mini.store import TICKET_ID, WorkflowError, attempt_path, load_attempts, load_ticket, passed_attempt, write_lock, write_record
from bb_mini.worktree import ancestor, git, managed_worktree_path, preserve_evidence, project_git, verify_worktree

CURRENT, PREVIOUS = "current", "previous"
PRIVATE_FILE = re.compile(r"^\.env|\.(?:pem|key|p12|pfx|db|sqlite3?)$|secret|credential", re.IGNORECASE)


def find_commit(project, env, *refs):
    """The first of these refs that still exists, as a commit."""
    for ref in filter(None, refs):
        result = git(project, env, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", accepted=(0, 1, 128))
        if result.returncode == 0:
            return result.stdout.strip()
    return None


def own_work(project, env, attempt):
    """The last commit of an attempt that has work to continue, or None."""
    if not attempt.get("worktree") or not attempt.get("base_commit"):
        return None
    tip = find_commit(project, env, f"refs/heads/{attempt['branch']}", attempt.get("worker_head"))
    return tip if tip != attempt["base_commit"] or attempt.get("start_from") == PREVIOUS else None


def passed_work(root, project, env, identifier):
    """The passing attempt of an unmerged ticket and its commit, or None for both."""
    attempt = passed_attempt(load_attempts(root, identifier))
    if not attempt or load_ticket(root, identifier)[0].get("merge"):
        return None, None
    commit = find_commit(project, env, attempt.get("worker_head"), attempt.get("branch") and f"refs/heads/{attempt['branch']}")
    return (attempt, commit) if commit else (None, None)


def default_start(root, project, env, ticket, earlier, *, branch=None):
    if earlier and not branch and own_work(project, env, earlier[-1]):
        return PREVIOUS
    base = ticket.get("starts_from")
    if not base:
        return CURRENT
    merge = load_ticket(root, base)[0].get("merge")
    if not merge:
        return base
    commit = merge.get("commit")
    if commit and not (find_commit(project, env, commit) and ancestor(project, env, commit, "HEAD")):
        raise WorkflowError(f"The current branch does not contain the merge of {base} yet. Update it, then start again.")
    return CURRENT


def resolve_start(root, ticket, earlier, choice=None, *, branch=None):
    """Turn a choice, or the ticket's default, into the commit to start from and what the handoff records about it."""
    project, env = project_git(root)
    choice = choice or default_start(root, project, env, ticket, earlier, branch=branch)
    record = {"start_from": choice}
    if choice == CURRENT:
        return None, record
    if choice == PREVIOUS:
        commit = own_work(project, env, earlier[-1]) if earlier else None
        if not commit:
            raise WorkflowError("The previous attempt has no commits to continue from.")
        # The work still goes to the same branch, whichever one is checked out now.
        return commit, {**record, **{key: earlier[-1][key] for key in ("built_on", "base_ref") if earlier[-1].get(key)}}
    if not TICKET_ID.fullmatch(choice) or choice == ticket["id"]:
        raise WorkflowError(f"Start from {CURRENT}, {PREVIOUS}, or another ticket that has passed.")
    attempt, commit = passed_work(root, project, env, choice)
    if not commit:
        raise WorkflowError(f"{choice} has no passing, unmerged commit to start from.")
    record["built_on"] = {"ticket": choice, "attempt": attempt["attempt"]}
    if attempt.get("base_ref"):
        record["base_ref"] = attempt["base_ref"]
    return commit, record


def made_no_commits(attempt):
    """Whether a finished attempt has nothing to merge, including work it took over from an earlier attempt."""
    return bool(attempt.get("worktree") and attempt.get("worker_head") and attempt["worker_head"] == attempt.get("base_commit")
                and attempt.get("start_from") != PREVIOUS)


def outdated_start(attempt, tickets, attempts):
    """Whether the ticket this attempt was built on has changed since."""
    built_on = attempt.get("built_on")
    if not isinstance(built_on, dict) or built_on.get("ticket") not in tickets:
        return None
    base, sequence = built_on["ticket"], built_on.get("attempt")
    merge = tickets[base].get("merge")
    if merge:
        changed = merge.get("attempt") != sequence
    else:
        latest = attempts[base][-1][0] if attempts.get(base) else {}
        changed = latest.get("attempt") != sequence or bool(latest.get("review"))
    return f"This work was built on {base} H-{sequence}, which has changed since. Check that it still fits." if changed else None


def folder_size(paths):
    try:
        result = subprocess.run(["du", "-skc", "--", *paths], capture_output=True, text=True, timeout=5, check=False)
        return int(result.stdout.splitlines()[-1].split()[0]) * 1024
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def start_options(root, identifier):
    """What the Run dialog offers for this ticket, with the default first."""
    ticket, _ = load_ticket(root, identifier)
    earlier = [attempt for attempt, _ in load_attempts(root, identifier)]
    project, env = project_git(root)
    default = default_start(root, project, env, ticket, earlier)
    name = git(project, env, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    options = {CURRENT: "Current commit" if name == "HEAD" else f"{name} (current branch)"}
    if earlier and own_work(project, env, earlier[-1]):
        options[PREVIOUS] = f"H-{earlier[-1]['attempt']} (continue its work)"
    for path in sorted((root / "handoffs").iterdir()):
        if path.name == identifier or not TICKET_ID.fullmatch(path.name):
            continue
        try:
            attempt, _ = passed_work(root, project, env, path.name)
        except WorkflowError:
            continue  # An unreadable ticket is reported on the Board and cannot be a starting point.
        if attempt:
            options[path.name] = f"{path.name} H-{attempt['attempt']} (passed, not merged)"
    if default not in options:
        raise WorkflowError(f"{default} has no passing, unmerged commit to start from.")
    base = ticket.get("starts_from")
    trees = [managed_worktree_path(root, attempt) for attempt in earlier if attempt.get("worktree")]
    trees = [path for path in trees if path.is_dir()]
    cleanup = None
    if trees:
        ignored = {line[3:] for path in trees for line in git(path, env, "status", "--porcelain", "--ignored").stdout.splitlines()
                   if line.startswith("!!")}
        cleanup = {"names": [path.name for path in trees], "bytes": folder_size(trees), "ignored": sorted(ignored),
                   "private": any(PRIVATE_FILE.search(name.rstrip("/").rsplit("/", 1)[-1]) for name in ignored)}
    return {"options": [{"value": value, "label": options[value]} for value in sorted(options, key=lambda value: value != default)],
            "needs": base if base in options else None, "cleanup": cleanup}


def clean_earlier_worktrees(root, identifier, sequence):
    """Remove the worktrees of attempts before this one. Uncommitted work and commits found nowhere else are kept."""
    project, env = project_git(root)
    for attempt, _ in load_attempts(root, identifier):
        if attempt["attempt"] >= sequence or not attempt.get("worktree"):
            continue
        changes = {}
        try:
            path, branch = managed_worktree_path(root, attempt), attempt["branch"]
            ref = f"refs/heads/{branch}"
            if path.exists():
                verify_worktree(project, path, branch, env)
                if git(path, env, "status", "--porcelain", "--untracked-files=all").stdout:
                    raise WorkflowError("it has uncommitted changes.")
                changes.update(preserve_evidence(root, attempt, path))
                # A session of its own lets Git finish if the monitor is stopped meanwhile.
                git(project, env, "worktree", "remove", "--", path, start_new_session=True)
            changes["worktree_removed"] = True
            tip = find_commit(project, env, ref)
            if tip:
                holders = git(project, env, "for-each-ref", "--format=%(refname)", f"--contains={tip}", "refs/heads").stdout.split()
                if set(holders) - {ref}:
                    git(project, env, "update-ref", "-d", ref, tip)
                else:
                    changes["kept_branch"] = branch
        except (OSError, WorkflowError) as error:
            changes["cleanup_note"] = f"The worktree of H-{attempt['attempt']} was kept: {error}"
        with write_lock(root):
            current, body = next(item for item in load_attempts(root, identifier) if item[0]["attempt"] == attempt["attempt"])
            current.pop("cleanup_note", None)
            current.update(changes)
            write_record(attempt_path(root, identifier, attempt["attempt"]), current, body)
