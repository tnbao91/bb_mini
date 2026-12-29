#!/bin/sh
set -eu

mode=init
case "${1-}" in
    --update)
        mode=update
        shift
        ;;
    -h|--help)
        printf '%s\n' 'Usage: install.sh [--update] [PROJECT]' 'Install or update bb_mini in an existing project.' \
            'Set BB_MINI_VERSION, such as 1.0.0, to install that verified release instead of the main branch.'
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
    if [ -e "$project/.bb" ] || [ -L "$project/.bb" ]; then
        printf '%s\n' 'This project already has a .bb path. Its contents were left intact.' >&2
        exit 1
    fi
elif [ -L "$project/.bb" ] || [ ! -f "$project/.bb/workflow.py" ]; then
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

download() {
    curl --proto '=https' --tlsv1.2 --fail --silent --show-error --location \
        --connect-timeout 10 --max-time 60 --output "$1" "$2"
}

version="${BB_MINI_VERSION-}"
if [ -n "$version" ]; then
    case "$version" in
        *[!0-9.]*|.*|*.|*..*)
            printf 'Use a release number such as 1.0.0 in BB_MINI_VERSION: %s\n' "$version" >&2
            exit 2
            ;;
    esac
    release="https://github.com/tnbao91/bb_mini/releases/download/v$version/bb_mini-$version.tar.gz"
    download "$archive" "$release"
    download "$archive.sha256" "$release.sha256"
    python3 -B - "$archive" <<'PY'
import hashlib
from pathlib import Path
import sys

archive = Path(sys.argv[1])
expected = Path(f"{archive}.sha256").read_text(encoding="ascii").split()[:1]
if expected != [hashlib.sha256(archive.read_bytes()).hexdigest()]:
    raise SystemExit("The release archive does not match its published checksum.")
PY
else
    download "$archive" https://codeload.github.com/tnbao91/bb_mini/tar.gz/refs/heads/main
fi

python3 -B - "$archive" "$staging" <<'PY'
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile

if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10 or later is required.")

archive, staging = map(Path, sys.argv[1:])
with tarfile.open(archive, mode="r:gz") as source:
    archive_members = source.getmembers()
    manifests = [
        member for member in archive_members
        if len(PurePosixPath(member.name).parts) == 2
        and PurePosixPath(member.name).name == "install-manifest.txt"
    ]
    if len(manifests) != 1 or not manifests[0].isfile():
        raise SystemExit("Expected one install manifest in the archive.")
    manifest = manifests[0]
    with source.extractfile(manifest) as content:
        names = content.read().decode("utf-8").splitlines()
    root = PurePosixPath(manifest.name).parent
    files = {}
    for name in names:
        path = PurePosixPath(name)
        if not path.parts or path.is_absolute() or ".." in path.parts or path.as_posix() != name:
            raise SystemExit(f"Invalid path in the install manifest: {name!r}")
        if str(root / path) in files:
            raise SystemExit(f"Duplicate path in the install manifest: {name}")
        files[str(root / path)] = path
    if str(root / "install-manifest.txt") not in files or str(root / "workflow.py") not in files:
        raise SystemExit("The manifest must include itself and the workflow entry point.")
    members = {}
    for member in archive_members:
        name = member.name
        if name in files:
            if name in members or not member.isfile():
                raise SystemExit(f"Invalid workflow file in archive: {name}")
            members[name] = member
    if members.keys() != files.keys():
        raise SystemExit("The archive is missing required workflow files.")
    for name, member in members.items():
        target_path = staging / files[name]
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with source.extractfile(member) as content, target_path.open("wb") as target:
            shutil.copyfileobj(content, target)
        target_path.chmod(0o644 | (member.mode & 0o111))
PY

python3 -B "$staging/workflow.py" "$mode" "$project"
if [ "$mode" = update ]; then
    printf '%s\n' 'Restart any running board server to load the updated workflow.'
else
    printf '%s\n' 'From the project root, open the board with ./.bb/bb serve.'
fi
