"""Merge GitHub pull requests on request, and verify them and their CI for the reviewed worker commit."""

import json
import re
import subprocess
from time import sleep

from bb_mini.store import WorkflowError, load_attempts, load_ticket, passed_attempt, timestamp
from bb_mini.worktree import git, project_git


REPOSITORY = r"([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+?)"
REMOTE = re.compile(r"(?:https://(?:[^/@]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
                    + REPOSITORY + r"(?:\.git)?/?$", re.IGNORECASE)
PR = re.compile(r"https://github\.com/" + REPOSITORY + r"/pull/([1-9][0-9]*)/?$", re.IGNORECASE)
FIELDS = "state,url,headRefName,headRefOid,baseRefName,mergeCommit,reviewDecision"
MERGE_FIELDS = "state,url,number,title,isDraft,headRefOid,baseRefName,mergeable,mergeStateStatus,reviewDecision,commits"
METHODS = {"merge": ("mergeCommitAllowed", "Create a merge commit"), "squash": ("squashMergeAllowed", "Squash into one commit"),
           "rebase": ("rebaseMergeAllowed", "Rebase")}


def github_json(project, env, *args):
    try:
        response = subprocess.run(
            ["gh", *args], cwd=project, env={**env, "GH_PROMPT_DISABLED": "1"},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=15,
        )
    except FileNotFoundError as error:
        raise WorkflowError("GitHub CLI (gh) is required to verify this pull request and its checks.") from error
    except subprocess.TimeoutExpired as error:
        raise WorkflowError("GitHub verification timed out. Try recording the merge again.") from error
    if response.returncode:
        raise WorkflowError("Could not read GitHub verification data. Check gh authentication and repository access.")
    return json.loads(response.stdout)


def verified_checks(project, env, repository, head):
    """The CI checks of a commit, which must all have passed. The list is empty if no CI ran on it."""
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
        if check["outcome"] not in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
            raise WorkflowError(f"GitHub check {check['name']} has not passed ({check['outcome']}).")
    if checks and not any(check["outcome"] == "SUCCESS" for check in checks):
        raise WorkflowError("GitHub has no successful CI check for the reviewed worker commit.")
    return checks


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


def verify_github_pr(project, env, attempt, head, merged):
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
        checks = verified_checks(project, env, pull[1], head)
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


def merge_options(root, identifier):
    """What the Merge dialog shows: the pull request, the permitted methods, and all that prevents the merge."""
    project, env, attempt, pull, branch = reviewed_pull(root, identifier)
    for wait in (1, 2, 0):
        data = github_json(project, env, "pr", "view", attempt["reference"], "--json", MERGE_FIELDS)
        if data.get("mergeable") != "UNKNOWN" or data.get("state") != "OPEN":
            break
        sleep(wait)  # GitHub calculates conflicts after the first request.
    allowed = github_json(project, env, "repo", "view", f"https://github.com/{pull[1]}", "--json",
                          ",".join([field for field, _ in METHODS.values()] + ["viewerDefaultMergeMethod"]))
    try:
        # The record of a merge needs the reviewed content in one commit, which a rebase of many commits does not give.
        methods = [{"value": method, "label": label} for method, (field, label) in METHODS.items()
                   if allowed[field] and (method != "rebase" or len(data["commits"]) == 1)]
        default = allowed["viewerDefaultMergeMethod"].lower()
        problems = [text for wrong, text in (
            (data["state"] == "MERGED", "This pull request is already merged. Select Check now."),
            (data["state"] == "CLOSED", "This pull request is closed."),
            (data["isDraft"], "This pull request is a draft. Mark it as ready for review on GitHub."),
            (data["headRefOid"] != attempt["worker_head"], "The pull request does not have the commit that the worker submitted."),
            (data["baseRefName"] != branch, f"The pull request goes into {data['baseRefName']}, not into {branch}."),
            (data["mergeable"] == "CONFLICTING", "The pull request has merge conflicts."),
            (data["mergeable"] == "UNKNOWN", "GitHub does not know yet if there are merge conflicts. Try again."),
            (data["mergeStateStatus"] == "BEHIND", f"GitHub requires the latest commits of {branch} in the pull request."),
            (data.get("reviewDecision") in ("REVIEW_REQUIRED", "CHANGES_REQUESTED"), "GitHub requires an approved review."),
            (not methods, "This repository permits only rebase merges, and bb_mini cannot verify a rebase of more than one commit."),
        ) if wrong]
        warnings = []
        if data["state"] == "OPEN" and not data["isDraft"]:
            try:
                if not verified_checks(project, env, pull[1], attempt["worker_head"]):
                    warnings.append("No CI ran on this commit. Examine the checks of the worker before you merge.")
            except WorkflowError as error:
                problems.append(str(error))
            if data["mergeStateStatus"] == "BLOCKED" and not problems:
                problems.append("The branch rules on GitHub prevent this merge.")
        base = attempt.get("built_on") or {}
        if base.get("ticket") and base["ticket"] != identifier and not load_ticket(root, base["ticket"])[0].get("merge"):
            warnings.append(f"This pull request also contains the changes of {base['ticket']}, which is not merged. Merge {base['ticket']} first.")
        return {"attempt": attempt["attempt"], "number": data["number"], "title": data["title"], "url": data["url"], "branch": branch,
                "methods": methods, "default": default if any(item["value"] == default for item in methods) else None,
                "problems": problems, "warning": " ".join(warnings) or None}
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise WorkflowError("GitHub returned incomplete pull request data.") from error


def merge_pull_request(root, identifier, sequence, method):
    """Merge the reviewed pull request with the user's gh account. GitHub refuses it if the head has changed."""
    options = merge_options(root, identifier)
    if options["attempt"] != sequence:
        raise WorkflowError("There is a newer handoff. Review it before you merge.")
    if options["problems"]:
        raise WorkflowError(" ".join(options["problems"]))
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
