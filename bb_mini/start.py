"""Decide which commit a new attempt starts from, and what to do with the worktrees of earlier attempts."""

from contextlib import suppress
import json
import os
import re
import signal
import subprocess
import sys
from time import time

from bb_mini.github import merged_pull
from bb_mini.store import (
    TICKET_ID, WorkflowError, atomic_write, attempt_path, load_attempts, load_ticket, monitor_lock, passed_attempt, ticket_path, write_lock,
    write_record,
)
from bb_mini.worktree import ancestor, git, managed_worktree_path, preserve_evidence, project_git, resolve_commit, verify_worktree

MAIN, CURRENT, PREVIOUS = "main", "current", "previous"
LOCAL, REMOTE = "local", "remote"  # The two sides of a main branch that has diverged from its remote.
FETCH_SECONDS, FETCH_AGAIN_SECONDS = 15, 30
MENTION = re.compile(rf"(?<![A-Za-z0-9-]){TICKET_ID.pattern}(?![A-Za-z0-9])")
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


def unmerged_work(root, project, env, identifier):
    """The last attempt of an open ticket with its commit and state, or None for each. Work that did not pass counts if it has commits:
    a ticket can repair what keeps another one from passing."""
    attempts, ticket = load_attempts(root, identifier), load_ticket(root, identifier)[0]
    if not attempts or attempts[-1][0]["result"] is None or ticket.get("merge") or ticket.get("cancelled"):
        return None, None, None
    attempt = attempts[-1][0]
    if passed_attempt(attempts):
        commit = find_commit(project, env, attempt.get("worker_head"), attempt.get("branch") and f"refs/heads/{attempt['branch']}")
        state = "passed"
    else:
        commit = own_work(project, env, attempt)
        state = {"PASS": "changes requested", "FAIL": "failed", "BLOCKED": "blocked"}[attempt["result"]]
    return (attempt, commit, state) if commit else (None, None, None)


def main_branch(project, env):
    """The repository's main branch, as a full local ref, or None when it cannot be told."""
    prefix = "refs/remotes/origin/"
    remote = git(project, env, "symbolic-ref", "--quiet", f"{prefix}HEAD", accepted=(0, 1)).stdout.strip()
    names = [remote.removeprefix(prefix)] if remote else ["main", "master"]
    return next((ref for name in names if find_commit(project, env, ref := f"refs/heads/{name}")), None)


def remote_branch(project, env, ref):
    """The remote-tracking ref of a local branch, its remote, and its name there; or None."""
    fields = "%(upstream)%09%(upstream:remotename)%09%(upstream:remoteref)"
    upstream, _, source = git(project, env, "for-each-ref", f"--format={fields}", ref).stdout.strip().partition("\t")
    remote, _, name = source.partition("\t")
    if upstream.startswith("refs/remotes/") and name:
        return upstream, remote, name
    guess = f"refs/remotes/origin/{ref.removeprefix('refs/heads/')}"
    return (guess, "origin", ref) if find_commit(project, env, guess) else None


