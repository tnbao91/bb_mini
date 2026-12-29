"""Merge GitHub pull requests on request, and verify them and their CI for the reviewed worker commit."""

import json
import re
import subprocess
from time import sleep
from urllib.parse import quote

from bb_mini.store import WorkflowError, load_attempts, load_ticket, passed_attempt, timestamp
from bb_mini.worktree import git, project_git


REPOSITORY = r"([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+?)"
REMOTE = re.compile(r"(?:https://(?:[^/@]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
                    + REPOSITORY + r"(?:\.git)?/?$", re.IGNORECASE)
PR = re.compile(r"https://github\.com/" + REPOSITORY + r"/pull/([1-9][0-9]*)/?$", re.IGNORECASE)
FIELDS = "state,url,headRefName,headRefOid,baseRefName,mergeCommit,reviewDecision"
MERGE_FIELDS = "state,url,number,title,isDraft,headRefOid,baseRefName,mergeable,mergeStateStatus,reviewDecision,commits,headRefName,isCrossRepository"
METHODS = {"merge": ("mergeCommitAllowed", "Create a merge commit"), "squash": ("squashMergeAllowed", "Squash into one commit"),
           "rebase": ("rebaseMergeAllowed", "Rebase")}
PASSED = {"SUCCESS", "NEUTRAL", "SKIPPED"}
FAILED = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
CHECKS_FAILED = "These GitHub checks failed: "


def github_json(project, env, *args, absent=None):
    """The JSON answer of gh. If absent is given, it replaces an answer that GitHub does not have or does not permit."""
    try:
        response = subprocess.run(
            ["gh", *args], cwd=project, env={**env, "GH_PROMPT_DISABLED": "1"},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=15,
        )
    except FileNotFoundError as error:
        raise WorkflowError("GitHub CLI (gh) is required to verify this pull request and its checks.") from error
    except subprocess.TimeoutExpired as error:
        raise WorkflowError("GitHub verification timed out. Try recording the merge again.") from error
    if response.returncode and absent is not None and re.search(r"HTTP 40[34]\b", response.stderr):
        return absent
    if response.returncode:
        raise WorkflowError("Could not read GitHub verification data. Check gh authentication and repository access.")
    return json.loads(response.stdout)


def verified_checks(project, env, repository, head):
    """The completed CI checks of a commit. The list is empty if no CI ran on it."""
    prefix = f"repos/{repository}/commits/{head}"
    options = ("--hostname", "github.com", "--paginate", "--slurp")
    runs = github_json(project, env, "api", f"{prefix}/check-runs?filter=latest&per_page=100", *options)
    statuses = github_json(project, env, "api", f"{prefix}/status?per_page=100", *options)
    if not runs or not statuses:
        raise WorkflowError("GitHub returned incomplete check run or commit status data.")

    checks = []
    for page in runs:
        for check in page["check_runs"]:
            if check["head_sha"] != head:
                raise WorkflowError("GitHub returned a check run for a different commit.")
            outcome = check["conclusion"] if check["status"] == "completed" else check["status"]
            checks.append({"name": check["name"], "outcome": (outcome or "pending").upper()})
    for page in statuses:
        if page["sha"] != head:
            raise WorkflowError("GitHub returned statuses for a different commit.")
        for check in page["statuses"]:
            checks.append({"name": check["context"], "outcome": check["state"].upper()})
    for check in checks:
        if check["outcome"] not in PASSED | FAILED:
            raise WorkflowError(f"GitHub check {check['name']} has not passed ({check['outcome']}).")
    if checks and all(check["outcome"] in PASSED - {"SUCCESS"} for check in checks):
        raise WorkflowError("GitHub has no successful CI check for the reviewed worker commit.")
    return checks


