"""Let the open Boards of one user find each other."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path

from bb_mini.store import atomic_write

MAX_BOARDS = 50


def board_id(root):
    return sha256(str(Path(root).resolve()).encode()).hexdigest()[:16]


def registry_dir():
    state = os.environ.get("XDG_STATE_HOME", "")
    return (Path(state) if os.path.isabs(state) else Path.home() / ".local/state") / "bb_mini/boards"


def register(root, port):
    directory = registry_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write(directory / f"{board_id(root)}.json", json.dumps({"root": str(Path(root).resolve()), "port": port}) + "\n", mode=0o600)


def unregister(root):
    (registry_dir() / f"{board_id(root)}.json").unlink(missing_ok=True)


def ask_board(path):
    """The registered Board's own answer, or None when it is closed or its port now serves something else."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        root, port = record["root"], record["port"]
        if not isinstance(root, str) or type(port) is not int or not 0 < port < 65536 or path.stem != board_id(root):
            return None
        connection = HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request("GET", "/board-status")
            response = connection.getresponse()
            status = json.loads(response.read(65536)) if response.status == 200 else {}
        finally:
            connection.close()
        if status["id"] != path.stem or type(status["attention"]) is not int:
            return None
        return {"id": path.stem, "root": root, "port": port, "project": str(status["project"]),
                "version": str(status["version"]), "attention": status["attention"]}
    except (OSError, ValueError, KeyError, TypeError, HTTPException):
        return None


def other_boards(root):
    """Every other open Board of this user, by project name."""
    try:
        paths = [path for path in sorted(registry_dir().glob("*.json")) if path.stem != board_id(root)][:MAX_BOARDS]
    except OSError:
        return []
    if not paths:
        return []
    with ThreadPoolExecutor(min(8, len(paths))) as pool:
        return sorted(filter(None, pool.map(ask_board, paths)), key=lambda board: (board["project"].casefold(), board["root"]))
