"""What finished tickets leave behind: worktrees on this computer and branches on GitHub."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
import re
import subprocess
from threading import Thread

from bb_mini.github import REMOTE, github_json
from bb_mini.start import clean_earlier_worktrees, in_target, worktree_cleanup
from bb_mini.store import (
    ROOT, WorkflowError, attempt_path, load_attempts, load_project_records, load_ticket, monitor_lock, passed_attempt, ticket_path, write_lock, write_record,
)
from bb_mini.worktree import ancestor, git, project_git


def finished(ticket):
    return bool(ticket.get("merge") or ticket.get("cancelled"))


def kept_worktrees(root, ticket, attempts):
    """The worktrees that a finished ticket still has."""
    if not ticket.get("cancelled") and (ticket.get("merge") or {}).get("cleanup") not in ("blocked", "pending"):
        return []
    return [path for attempt, _ in attempts if attempt.get("worktree") and (path := root / attempt["worktree"]).is_dir()]


def own_branch(identifier, attempt):
    """The branch of an attempt if bb_mini named it. A branch from --branch belongs to the user."""
    branch = attempt.get("branch") or ""
    return branch if re.fullmatch(rf"(?:.*[-/])?{re.escape(identifier)}[-/]H-{attempt['attempt']}(?:-\d+)?", branch) else None


def local_branches(root, project, env, tickets, attempts):
    """The branches on this computer that finished tickets left without a worktree, with their commits."""
    lines = git(project, env, "for-each-ref", "--format=%(refname:lstrip=2)%09%(objectname)%09%(worktreepath)", "refs/heads").stdout.splitlines()
    here = {name: commit for name, commit, tree in (line.split("\t") for line in lines) if not tree or not Path(tree).exists()}
    found = {}
    for identifier in filter(lambda key: finished(tickets[key]), tickets):
        for attempt, _ in attempts.get(identifier, []):
            branch = own_branch(identifier, attempt)
            if branch in here and attempt.get("worktree") and not (root / attempt["worktree"]).exists():
                found.setdefault(identifier, []).append({"name": branch, "commit": here[branch], "attempt": attempt})
    return found


def github_branches(project, env, tickets, attempts):
    """The branches of each ticket that Git last saw on GitHub, with their commits. This does not use the network."""
    lines = git(project, env, "for-each-ref", "--format=%(refname:lstrip=2) %(objectname)", "refs/remotes").stdout.splitlines()
    tracked, remotes, found = dict(line.split() for line in lines), {}, {}
    for identifier in tickets:
        for attempt, _ in attempts.get(identifier, []):
            branch = own_branch(identifier, attempt)
            if not branch:
                continue
            base = (attempt.get("base_ref") or "").removeprefix("refs/heads/")
            if base not in remotes:
                name = (git(project, env, "config", "--get", f"branch.{base}.remote", accepted=(0, 1)).stdout.strip() if base else "") or "origin"
                url = REMOTE.fullmatch(git(project, env, "config", "--get", f"remote.{name}.url", accepted=(0, 1)).stdout.strip())
                remotes[base] = (name, url[1]) if url else None
            if remotes[base] and (commit := tracked.get(f"{remotes[base][0]}/{branch}")):
                found.setdefault(identifier, []).append({"name": branch, "commit": commit, "remote": remotes[base][0], "repository": remotes[base][1],
                                                         "base": base, "attempt": attempt})
    return found


def remembered_branches(root, tickets, attempts):
    """The branches that finished tickets left, as {ticket: {"github": names, "local": {name: reason}}}; or nothing if Git cannot tell."""
    done = {identifier: ticket for identifier, ticket in tickets.items() if finished(ticket)}
    if not any(attempt.get("worktree") for identifier in done for attempt, _ in attempts.get(identifier, [])):
        return {}
    try:
        project, env = project_git(root)
        remote, local = github_branches(project, env, done, attempts), local_branches(root, project, env, done, attempts)
        return {key: {"github": [item["name"] for item in remote.get(key, [])],
                      "local": {item["name"]: item["attempt"].get("kept_reason") or "" for item in local.get(key, [])}} for key in {*remote, *local}}
    except (OSError, WorkflowError):
        return {}


def open_pulls(project, env, repository):
    return github_json(project, env, "pr", "list", "--repo", repository, "--state", "open", "--limit", "1000", "--json",
                       "number,headRefName,baseRefName,isCrossRepository")


def network_git(project, env, *args):
    try:
        return subprocess.run(["git", "-C", project, *args], env={**env, "GIT_TERMINAL_PROMPT": "0"}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace", timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise WorkflowError("Could not reach GitHub.") from error


def branch_tips(project, env, remote):
    answer = network_git(project, env, "ls-remote", "--heads", remote)
    if answer.returncode:
        raise WorkflowError("Could not read the branches on GitHub.")
    return {ref.removeprefix("refs/heads/"): commit for commit, _, ref in (line.partition("\t") for line in answer.stdout.splitlines())}


def live_branches(project, env, tickets, attempts):
    """The branches that are on GitHub now, with their latest commits. Git here forgets those that somebody deleted there."""
    found = github_branches(project, env, tickets, attempts)
    tips = {remote: branch_tips(project, env, remote) for remote in {item["remote"] for items in found.values() for item in items}}
    for items in found.values():
        for item in items[:]:
            if commit := tips[item["remote"]].get(item["name"]):
                item["commit"] = commit
            else:
                git(project, env, "update-ref", "-d", f"refs/remotes/{item['remote']}/{item['name']}")
                items.remove(item)
    return found


def forget_deleted_branches(root, identifiers):
    """GitHub can delete the branch of a merge itself. The Board must not show it then."""
    with suppress(OSError, WorkflowError):
        live_branches(*project_git(root), identifiers, {key: load_attempts(root, key) for key in identifiers})


def contained(project, env, commit, *places):
    for place in filter(None, places):
        with suppress(WorkflowError):  # A commit or a place that does not exist here proves nothing.
            if ancestor(project, env, commit, place):
                return True
    return False


def is_merged(root, project, env, ticket, branch):
    merge, attempt = ticket.get("merge") or {}, branch["attempt"]
    if contained(project, env, branch["commit"], None if merge.get("no_changes") else merge.get("worker_head"), attempt.get("base_ref")):
        return True
    with suppress(OSError, WorkflowError):
        return in_target(root, project, env, attempt, branch["commit"])[0]
    return False


def describe_branch(root, project, env, ticket, attempts, branch, pulls):
    return {"name": branch["name"], "commit": branch["commit"], "merged": is_merged(root, project, env, ticket, branch),
            # A merge of the reviewed work also merges this branch.
            "accepted": contained(project, env, branch["commit"], (passed_attempt(attempts) or {}).get("worker_head")),
            "closes": next((pull["number"] for pull in pulls if pull["headRefName"] == branch["name"] and not pull["isCrossRepository"]), None),
            "used": next((pull["number"] for pull in pulls if pull["baseRefName"] == branch["name"]), None)}


def cleanup_options(root, identifier=None):
    """What the user can delete for one ticket, or for all finished tickets."""
    records, attempts, _ = load_project_records(root)
    # A ticket with a handoff that nobody can read is reported on the Board, and has no attempts here.
    tickets = {key: ticket for key, (ticket, _) in records.items() if key in attempts and (key == identifier or identifier is None and finished(ticket))}
    if identifier and identifier not in tickets:
        raise WorkflowError(f"{identifier} no longer exists.")
    if not any(attempt.get("worktree") for key in tickets for attempt, _ in attempts[key]):
        return {"tickets": [], "warning": None}
    project, env = project_git(root)

    def trees(key):
        if finished(tickets[key]) and not kept_worktrees(root, tickets[key], attempts[key]):
            return None
        with suppress(OSError, WorkflowError):
            return worktree_cleanup(root, project, env, [attempt for attempt, _ in attempts[key]])
        return None

    with ThreadPoolExecutor(4) as pool:
        found = dict(zip(tickets, pool.map(trees, tickets), strict=True))
    branches, pulls, warning = {}, {}, None
    try:
        branches = live_branches(project, env, tickets, attempts)
        pulls = {repository: open_pulls(project, env, repository) for repository in {item["repository"] for items in branches.values() for item in items}}
    except (OSError, WorkflowError) as error:
        # Without the pull requests, a deletion can close one that nobody knows about.
        branches, warning = {}, f"bb_mini cannot show the branches on GitHub. {error}"
    local, rows = local_branches(root, project, env, tickets, attempts), []
    for key, ticket in tickets.items():
        items = [describe_branch(root, project, env, ticket, attempts[key], item, pulls[item["repository"]]) for item in branches.get(key, [])]
        here = [{"name": item["name"], "commit": item["commit"], "merged": is_merged(root, project, env, ticket, item)} for item in local.get(key, [])]
        if found[key] or items or here:
            merge = ticket.get("merge") or {}
            rows.append({"ticket": key, "title": ticket["title"], "cancelled": bool(ticket.get("cancelled")), "worktrees": found[key], "branches": items, "local": here,
                         "error": None if merge.get("only_ignored_files") else merge.get("cleanup_error")})
    return {"tickets": rows, "warning": warning}


def delete_local_branches(root, project, env, identifier, names):
    """Delete branches on this computer that still have the commit that the user saw. Returns the reasons why some of them stay."""
    notes = []
    try:
        with monitor_lock(root, identifier):
            attempts = load_attempts(root, identifier)
            tickets = {identifier: load_ticket(root, identifier)[0]}
            for item in local_branches(root, project, env, tickets, {identifier: attempts}).get(identifier, []):
                name, sequence = item["name"], item["attempt"]["attempt"]
                if name not in names:
                    continue
                if item["commit"] != names[name]:
                    notes.append(f"bb_mini kept the branch {name} on this computer, because it has new commits.")
                    continue
                git(project, env, "update-ref", "-d", f"refs/heads/{name}", item["commit"])
                with write_lock(root):
                    attempt, body = next(entry for entry in load_attempts(root, identifier) if entry[0]["attempt"] == sequence)
                    if attempt.pop("kept_branch", None):
                        attempt.pop("kept_reason", None)
                        write_record(attempt_path(root, identifier, sequence), attempt, body)
    except (OSError, WorkflowError) as error:
        notes.append(f"bb_mini could not delete the branches of {identifier} on this computer. {error}")
    return notes


def delete_branches(root, chosen, local=None):
    """Delete the branches on GitHub and on this computer that the user saw, each given as {ticket: {name: commit}}.

    Returns the reasons why some of them stay."""
    records, attempts, _ = load_project_records(root)
    chosen, local = ({key: names for key, names in (places or {}).items() if names} for places in (chosen, local))
    notes = {key: [] for key in {**chosen, **local}}
    ready = [key for key in notes if key in records and finished(records[key][0])]
    for key in set(notes) - set(ready):
        notes[key].append(f"{key} is not finished, so bb_mini kept its branches.")
    if not ready:
        return [note for items in notes.values() for note in items]
    project, env = project_git(root)
    for key in filter(local.get, ready):
        notes[key] += delete_local_branches(root, project, env, key, local[key])
    groups = {}
    online = [key for key in ready if key in chosen]
    try:
        for key, items in (live_branches(project, env, online, attempts) if online else {}).items():
            for item in items:
                if item["name"] in chosen[key]:
                    groups.setdefault((item["remote"], item["repository"]), []).append((key, item))
        for (remote, repository), items in groups.items():
            used = {pull["baseRefName"]: pull["number"] for pull in open_pulls(project, env, repository)}
            selected = []
            for key, item in items:
                name = item["name"]
                if name in used:
                    notes[key].append(f"bb_mini kept the branch {name} on GitHub, because pull request #{used[name]} goes into it.")
                elif item["commit"] != chosen[key][name]:
                    notes[key].append(f"bb_mini kept the branch {name} on GitHub, because it has new commits.")
                else:
                    selected.append((key, name, item["commit"]))
            # Git refuses a branch if somebody pushes to it now. The hooks of the project are for new work.
            if selected and network_git(project, env, "push", "--quiet", "--no-verify",
                                        *(f"--force-with-lease=refs/heads/{name}:{commit}" for _, name, commit in selected), remote,
                                        *(f":refs/heads/{name}" for _, name, _ in selected)).returncode:
                left = branch_tips(project, env, remote)
                for key, name, _ in selected:
                    if name in left:
                        notes[key].append(f"bb_mini could not delete the branch {name} on GitHub. Delete it there if it is not necessary.")
    except (OSError, WorkflowError) as error:
        for key in online:
            notes[key].append(f"bb_mini could not delete the branches on GitHub. {error}")
    with write_lock(root):
        for key in ready:
            ticket, body = load_ticket(root, key)
            note = " ".join(notes[key]) or None
            if ticket.get("cleanup_note") != note:
                ticket.pop("cleanup_note", None)
                if note:
                    ticket["cleanup_note"] = note
                write_record(ticket_path(root, key), ticket, body)
    return [note for items in notes.values() for note in items]


def delete_worktrees(root, identifiers):
    """Delete what finished tickets kept, one after the other. Large build folders take a while, so nobody waits for it."""
    def remove():
        for identifier in identifiers:
            with suppress(OSError, WorkflowError):
                ticket = load_ticket(root, identifier)[0]
                merge = ticket.get("merge") or {}
                if ticket.get("cancelled"):
                    with monitor_lock(root, identifier):
                        clean_earlier_worktrees(root, identifier, float("inf"))
                elif merge.get("cleanup") in ("blocked", "pending"):
                    # In a session of its own, a deletion that has begun can finish when the Board stops.
                    subprocess.run([ROOT / "bb", "--root", root, "done", identifier, "--discard-ignored",
                                    *(["--no-merge"] if merge.get("no_changes") else ["--merge-ref", merge["commit"]])],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, check=False)
    if identifiers:
        Thread(target=remove).start()


def clean_up(root, worktrees, branches, local=None):
    """Delete the selected worktrees and branches of finished tickets. Returns the reasons why some branches stay."""
    notes = delete_branches(root, branches, local)
    delete_worktrees(root, worktrees)  # Last, because each of them writes the record of its ticket again.
    return notes
