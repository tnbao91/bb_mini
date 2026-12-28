"""Store and clean only explicitly registered, attempt-owned evidence."""

from pathlib import Path
import os
from urllib.parse import urlsplit

from workflow_store import WorkflowError, atomic_write, attempt_path, ticket_id, timestamp, write_record

PREFIX = 'managed:'


def evidence_dir(root, ticket, attempt, *, create=False):
    ticket_id(ticket)
    if not isinstance(attempt, int) or attempt < 1:
        raise WorkflowError('Invalid evidence attempt.')
    base = root / '.evidence'
    path = base / ticket / f'H-{attempt}'
    for directory in (base, base / ticket, path):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise WorkflowError(f'Expected a local evidence directory: {directory}')
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
    ignore = base / '.gitignore'
    if create and (ignore.is_symlink() or (ignore.exists() and not ignore.is_file())):
        raise WorkflowError(f'Expected a local evidence ignore file: {ignore}')
    if create and not ignore.exists():
        atomic_write(ignore, '*\n', mode=0o600)
    return path


def local_evidence(root, ticket, attempt, name, *, must_exist=True):
    base = evidence_dir(root, ticket, attempt)
    relative = Path(name)
    if relative.is_absolute() or not relative.parts or any(part in ('..', '.') for part in relative.parts):
        raise WorkflowError('Evidence path must be inside the attempt evidence directory.')
    path = base / relative
    for parent in (base, *[base.joinpath(*relative.parts[:i]) for i in range(1, len(relative.parts) + 1)]):
        if parent.is_symlink():
            raise WorkflowError(f'Evidence may not contain symlinks: {parent}')
    if must_exist and (not path.is_file() or not path.resolve().is_relative_to(base.resolve())):
        raise WorkflowError(f'Evidence file not found in attempt directory: {name}')
    return path


def normalize_evidence(root, ticket, attempt, entries):
    base = None
    result = []
    for value in entries:
        try:
            parts = urlsplit(value)
        except ValueError as error:
            raise WorkflowError('Invalid evidence URL.') from error
        if parts.scheme in ('http', 'https') and parts.netloc and not parts.username and not parts.password:
            result.append(value)
            continue
        if base is None:
            base = evidence_dir(root, ticket, attempt)
        candidate = value[len(PREFIX):] if value.startswith(PREFIX) else value
        path = Path(candidate)
        if path.is_absolute():
            try:
                candidate = str(path.relative_to(base))
            except ValueError as error:
                raise WorkflowError(f'Evidence must be in {base} or an HTTP(S) URL.') from error
        local = local_evidence(root, ticket, attempt, candidate)
        if local.stat().st_size == 0:
            raise WorkflowError(f'Evidence file is empty: {candidate}')
        result.append(PREFIX + Path(candidate).as_posix())
    return result


def open_parent(root, parts):
    """Open directory components without following symlinks, including during races."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def open_evidence(root, ticket, attempt, name):
    path = local_evidence(root, ticket, attempt, name)
    relative = path.relative_to(root)
    parent = open_parent(root, relative.parts[:-1])
    try:
        descriptor = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
    return path, os.fdopen(descriptor, 'rb')


def remove_entry(root, path, *, directory=False):
    relative = path.relative_to(root)
    try:
        parent = open_parent(root, relative.parts[:-1])
    except FileNotFoundError:
        return
    try:
        try:
            if directory:
                os.rmdir(relative.name, dir_fd=parent)
            else:
                os.unlink(relative.name, dir_fd=parent)
        except FileNotFoundError:
            pass
    finally:
        os.close(parent)


def cleanup_evidence(root, attempts):
    """Preflight all attempt directories, then remove only submitted local files."""
    planned = []
    for attempt, body in attempts:
        ticket, sequence = attempt['ticket_id'], attempt['attempt']
        base = evidence_dir(root, ticket, sequence)
        names = [entry[len(PREFIX):] for entry in attempt.get('evidence', [])
                 if isinstance(entry, str) and entry.startswith(PREFIX)]
        if not base.exists():
            if names and not attempt.get('evidence_cleaned_at'):
                # A prior interrupted cleanup can leave a missing directory.
                planned.append((attempt, body, base, []))
            continue
        paths = [local_evidence(root, ticket, sequence, name, must_exist=False) for name in names]
        allowed = set(paths)
        actual = set()
        for entry in base.rglob('*'):
            if entry.is_symlink():
                raise WorkflowError(f'Unexpected evidence symlink; preserve it before cleanup: {entry}')
            if entry.is_file():
                actual.add(entry)
            elif not entry.is_dir():
                raise WorkflowError(f'Unexpected evidence entry; preserve it before cleanup: {entry}')
        if actual - allowed:
            raise WorkflowError(f'Unreported files remain in {base}; preserve them before cleanup.')
        planned.append((attempt, body, base, paths))
    for attempt, body, base, paths in planned:
        for path in paths:
            remove_entry(root, path)
        if base.exists():
            for directory in sorted((p for p in base.rglob('*') if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
                remove_entry(root, directory, directory=True)
            remove_entry(root, base, directory=True)
        if any(isinstance(entry, str) and entry.startswith(PREFIX) for entry in attempt.get('evidence', [])):
            attempt['evidence_cleaned_at'] = timestamp()
            body += '\n\n## Evidence cleanup\n\nManaged temporary evidence was removed after verified merge and cleanup.'
            write_record(attempt_path(root, attempt['ticket_id'], attempt['attempt']), attempt, body)