def refresh(root, project, env, ref, *, max_age=FETCH_AGAIN_SECONDS):
    """Fetch a branch without touching the user's branches or files. Returns a warning if that was not possible."""
    source = remote_branch(project, env, ref) if ref else None
    if not source:
        return None
    with monitor_lock(root, "fetch", blocking=True):
        # The dialog, the assignment and the monitor each ask within seconds, so they share one answer.
        marker = root / ".monitor-locks" / "fetched.json"
        try:
            last = json.loads(marker.read_text(encoding="utf-8"))
            if last["ref"] == ref and 0 <= time() - last["at"] < max_age:
                return last["warning"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        # Without a terminal, Git and SSH fail instead of asking for a password.
        process = subprocess.Popen(["git", "-C", project, "fetch", "--quiet", "--no-tags", source[1], f"+{source[2]}:{source[0]}"],
                                   env={**env, "GIT_TERMINAL_PROMPT": "0"}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            fetched = process.wait(timeout=FETCH_SECONDS) == 0
        except subprocess.TimeoutExpired:
            fetched = False
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        name = ref.removeprefix("refs/heads/")
        warning = None if fetched else f"Could not fetch {name} from {source[1]}, so it may be outdated."
        atomic_write(marker, json.dumps({"ref": ref, "at": time(), "warning": warning}))
        return warning


def main_sides(project, env, ref):
    """The commits of the main branch here and on its remote, and which one has all the work: MAIN's commit, or None."""
    local, source = resolve_commit(project, env, ref), remote_branch(project, env, ref)
    remote = find_commit(project, env, source[0]) if source else None
    if not remote or ancestor(project, env, remote, local):
        return local, remote, local
    return local, remote, remote if ancestor(project, env, local, remote) else None


def is_open(root, identifier):
    if not ticket_path(root, identifier).exists():
        return False
    ticket = load_ticket(root, identifier)[0]
    return not ticket.get("merge") and not ticket.get("cancelled")


def undeclared_tickets(root, ticket, body):
    """Unfinished tickets that the description names without a declared dependency."""
    description = re.search(r"^## Description\n(.*?)(?=^## |\Z)", body, re.MULTILINE | re.DOTALL)
    known = {ticket["id"], ticket.get("starts_from"), *ticket.get("dependencies", [])}
    named = dict.fromkeys(MENTION.findall(description[1] if description else ""))
    return [name for name in named if name not in known and is_open(root, name)]


def missing_merges(root, project, env, ticket, commit, *, built_on=None):
    """The merged tickets this one needs whose merge is not in the commit."""
    missing = []
    for needed in dict.fromkeys([*ticket.get("dependencies", []), *filter(None, [ticket.get("starts_from")])]):
        merge = load_ticket(root, needed)[0].get("merge") or {}
        merged = merge.get("commit")  # Only a verified merge has a commit.
        if merged and not merge.get("no_changes") and needed != built_on:
            merged = find_commit(project, env, merged)
            if not merged or not ancestor(project, env, merged, commit):
                missing.append(needed)
    return missing


def default_start(root, project, env, ticket, earlier, *, branch=None):
    if earlier and not branch and own_work(project, env, earlier[-1]):
        return PREVIOUS
    base = ticket.get("starts_from")
    if base and not load_ticket(root, base)[0].get("merge"):
        return base
    return MAIN if main_branch(project, env) else CURRENT


def locate_start(root, project, env, ticket, earlier, choice):
    """The commit of a starting point, and what the handoff records about it."""
    record = {"start_from": choice}
    if choice == CURRENT:
        return resolve_commit(project, env, "HEAD"), record
    if choice in (MAIN, LOCAL, REMOTE):
        ref = main_branch(project, env)
        if not ref:
            raise WorkflowError("Cannot tell which branch is the main one. Use --start-from current.")
        local, remote, complete = main_sides(project, env, ref)
        commit = {MAIN: complete, LOCAL: local, REMOTE: remote}[choice]
        if not commit:
            name = ref.removeprefix("refs/heads/")
            raise WorkflowError(f"{name} here and on its remote each have commits that the other lacks. Combine them, or choose "
                                f"--start-from {LOCAL} or --start-from {REMOTE}." if choice == MAIN else f"{name} has no remote branch.")
        return commit, {**record, "base_ref": ref}
    if choice == PREVIOUS:
        commit = own_work(project, env, earlier[-1]) if earlier else None
        if not commit:
            raise WorkflowError("The previous attempt has no commits to continue from.")
        # The work still goes to the same branch, whichever one is checked out now.
        return commit, {**record, **{key: earlier[-1][key] for key in ("built_on", "base_ref") if earlier[-1].get(key)}}
    if not TICKET_ID.fullmatch(choice) or choice == ticket["id"]:
        raise WorkflowError(f"Start from {MAIN}, {CURRENT}, {PREVIOUS}, or another ticket with commits that are not merged.")
    attempt, commit, _ = unmerged_work(root, project, env, choice)
    if not commit:
        raise WorkflowError(f"{choice} has no unmerged commit to start from.")
    record["built_on"] = {"ticket": choice, "attempt": attempt["attempt"]}
    if attempt.get("base_ref"):
        record["base_ref"] = attempt["base_ref"]
    return commit, record


def resolve_start(root, ticket, earlier, choice=None, *, branch=None):
    """Turn a choice, or the ticket's default, into a starting point that has the code of every merged ticket it needs."""
    project, env = project_git(root)
    warning = refresh(root, project, env, main_branch(project, env))
    if warning:
        print(warning, file=sys.stderr)
    selected = choice or default_start(root, project, env, ticket, earlier, branch=branch)
    commit, record = locate_start(root, project, env, ticket, earlier, selected)
    existing = find_commit(project, env, f"refs/heads/{branch}") if branch and not choice and selected in (MAIN, CURRENT) else None
    if existing:  # An assigned branch that already exists is its own starting point.
        commit = existing
        if record.get("base_ref") == f"refs/heads/{branch}":
            del record["base_ref"]
    missing = missing_merges(root, project, env, ticket, commit, built_on=(record.get("built_on") or {}).get("ticket"))
    if missing:
        raise WorkflowError(f"The starting point does not contain the merge of {', '.join(missing)}. "
                            "Update that branch, or choose another one with --start-from.")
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
        changed = latest.get("attempt") != sequence or bool(latest.get("review") or tickets[base].get("cancelled"))
    return f"This work was built on {base} H-{sequence}, which has changed since. Check that it still fits." if changed else None


def folder_size(paths):
    if not paths:
        return None
    try:
        result = subprocess.run(["du", "-skc", "--", *paths], capture_output=True, text=True, timeout=5, check=False)
        return int(result.stdout.splitlines()[-1].split()[0]) * 1024
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def worktree_cleanup(root, project, env, attempts):
    """The worktrees that these attempts left, with what deleting them removes; or None."""
    trees = [managed_worktree_path(root, attempt) for attempt in attempts if attempt.get("worktree")]
    trees = [path for path in trees if path.is_dir()]
    if not trees:
        return None
    ignored = {line[3:] for path in trees for line in git(path, env, "status", "--porcelain", "--ignored").stdout.splitlines()
               if line.startswith("!!")}
    return {"names": [path.name for path in trees], "bytes": folder_size(trees), "ignored": sorted(ignored),
            "private": any(PRIVATE_FILE.search(name.rstrip("/").rsplit("/", 1)[-1]) for name in ignored)}


def start_options(root, identifier):
    """What the Run dialog offers for this ticket, with the default first."""
    ticket, body = load_ticket(root, identifier)
    earlier = [attempt for attempt, _ in load_attempts(root, identifier)]
    project, env = project_git(root)
    ref = main_branch(project, env)
    warning = refresh(root, project, env, ref)
    default = default_start(root, project, env, ticket, earlier)
    name = git(project, env, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    main = (ref or "").removeprefix("refs/heads/")
    options, unproven = {}, []
    if ref:
        options = {MAIN: main} if main_sides(project, env, ref)[2] else {LOCAL: f"{main} (this computer)", REMOTE: f"{main} (remote)"}
        if default == MAIN and MAIN not in options:
            default = None
            warning = f"{main} here and on its remote each have commits that the other lacks. Choose one."
    if name != main:
        options[CURRENT] = "Current commit" if name == "HEAD" else f"{name} (current branch)"
    if earlier and own_work(project, env, earlier[-1]):
        options[PREVIOUS] = f"H-{earlier[-1]['attempt']} (continue its work)"
    for path in sorted((root / "handoffs").iterdir()):
        if path.name == identifier or not TICKET_ID.fullmatch(path.name):
            continue
        try:
            attempt, _, state = unmerged_work(root, project, env, path.name)
        except WorkflowError:
            continue  # An unreadable ticket is reported on the Board and cannot be a starting point.
        if attempt:
            options[path.name] = f"{path.name} H-{attempt['attempt']} ({state}, not merged)"
            if state != "passed":
                unproven.append(path.name)
    if default and default not in options:
        raise WorkflowError(f"{default} has no unmerged commit to start from.")
    undeclared = undeclared_tickets(root, ticket, body)
    named = [name for name in undeclared if name in options]
    if named and default in (MAIN, CURRENT):
        default = None  # The description can mean their work, and only the user knows that.
    missing = {}
    for value in options:
        commit, record = locate_start(root, project, env, ticket, earlier, value)
        missing[value] = missing_merges(root, project, env, ticket, commit, built_on=(record.get("built_on") or {}).get("ticket"))
    base = ticket.get("starts_from")
    cleanup = worktree_cleanup(root, project, env, earlier)
    return {"options": [{"value": value, "label": options[value], "missing": missing[value]}
                        for value in sorted(options, key=lambda value: (value != default, value not in named))],
            "default": default, "needs": base if base in options else None, "warning": warning,
            "undeclared": undeclared, "unproven": unproven, "cleanup": cleanup}


def in_target(root, project, env, attempt, commit, *, max_age=FETCH_AGAIN_SECONDS):
    """Whether the remote has this work in its target branch, and why that is not known. The user's own branches can be old."""
    ref = attempt.get("base_ref") or main_branch(project, env)
    if not ref:
        return False, None
    warning = refresh(root, project, env, ref, max_age=max_age)
    source = remote_branch(project, env, ref)
    tip = find_commit(project, env, source[0]) if source else None
    if tip and ancestor(project, env, commit, tip):
        return True, None
    try:
        return merged_pull(project, env, ref, attempt["branch"], commit), warning
    except WorkflowError as error:
        return False, warning or str(error)


def clean_earlier_worktrees(root, identifier, sequence):
    """Remove the worktrees of attempts before this one. Uncommitted work and commits found nowhere else are kept."""
    project, env = project_git(root)
    for attempt, _ in load_attempts(root, identifier):
        if attempt["attempt"] >= sequence or not attempt.get("worktree"):
            continue
        changes, cleared = {}, set()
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
                merged, unknown = (True, None) if set(holders) - {ref} else in_target(root, project, env, attempt, tip, max_age=0)
                if merged:
                    git(project, env, "update-ref", "-d", ref, tip)
                else:
                    changes.update(kept_branch=branch, kept_reason=f"bb_mini could not make sure that its commits are merged. {unknown}" if unknown
                                   else "It has commits that are not merged.")
            cleared = {"kept_branch", "kept_reason"} - changes.keys()
        except (OSError, WorkflowError) as error:
            changes["cleanup_note"] = f"The worktree of H-{attempt['attempt']} was kept: {error}"
        with write_lock(root):
            current, body = next(item for item in load_attempts(root, identifier) if item[0]["attempt"] == attempt["attempt"])
            for key in ("cleanup_note", *cleared):
                current.pop(key, None)
            current.update(changes)
            write_record(attempt_path(root, identifier, attempt["attempt"]), current, body)