def required_checks(project, env, repository, branch):
    """The checks that the branch protection and the rulesets of the target branch require."""
    place = f"repos/{repository}/branches/{quote(branch, safe='')}"
    rules = f"repos/{repository}/rules/branches/{quote(branch, safe='')}?per_page=100"
    protection = github_json(project, env, "api", place, "--hostname", "github.com", absent={}).get("protection") or {}
    names = set((protection.get("required_status_checks") or {}).get("contexts") or [])
    # A private repository on a free plan has no rulesets, and GitHub then refuses the request.
    for rule in github_json(project, env, "api", rules, "--hostname", "github.com", absent=[]):
        if rule.get("type") == "required_status_checks":
            names.update(item["context"] for item in rule["parameters"]["required_status_checks"])
    return names


def judge_checks(project, env, repository, branch, head):
    """The checks of a commit, the names of those that failed, and if the user must accept the failures.

    A required check that failed is refused. If the branch requires no checks, only the user knows which ones are important."""
    checks = verified_checks(project, env, repository, head)
    failed = list(dict.fromkeys(check["name"] for check in checks if check["outcome"] in FAILED))
    if not failed:
        return checks, [], False
    required = required_checks(project, env, repository, branch)
    broken = [name for name in failed if name in required]
    if broken:
        raise WorkflowError(f"GitHub requires these checks, and they failed: {', '.join(broken)}.")
    return checks, failed, not required


def target_pull(project, env, attempt):
    """The match of the handoff's pull request and the name of its target branch; or None without GitHub."""
    base = attempt.get("base_ref") or git(project, env, "symbolic-ref", "HEAD").stdout.strip()
    local_branch = base.removeprefix("refs/heads/")
    remote_name = git(project, env, "config", "--get", f"branch.{local_branch}.remote",
                      accepted=(0, 1)).stdout.strip() or "origin"
    remote_url = git(project, env, "config", "--get", f"remote.{remote_name}.url", accepted=(0, 1)).stdout.strip()
    remote = REMOTE.fullmatch(remote_url)
    reference = attempt.get("reference") or ""
    pull = PR.fullmatch(reference)
    if not remote and not pull:
        return None
    if not pull:
        raise WorkflowError("Record the full GitHub pull request URL in the passing handoff before confirming merge.")
    if not remote or pull[1].casefold() != remote[1].casefold():
        raise WorkflowError("The pull request repository does not match the GitHub integration remote.")
    return pull, git(project, env, "config", "--get", f"branch.{local_branch}.merge",
                     accepted=(0, 1)).stdout.strip().removeprefix("refs/heads/") or local_branch


def verify_github_pr(project, env, attempt, head, merged, accepted=()):
    target = target_pull(project, env, attempt)
    if target is None:
        return None
    pull, remote_branch = target
    reference = attempt["reference"]
    try:
        data = github_json(project, env, "pr", "view", reference, "--json", FIELDS)
        actual = PR.fullmatch(data["url"])
        if not actual or actual[1].casefold() != pull[1].casefold() or actual[2] != pull[2]:
            raise WorkflowError("GitHub returned a different pull request.")
        if data["state"] != "MERGED" or (data["mergeCommit"] or {}).get("oid") != merged:
            raise WorkflowError("The supplied commit does not match the merged GitHub pull request.")
        if (data["headRefOid"] != head or data["headRefName"] != attempt["branch"]
                or data["baseRefName"] != remote_branch):
            raise WorkflowError("The GitHub pull request head, worker branch, or target branch does not match the handoff.")
        if data.get("reviewDecision") in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}:
            raise WorkflowError("GitHub still reports required review or requested changes on this pull request.")
        checks, failed, ask = judge_checks(project, env, pull[1], remote_branch, head)
        if ask and not set(failed) <= set(accepted):
            raise WorkflowError(f"{CHECKS_FAILED}{', '.join(failed)}. The user must accept each one with --allow-failed-check NAME.")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise WorkflowError("GitHub returned incomplete pull request or check data.") from error
    return {
        "pr": data["url"], "head": head, "merge_commit": merged, "base": remote_branch,
        "review_decision": data.get("reviewDecision"), "checks": checks, "verified_at": timestamp(),
    }


