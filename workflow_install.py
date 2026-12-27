"""Install and update the distributable workflow files."""

from pathlib import Path, PurePosixPath
import shutil
import tempfile

from workflow_store import ROOT, WorkflowError, write_lock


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


def add_default_gitignore(root):
    try:
        with (root / ".gitignore").open("x", encoding="utf-8") as gitignore:
            gitignore.write(DEFAULT_GITIGNORE)
    except FileExistsError:
        pass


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
    print(f"Initialized {destination}")


def update_project(project):
    destination = project.resolve() / ".bb"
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
    print(f"Updated {destination}")
    print(f"Previous tool files were saved in {backup}")
