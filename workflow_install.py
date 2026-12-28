"""Install and update the distributable workflow files."""

from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile

from workflow_store import ROOT, WorkflowError, atomic_write, write_lock


DEFAULT_GITIGNORE = """# Generated workflow files
/.bb.lock
/.update-*/
/backups/
/board.html
/provider_models.json
/handoffs/**/*.runtime.json
__pycache__/
*.py[cod]
"""

AGENT_GUIDANCE = """## bb_mini

For ticket, handoff, worker, or Board tasks, read `.bb/AI.md` from the project root and use `./.bb/bb`.
Follow that guide for monitored worker launches and worker reports.
"""


def add_default_gitignore(root):
    try:
        with (root / ".gitignore").open("x", encoding="utf-8") as gitignore:
            gitignore.write(DEFAULT_GITIGNORE)
    except FileExistsError:
        pass


def add_project_agent_guidance(project):
    names = ["AGENTS.md", "CLAUDE.md"]
    override = project / "AGENTS.override.md"
    if override.exists() or override.is_symlink():
        names.append(override.name)
    shared_guidance_ready = False
    for name in names:
        path = project / name
        try:
            target = path.resolve(strict=True) if path.is_symlink() else path
            if not target.is_relative_to(project) or (target.exists() and not target.is_file()):
                raise WorkflowError("Expected a regular instruction file inside the project.")
            content = ""
            if target.exists():
                with target.open(encoding="utf-8", newline="") as existing:
                    content = existing.read()
            imports_shared = (
                name == "CLAUDE.md" and target.parent == project and shared_guidance_ready
                and any(line.strip() in ("@AGENTS.md", "@./AGENTS.md") for line in content.splitlines())
            )
            if ".bb/AI.md" not in content and not imports_shared:
                newline = "\r\n" if "\r\n" in content else "\n"
                separator = ""
                if content and not content.endswith(newline * 2):
                    separator = newline if content.endswith(newline) else newline * 2
                atomic_write(target, content + separator + AGENT_GUIDANCE.replace("\n", newline))
                print(f"Added bb_mini instructions to {path}")
            if name == "AGENTS.md":
                shared_guidance_ready = True
        except (OSError, RuntimeError, UnicodeError, WorkflowError) as error:
            print(f"Could not update {path}. {error} Add a reference to .bb/AI.md in the project's agent instructions.",
                  file=sys.stderr)


def package_files():
    names = (ROOT / "install-manifest.txt").read_text(encoding="utf-8").splitlines()
    seen = set()
    for name in names:
        path = PurePosixPath(name)
        if not path.parts or path.is_absolute() or ".." in path.parts or path.as_posix() != name:
            raise WorkflowError(f"Invalid path in the install manifest: {name!r}")
        if name in seen:
            raise WorkflowError(f"Duplicate path in the install manifest: {name}")
        seen.add(name)
        source = ROOT / name
        if not source.is_file() or source.resolve() != source:
            raise WorkflowError(f"Expected a regular workflow file: {source}")
    if not {"install-manifest.txt", "workflow.py"} <= seen:
        raise WorkflowError("The manifest must include itself and the workflow entry point.")
    return names


def copy_file(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def init_project(project):
    project = project.resolve()
    if not project.is_dir():
        raise WorkflowError(f"Project directory does not exist: {project}")
    destination = project / ".bb"
    if destination.exists() or destination.is_symlink():
        raise WorkflowError(f"{destination} already exists. The existing workflow was left intact.")
    with tempfile.TemporaryDirectory(prefix=".bb-init-", dir=project) as staging:
        prepared = Path(staging) / destination.name
        prepared.mkdir()
        for filename in package_files():
            copy_file(ROOT / filename, prepared / filename)
        for folder in ("tickets", "handoffs"):
            (prepared / folder).mkdir()
        add_default_gitignore(prepared)
        try:
            destination.mkdir()
        except FileExistsError as error:
            raise WorkflowError(f"{destination} already exists. The existing workflow was left intact.") from error
        try:
            prepared.replace(destination)
        except OSError:
            try:
                destination.rmdir()
            except OSError:
                pass
            raise
    with write_lock(destination):
        add_project_agent_guidance(project)
    print(f"Initialized {destination}")
    print("Syncing provider model catalog...", flush=True)
    try:
        result = subprocess.run([sys.executable, "-B", str(destination / "sync_models.py")], check=False)
        if result.returncode:
            print("Model sync was incomplete. Run ./.bb/bb models to retry the failed providers.", file=sys.stderr)
    except OSError as error:
        print(f"Model sync could not start: {error}. Run ./.bb/bb models to retry.", file=sys.stderr)


def remove_retired_queue(destination):
    queue_dir = destination / ".queue"
    lock_dir = destination / ".monitor-locks"
    paths = [destination / "workflow_queue.py"]
    if not queue_dir.is_symlink():
        paths.extend((queue_dir / "state.json", queue_dir / ".gitignore"))
    if not lock_dir.is_symlink():
        paths.append(lock_dir / "board-queue.lock")
    for path in paths:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
    if not queue_dir.is_symlink() and queue_dir.is_dir() and not any(queue_dir.iterdir()):
        queue_dir.rmdir()


def update_project(project):
    project = project.resolve()
    destination = project / ".bb"
    if destination.is_symlink() or not (destination / "workflow.py").is_file():
        raise WorkflowError(f"No installed workflow found in {destination}. Run init first.")
    if destination == ROOT:
        raise WorkflowError("Run update from a newer checkout or use install.sh --update.")

    with write_lock(destination):
        changes = []
        for name in package_files():
            source = ROOT / name
            target = destination / name
            for parent in Path(name).parents:
                folder = destination / parent
                if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                    raise WorkflowError(f"Cannot update a managed file under {folder}.")
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise WorkflowError(f"Cannot update a managed file at {target}. Expected a regular file.")
            existed = target.exists()
            if (
                not existed
                or source.read_bytes() != target.read_bytes()
                or (source.stat().st_mode & 0o111) != (target.stat().st_mode & 0o111)
            ):
                changes.append((name, existed))
        if not changes:
            add_default_gitignore(destination)
            remove_retired_queue(destination)
            add_project_agent_guidance(project)
            print(f"Workflow is already up to date in {destination}")
            return

        backups = destination / "backups"
        if backups.is_symlink():
            raise WorkflowError(f"Expected a local backup directory at {backups}.")
        backups.mkdir(exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix="update-", dir=backups))
        with tempfile.TemporaryDirectory(prefix=".update-", dir=destination) as staging:
            prepared = Path(staging)
            for name, existed in changes:
                copy_file(ROOT / name, prepared / name)
                if existed:
                    copy_file(destination / name, backup / name)

            installed = []
            try:
                for name, existed in changes:
                    target = destination / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    installed.append((name, existed))
                    (prepared / name).replace(target)
                add_default_gitignore(destination)
            except (OSError, KeyboardInterrupt):
                for name, existed in reversed(installed):
                    target = destination / name
                    if existed:
                        shutil.copy2(backup / name, prepared / name)
                        (prepared / name).replace(target)
                    else:
                        target.unlink(missing_ok=True)
                raise
        remove_retired_queue(destination)
        add_project_agent_guidance(project)
    print(f"Updated {destination}")
    print(f"Previous tool files were saved in {backup}")