def reviewed_pull(root, identifier):
    """The project, the passing attempt, its pull request, and the target branch of a ticket in review."""
    ticket, attempt = load_ticket(root, identifier)[0], passed_attempt(load_attempts(root, identifier))
    if ticket.get("merge") or ticket.get("cancelled") or not attempt:
        raise WorkflowError(f"{identifier} is not in review.")
    if not attempt.get("worker_head"):
        raise WorkflowError("bb_mini did not verify the commit of this handoff. Merge the pull request on GitHub.")
    project, env = project_git(root)
    target = target_pull(project, env, attempt)
    if target is None:
        raise WorkflowError("This project does not use GitHub. Merge the branch with Git.")
    return project, env, attempt, *target


def open_pulls_into(project, env, repository, branch):
    return github_json(project, env, "pr", "list", "--repo", repository, "--base", branch, "--state", "open", "--json", "number")


def delete_remote_branch(root, identifier):
    """Delete the branch of a recorded merge on GitHub, if it still has only the reviewed commit. Returns a note if it stays."""
    merge = load_ticket(root, identifier)[0].get("merge") or {}
    proof = merge.get("github")
    if not proof:
        return None
    attempt = next(item for item, _ in load_attempts(root, identifier) if item["attempt"] == merge["attempt"])
    branch, (project, env) = attempt["branch"], project_git(root)
    try:
        if open_pulls_into(project, env, PR.fullmatch(proof["pr"])[1], branch):
            return f"bb_mini kept the branch {branch} on GitHub, because an open pull request goes into it."
        base = (attempt.get("base_ref") or "").removeprefix("refs/heads/")
        remote = git(project, env, "config", "--get", f"branch.{base}.remote", accepted=(0, 1)).stdout.strip() or "origin"
        ref = f"refs/heads/{branch}"
        # Git deletes the branch only if nobody pushed to it after the review. The hooks of the project are for new work.
        deleted = subprocess.run(["git", "-C", project, "push", "--quiet", "--no-verify", f"--force-with-lease={ref}:{proof['head']}", remote, f":{ref}"],
                                 env={**env, "GIT_TERMINAL_PROMPT": "0"}, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 errors="replace", timeout=30, check=False)
        if not deleted.returncode:
            return None
        left = subprocess.run(["git", "-C", project, "ls-remote", remote, ref], env={**env, "GIT_TERMINAL_PROMPT": "0"},
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
        if not left.returncode and not left.stdout.strip():
            return None  # GitHub, or a person, deleted it before.
    except (OSError, subprocess.SubprocessError, WorkflowError):
        pass
    return f"bb_mini could not delete the branch {branch} on GitHub. Delete it there if it is not necessary."


def merge_options(root, identifier):
    """What the Merge dialog shows: the pull request, the permitted methods, and all that prevents the merge."""
    project, env, attempt, pull, branch = reviewed_pull(root, identifier)
    for wait in (1, 2, 0):
        data = github_json(project, env, "pr", "view", attempt["reference"], "--json", MERGE_FIELDS)
        if data.get("mergeable") != "UNKNOWN" or data.get("state") != "OPEN":
            break
        sleep(wait)  # GitHub calculates conflicts after the first request.
    allowed = github_json(project, env, "repo", "view", f"https://github.com/{pull[1]}", "--json",
                          ",".join([field for field, _ in METHODS.values()] + ["viewerDefaultMergeMethod", "deleteBranchOnMerge"]))
    try:
        # The record of a merge needs the reviewed content in one commit, which a rebase of many commits does not give.
        methods = [{"value": method, "label": label} for method, (field, label) in METHODS.items()
                   if allowed[field] and (method != "rebase" or len(data["commits"]) == 1)]
        default = allowed["viewerDefaultMergeMethod"].lower()
        merged = data["state"] == "MERGED"
        problems = [text for wrong, text in (
            (data["state"] == "CLOSED", "This pull request is closed."),
            (data["isDraft"], "This pull request is a draft. Mark it as ready for review on GitHub."),
            (data["headRefOid"] != attempt["worker_head"], "The pull request does not have the commit that the worker submitted."),
            (data["baseRefName"] != branch, f"The pull request goes into {data['baseRefName']}, not into {branch}."),
            (not merged and data["mergeable"] == "CONFLICTING", "The pull request has merge conflicts."),
            (not merged and data["mergeable"] == "UNKNOWN", "GitHub does not know yet if there are merge conflicts. Try again."),
            (not merged and data["mergeStateStatus"] == "BEHIND", f"GitHub requires the latest commits of {branch} in the pull request."),
            (data.get("reviewDecision") in ("REVIEW_REQUIRED", "CHANGES_REQUESTED"), "GitHub requires an approved review."),
            (not methods, "This repository permits only rebase merges, and bb_mini cannot verify a rebase of more than one commit."),
        ) if wrong]
        warnings, failed = [], []
        if data["state"] != "CLOSED" and not data["isDraft"]:
            try:
                checks, failures, ask = judge_checks(project, env, pull[1], branch, attempt["worker_head"])
                if not checks:
                    warnings.append("No CI ran on this commit. Examine the checks of the worker before you merge.")
                elif ask:
                    failed = failures
                elif failures:
                    warnings.append(f"These checks failed, but GitHub does not require them: {', '.join(failures)}.")
            except WorkflowError as error:
                problems.append(str(error))
            if not merged and data["mergeStateStatus"] == "BLOCKED" and not problems:
                problems.append("The branch rules on GitHub prevent this merge.")
        base = attempt.get("built_on") or {}
        if base.get("ticket") and base["ticket"] != identifier and not load_ticket(root, base["ticket"])[0].get("merge"):
            warnings.append(f"This pull request also contains the changes of {base['ticket']}, which is not merged. Merge {base['ticket']} first.")
        # GitHub closes a pull request if the branch that it goes into is deleted. A branch of a fork belongs to someone else.
        head = data["headRefName"]
        removable = (not problems and not merged and not allowed["deleteBranchOnMerge"] and not data["isCrossRepository"]
                     and head == attempt["branch"] and head != branch and not open_pulls_into(project, env, pull[1], head))
        return {"attempt": attempt["attempt"], "remote_branch": head if removable else None, "number": data["number"], "title": data["title"], "url": data["url"], "branch": branch,
                "methods": methods, "default": default if any(item["value"] == default for item in methods) else None,
                "problems": problems, "warning": " ".join(warnings) or None, "failed": failed, "merged": merged}
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise WorkflowError("GitHub returned incomplete pull request data.") from error


def merge_pull_request(root, identifier, sequence, method, accepted=()):
    """Merge the reviewed pull request with the user's gh account. GitHub refuses it if the head has changed."""
    options = merge_options(root, identifier)
    if options["attempt"] != sequence:
        raise WorkflowError("There is a newer handoff. Review it before you merge.")
    if options["merged"]:
        raise WorkflowError("This pull request is already merged. Select Check for a merge now.")
    if options["problems"]:
        raise WorkflowError(" ".join(options["problems"]))
    # The user accepts the failures by name, so a check that fails later is not included.
    if not set(options["failed"]) <= set(accepted):
        raise WorkflowError(f"{CHECKS_FAILED}{', '.join(options['failed'])}. Accept them, then merge.")
    if method not in {item["value"] for item in options["methods"]}:
        raise WorkflowError("This repository does not permit this merge method.")
    project, env, attempt, _, _ = reviewed_pull(root, identifier)
    try:
        merged = subprocess.run(
            ["gh", "pr", "merge", options["url"], f"--{method}", "--match-head-commit", attempt["worker_head"]],
            cwd=project, env={**env, "GH_PROMPT_DISABLED": "1"}, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            errors="replace", timeout=60)
    except subprocess.TimeoutExpired as error:
        raise WorkflowError("GitHub did not answer in time. Open the pull request to see if it is merged.") from error
    if merged.returncode:
        raise WorkflowError(f"GitHub refused the merge. {merged.stderr.strip()[-500:]}")
