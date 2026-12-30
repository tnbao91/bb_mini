"""Shared fixtures that keep the suite independent of installed provider CLIs."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


def stub_provider_clis():
    """Shadow the real CLIs and the list of open Boards, so tests never use the network, an account or the user's own state."""
    directory = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(directory.cleanup)
    for name in ("claude", "codex", "agy", "curl"):
        path = Path(directory.name) / name
        path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        path.chmod(0o755)
    environment = patch.dict(os.environ, {"PATH": f"{directory.name}{os.pathsep}{os.environ['PATH']}",
                                          "XDG_STATE_HOME": f"{directory.name}/state"})
    environment.start()
    unittest.addModuleCleanup(environment.stop)


FAKE_GH = """
import json, subprocess, sys
from pathlib import Path
home, args = Path(__file__).parent, sys.argv[1:]
state = json.loads((home / "pull.json").read_text())
def git(*command):
    return subprocess.run(["git", "-C", home / "clone", "-c", "user.name=G", "-c", "user.email=g@example.invalid", *command],
                          check=True, capture_output=True, text=True).stdout.strip()
if args[:2] == ["pr", "view"]:
    print(json.dumps(state["pull"]))
elif args[:2] == ["pr", "list"] and "merged" in args:
    pull = state["pull"]
    print(json.dumps([pull] if pull["state"] == "MERGED" and pull["headRefName"] == args[args.index("--head") + 1] else []))
elif args[:2] == ["pr", "list"]:
    pull = state["pull"]
    print(json.dumps(state["pulls"] + ([{key: pull[key] for key in ("number", "headRefName", "baseRefName", "isCrossRepository")}] if pull["state"] == "OPEN" else [])))
elif args[:2] == ["repo", "view"]:
    print(json.dumps(state["repository"]))
elif args[0] == "api" and "/rules/branches/main" in args[1]:
    sys.exit("gh: Upgrade to GitHub Pro (HTTP 403)")
elif args[0] == "api" and args[1].endswith("/branches/main"):
    print(json.dumps({"protection": {"required_status_checks": {"contexts": state["required"]}}}))
elif args[0] == "api":
    head = state["pull"]["headRefOid"]
    print(json.dumps([{"check_runs": [{"name": "Tests", "head_sha": head, "conclusion": state["ci"],
                                                      "status": state["ci"] if state["ci"] == "in_progress" else "completed"}] if state["ci"] else []}, {"check_runs": [
                      {"name": "Lint, docs", "head_sha": head, "status": "completed", "conclusion": state["lint"]}] if state["lint"] else []}]
                     if "/check-runs?" in args[1] else [{"sha": head, "statuses": []}]))
else:
    assert args[:2] == ["pr", "merge"] and args[4:] == ["--match-head-commit", state["pull"]["headRefOid"]], args
    git("fetch", "-q", "origin")
    git("checkout", "-q", "-B", "main", "origin/main")
    if args[3] == "--squash":
        git("merge", "-q", "--squash", state["pull"]["headRefOid"])
        git("commit", "-qm", "Squashed")
    else:
        git("merge", "-q", "--no-ff", "-m", "Merged", state["pull"]["headRefOid"])
    git("push", "-q", "origin", "main")
    state["pull"].update(state="MERGED", mergeCommit={"oid": git("rev-parse", "HEAD")})
    (home / "pull.json").write_text(json.dumps(state))
"""


def fake_github(directory, project, branch, url):
    """A local repository that stands in for GitHub, with one pull request, and a gh that knows only them. Returns the state file."""
    def git(*command):
        return subprocess.run(["git", *command], check=True, capture_output=True, text=True).stdout.strip()
    directory.mkdir()
    remote = directory / "example/project.git"
    git("init", "-q", "--bare", "-b", "main", remote)
    git("-C", project, "config", f"url.{directory}/example/.insteadOf", "https://github.com/example/")
    git("-C", project, "remote", "add", "origin", "https://github.com/example/project.git")
    git("-C", project, "push", "-q", "-u", "origin", "main", branch)
    git("clone", "-q", remote, directory / "clone")
    gh = directory / "gh"
    gh.write_text(f"#!{sys.executable}\n{FAKE_GH}", encoding="utf-8")
    gh.chmod(0o755)
    state = directory / "pull.json"
    state.write_text(json.dumps({"ci": "success", "lint": None, "required": [], "pulls": [], "repository": {
        "deleteBranchOnMerge": False,
        "mergeCommitAllowed": True, "squashMergeAllowed": True, "rebaseMergeAllowed": False, "viewerDefaultMergeMethod": "SQUASH"}, "pull": {
            "state": "OPEN", "url": url, "number": 12, "title": "Add <b>one</b>", "isDraft": False, "isCrossRepository": False, "headRefName": branch,
            "headRefOid": git("-C", project, "rev-parse", branch), "baseRefName": "main", "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "reviewDecision": "", "mergeCommit": None, "commits": [{}]}}), encoding="utf-8")
    return state
