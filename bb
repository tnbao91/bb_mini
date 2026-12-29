#!/bin/sh
set -eu

directory=$(CDPATH='' cd -P "$(dirname "$0")" && pwd)
exec python3 -B "$directory/workflow.py" "$@"
