"""Verify merged GitHub pull requests and CI for the reviewed worker commit."""

import json
import re
import subprocess

from workflow_store import WorkflowError, timestamp
from workflow_worktree import git


REPOSITORY = r"([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+?)"
REMOTE = re.compile(r"(?:https://(?:[^/@]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
                    + REPOSITORY + r"(?:\.git)?/?$", re.IGNORECASE)
PR = re.compile(r"https://github\.com/" + REPOSITORY + r"/pull/([1-9][0-9]*)/?$", re.IGNORECASE)
FIELDS = "state,url,headRefName,headRefOid,baseRefName,mergeCommit,reviewDecision"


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
    if not any(check["outcome"] == "SUCCESS" for check in checks):
        raise WorkflowError("GitHub has no successful CI check for the reviewed worker commit.")
    return checks


def verify_github_pr(project, env, attempt, head, merged):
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
    remote_branch = git(project, env, "config", "--get", f"branch.{local_branch}.merge",
                        accepted=(0, 1)).stdout.strip().removeprefix("refs/heads/") or local_branch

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
