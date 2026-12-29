"""Prepare a dedicated Git checkout for a worker attempt."""

from itertools import chain, count
import os
from pathlib import Path
import re
import shutil
import subprocess
import unicodedata

from bb_mini.store import WorkflowError, atomic_write, attempt_path, load_ticket, write_record


def git(project, env, *args, accepted=(0,), start_new_session=False):
    result = subprocess.run(
        ["git", "-C", project, *args], env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, errors="replace", start_new_session=start_new_session,
    )
    if result.returncode not in accepted:
        detail = result.stderr.strip() or result.stdout.strip()
        raise WorkflowError(f"Git {args[0]} failed in {project}. {detail}".rstrip())
    return result


def verify_worktree(project, path, branch, env):
    actual_root = Path(git(path, env, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    actual_branch = git(path, env, "symbolic-ref", "HEAD").stdout.strip()
    common_dir = (project / git(project, env, "rev-parse", "--git-common-dir").stdout.strip()).resolve()
    actual_common = (path / git(path, env, "rev-parse", "--git-common-dir").stdout.strip()).resolve()
    if actual_root != path or actual_branch != f"refs/heads/{branch}" or actual_common != common_dir:
        raise WorkflowError(f"Checkout at {path} does not match worker branch {branch}.")


def project_git(root):
    project = root.parent if root.name == ".bb" else root
    env = os.environ.copy()
    git_local = git(project, env, "rev-parse", "--local-env-vars").stdout.splitlines()
    for key in git_local:
        env.pop(key, None)
    git_root = Path(git(project, env, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    if git_root != project:
        raise WorkflowError(f"Worker worktrees require bb_mini at the Git project root: {git_root}.")
    return project, env


def resolve_commit(project, env, ref):
    return git(project, env, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").stdout.strip()


def ancestor(project, env, older, newer):
    return git(project, env, "merge-base", "--is-ancestor", older, newer, accepted=(0, 1)).returncode == 0


class IgnoredFilesRemain(WorkflowError):
    """Only files that Git ignores keep a merged worktree from being deleted."""


def slug(text, limit=30):
    """Lowercase ASCII words joined by hyphens, cut between words."""
    text = unicodedata.normalize("NFKD", text.replace("đ", "d").replace("Đ", "D")).encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if len(words) > limit:
        words = words[:limit + 1].rpartition("-")[0] or words[:limit]
    return words


def branch_name(project, env, ticket, sequence):
    """A branch named after the ticket's type, title and attempt, such as fix/login-timeout-T-2-H-1, that nothing uses yet."""
    kind = slug(ticket.get("type") or "", 20) or "feature"
    kind = {"bug": "fix", "bugfix": "fix", "feat": "feature"}.get(kind, kind)
    title = slug(ticket["title"])
    name = f"{kind}/{title + '-' if title else ''}{ticket['id']}-H-{sequence}"
    used = {ref.casefold() for ref in git(project, env, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes").stdout.splitlines()}
    return next(item for item in chain((name,), (f"{name}-{number}" for number in count(2)))
                if not any(ref.split("/", 2 if ref.startswith("refs/heads/") else 3)[-1] == item.casefold() for ref in used))


def prepare_worktree(root, attempt, base_commit=None):
    project, env = project_git(root)
    base_ref = git(project, env, "symbolic-ref", "-q", "HEAD", accepted=(0, 1)).stdout.strip()
    commit = resolve_commit(project, env, base_commit or "HEAD")
    identifier, sequence = attempt["ticket_id"], attempt["attempt"]
    path = root / ".worktrees" / identifier / f"H-{sequence}"
    branch = attempt.get("branch")
    if not branch and path.is_dir() and not path.is_symlink():  # Left by a launch that stopped halfway.
        branch = git(path, env, "symbolic-ref", "--short", "HEAD").stdout.strip()
    branch = branch or branch_name(project, env, load_ticket(root, identifier)[0], sequence)
    if not isinstance(branch, str) or branch.startswith("-"):
        raise WorkflowError("A worker branch must be a valid local Git branch name.")
    if git(project, env, "check-ref-format", "--branch", branch).stdout.strip() != branch:
        raise WorkflowError("Use a literal local Git branch name.")

    directory = root / ".worktrees"
    parent = directory / identifier
    if directory.is_symlink() or parent.is_symlink() or path.is_symlink():
        raise WorkflowError(f"Expected a local worktree directory at {path}.")
    parent.mkdir(parents=True, exist_ok=True)
    ignore = directory / ".gitignore"
    if not ignore.exists():
        atomic_write(ignore, "*\n")

    exists = git(project, env, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}",
                 accepted=(0, 1)).returncode == 0
    if not path.exists():
        if exists:
            if base_commit and not ancestor(project, env, commit, resolve_commit(project, env, f"refs/heads/{branch}")):
                raise WorkflowError(f"Worker branch {branch} does not include the previous ticket's merge commit.")
            git(project, env, "worktree", "add", "--", path, branch)
        else:
            git(project, env, "worktree", "add", "-b", branch, "--", path, commit)

    verify_worktree(project, path, branch, env)
    if base_commit and not ancestor(project, env, commit, resolve_commit(path, env, "HEAD")):
        raise WorkflowError(f"Worker branch {branch} does not include the previous ticket's merge commit.")
    return project, path, branch, env, base_ref


def merged_content(project, env, head, merged):
    if ancestor(project, env, head, merged):
        return True
    # An exact squash is safe when Git can reproduce the merged tree without conflicts.
    parents = git(project, env, "rev-list", "--parents", "-n", "1", merged).stdout.split()
    if len(parents) != 2:
        return False
    tree = git(project, env, "merge-tree", "--write-tree", parents[1], head, accepted=(0, 1, 129))
    expected = git(project, env, "rev-parse", f"{merged}^{{tree}}").stdout.strip()
    return tree.returncode == 0 and tree.stdout.strip() == expected


def verify_merge(project, env, attempt, reference):
    merged = resolve_commit(project, env, reference)
    base = attempt.get("base_ref") or git(project, env, "symbolic-ref", "HEAD").stdout.strip()
    worker_ref = f"refs/heads/{attempt['branch']}"
    if not base.startswith("refs/heads/") or base == worker_ref:
        raise WorkflowError("Cannot identify a separate integration branch for this worker.")
    upstream = git(project, env, "for-each-ref", "--format=%(upstream)", base).stdout.strip()
    for ref in (base, upstream):
        if ref:
            candidate = git(project, env, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", accepted=(0, 1))
            if candidate.returncode == 0 and ancestor(project, env, merged, candidate.stdout.strip()):
                head = attempt.get("worker_head") or resolve_commit(project, env, worker_ref)
                if merged_content(project, env, head, merged):
                    return merged
                raise WorkflowError("The merge commit does not contain the worker's verified changes.")
    raise WorkflowError("The merge commit is not on the integration branch or its fetched upstream.")


def managed_worktree_path(root, attempt):
    path = root / ".worktrees" / attempt["ticket_id"] / f"H-{attempt['attempt']}"
    if path != root / attempt["worktree"] or not path.resolve().is_relative_to(root / ".worktrees"):
        raise WorkflowError(f"Invalid managed worktree path for attempt {attempt['attempt']}.")
    return path


def verify_committed_work(project, path, branch, env):
    verify_worktree(project, path, branch, env)
    if git(path, env, "status", "--porcelain", "--untracked-files=all").stdout:
        raise WorkflowError(f"Worktree {path} contains uncommitted changes or untracked files.")
    return resolve_commit(path, env, "HEAD")


def preserve_evidence(root, attempt, path):
    """Copy evidence that is inside a worktree next to its handoff. Returns what to record."""
    handoff = attempt_path(root, attempt["ticket_id"], attempt["attempt"])
    preserved = []
    for number, entry in enumerate(attempt.get("evidence") or [], 1):
        source = (path / entry).resolve()
        if source.is_relative_to(path) and source.is_file():
            target = handoff.parent / f"{handoff.stem}.evidence" / f"{number}-{source.name}"
            if target.parent.is_symlink() or target.is_symlink():
                raise WorkflowError(f"Expected a local evidence archive at {target}.")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            preserved.append(target.relative_to(root).as_posix())
    return {"preserved_evidence": preserved} if preserved else {}


def clean_merged_worktrees(root, project, env, attempts, merged, reviewed_head, *, discard_ignored=False):
    cleanup = []
    for attempt, body in attempts:
        if not attempt.get("worktree"):
            continue
        branch = attempt["branch"]
        ref = f"refs/heads/{branch}"
        path = managed_worktree_path(root, attempt)
        result = git(project, env, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", accepted=(0, 1))
        tip = result.stdout.strip()
        if tip and attempt.get("kept_branch") == branch and not path.exists():
            print(f"Kept branch {branch}: attempt {attempt['attempt']} has commits that a later attempt did not use.")
            continue
        if tip and not (ancestor(project, env, tip, merged) or ((tip == reviewed_head or ancestor(project, env, tip, reviewed_head))
                        and merged_content(project, env, reviewed_head, merged))):
            raise WorkflowError(f"Worker branch {branch} contains changes outside the verified merge.")
        if path.exists():
            verify_worktree(project, path, branch, env)
            if git(path, env, "status", "--porcelain", "--untracked-files=all").stdout:
                raise WorkflowError(f"Worktree {path} contains local changes or files. Preserve them before cleanup.")
            ignored = git(path, env, "status", "--porcelain", "--ignored").stdout.splitlines()
            if ignored and not discard_ignored:
                names = ", ".join(line[3:] for line in ignored[:5]) + (", …" if len(ignored) > 5 else "")
                raise IgnoredFilesRemain(f"Worktree {path} contains only files ignored by Git ({names}). Preserve any you need, "
                                         "then repeat the command with --discard-ignored.")
        cleanup.append((attempt, body, ref, path, tip))

    for attempt, body, ref, path, tip in cleanup:
        if path.exists():
            handoff = attempt_path(root, attempt["ticket_id"], attempt["attempt"])
            preserved = preserve_evidence(root, attempt, path).get("preserved_evidence")
            if preserved and attempt.get("preserved_evidence") != preserved:
                attempt["preserved_evidence"] = preserved
                body += "\n\n## Preserved Evidence\n\n" + "\n".join(f"- {entry}" for entry in preserved)
                write_record(handoff, attempt, body)
            git(project, env, "worktree", "remove", "--", path)
        if tip:
            registrations = git(project, env, "worktree", "list", "--porcelain").stdout.splitlines()
            if f"branch {ref}" in registrations:
                raise WorkflowError(f"Worker branch {ref} is checked out in another worktree.")
            git(project, env, "update-ref", "-d", ref, tip)
