#!/bin/sh
set -eu

mode=init
case "${1-}" in
    --update)
        mode=update
        shift
        ;;
    -h|--help)
        printf '%s\n' 'Usage: install.sh [--update] [PROJECT]' 'Install or update bb_mini in an existing project.'
        exit 0
        ;;
esac

if [ "$#" -gt 1 ]; then
    printf '%s\n' 'Usage: install.sh [--update] [PROJECT]' >&2
    exit 2
fi

project="${1:-.}"
if [ ! -d "$project" ]; then
    printf 'Project directory does not exist: %s\n' "$project" >&2
    exit 1
fi
if [ "$mode" = init ]; then
    if [ -e "$project/.workflow" ] || [ -L "$project/.workflow" ]; then
        printf '%s\n' 'This project already has a .workflow directory. Its contents were left intact.' >&2
        exit 1
    fi
elif [ -L "$project/.workflow" ] || [ ! -f "$project/.workflow/workflow.py" ]; then
    printf '%s\n' 'No installed workflow found. Run the installer without --update first.' >&2
    exit 1
fi

for dependency in curl python3; do
    if ! command -v "$dependency" >/dev/null 2>&1; then
        printf 'Required command is unavailable: %s\n' "$dependency" >&2
        exit 1
    fi
done

staging="$(mktemp -d "${TMPDIR:-/tmp}/bb-mini-install.XXXXXXXX")"
trap 'rm -rf "$staging"' 0
trap 'exit 1' HUP INT TERM
archive="$staging/source.tar.gz"

curl --proto '=https' --tlsv1.2 --fail --silent --show-error --location \
    --connect-timeout 10 --max-time 60 \
    --output "$archive" https://codeload.github.com/tnbao91/bb_mini/tar.gz/refs/heads/main

python3 -B - "$archive" "$staging" <<'PY'
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile

if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10 or later is required.")

archive, staging = map(Path, sys.argv[1:])
files = {"bb", "AI.md", "workflow.py", "worker_health.py", "sync_models.py", "board_template.html", "README.md"}
with tarfile.open(archive, mode="r:gz") as source:
    members = {}
    for member in source:
        parts = PurePosixPath(member.name).parts
        if len(parts) == 2 and parts[1] in files:
            name = parts[1]
            if name in members or not member.isfile():
                raise SystemExit(f"Invalid workflow file in archive: {name}")
            members[name] = member
    if members.keys() != files:
        raise SystemExit("The archive is missing required workflow files.")
    for name, member in members.items():
        with source.extractfile(member) as content, (staging / name).open("wb") as target:
            shutil.copyfileobj(content, target)
(staging / "bb").chmod(0o755)
PY

python3 -B "$staging/workflow.py" "$mode" "$project"
if [ "$mode" = update ]; then
    printf '%s\n' 'Restart any running board server to load the updated workflow.'
else
    printf '%s\n' 'From the project root, open the board with ./.workflow/bb serve.'
fi
