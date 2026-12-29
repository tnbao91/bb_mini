"""Remove retained worker logs of done tickets."""

from datetime import datetime, timedelta, timezone
import shutil

from bb_mini.store import WorkflowError, load_ticket, monitor_lock, ticket_paths


def closed_before(ticket, cutoff):
    try:
        recorded = datetime.fromisoformat((ticket.get("merge") or ticket["cancelled"])["recorded_at"].replace("Z", "+00:00"))
        return recorded.tzinfo is not None and recorded <= cutoff
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def directory_size(path):
    return sum(entry.lstat().st_size for entry in path.rglob("*") if not entry.is_dir())


def prune_logs(root, *, ticket=None, days=30, traces=False, apply=False):
    """Preview or delete logs. Tickets that are not done are never touched."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    telemetry = root / ".telemetry"
    kinds = ("streams", "traces") if traces else ("streams",)
    for folder in (telemetry, *(telemetry / kind for kind in kinds)):
        if folder.is_symlink():
            raise WorkflowError(f"Expected a local telemetry directory: {folder}")
    identifiers = [ticket] if ticket else [path.stem for path in ticket_paths(root)]
    total = 0
    for identifier in identifiers:
        try:
            record, _ = load_ticket(root, identifier)
        except (OSError, WorkflowError):
            if ticket:
                raise
            continue
        if not record.get("merge") and not record.get("cancelled"):
            if ticket:
                raise WorkflowError(f"Ticket {identifier} is not done. Its logs were kept.")
            continue
        if not closed_before(record, cutoff):
            continue
        paths = [telemetry / kind / identifier for kind in kinds]
        paths = [path for path in paths if path.is_dir() and not path.is_symlink()]
        if not paths:
            continue
        try:
            with monitor_lock(root, identifier):
                for path in paths:
                    size = directory_size(path)
                    if apply:
                        shutil.rmtree(path)
                    total += size
                    print(f"{'Removed' if apply else 'Would remove'} {path.relative_to(root)} ({size:,} bytes)")
        except WorkflowError as error:
            print(f"Kept {identifier}: {error}")
    print(f"{'Removed' if apply else 'Would remove'} {total:,} bytes." + ("" if apply else " Run again with --apply to delete."))
