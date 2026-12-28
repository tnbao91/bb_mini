#!/bin/sh
set -eu

directory=$(CDPATH= cd -P "$(dirname "$0")" && pwd)

case "${1-}" in
    ""|-h|--help)
        cat <<'HELP'
Usage: bb COMMAND [OPTIONS]

  assign TICKET WORKER [OPTIONS]          Create a worker handoff.
  run [OPTIONS] TICKET WORKER -- COMMAND Assign and launch with monitoring.
  report RESULT [OPTIONS]                Submit the current worker's result.
  evidence-dir TICKET ATTEMPT           Locate temporary evidence for an attempt.
  result TICKET ATTEMPT RESULT [OPTIONS]  Record PASS, FAIL, or BLOCKED.
  monitor TICKET ATTEMPT -- COMMAND       Run and monitor a headless worker.
  recover-trace TICKET ATTEMPT           Recover available output without restarting a worker.
  models [OPTIONS]                        Sync the CLI model catalog.
  serve [--port PORT]                     Open the local board server.

Other workflow commands use their original names. Run bb COMMAND --help for options.
HELP
        exit 0
        ;;
    assign)
        shift
        case "${1-}" in
            -h|--help) exec python3 -B "$directory/workflow.py" start --help ;;
        esac
        if [ "$#" -lt 2 ]; then
            printf '%s\n' 'Usage: bb assign TICKET WORKER [OPTIONS]' >&2
            exit 2
        fi
        ticket=$1
        worker=$2
        shift 2
        set -- start "$ticket" --worker "$worker" "$@"
        ;;
    result)
        shift
        case "${1-}" in
            -h|--help) exec python3 -B "$directory/workflow.py" finish --help ;;
        esac
        if [ "$#" -lt 3 ]; then
            printf '%s\n' 'Usage: bb result TICKET ATTEMPT RESULT [OPTIONS]' >&2
            exit 2
        fi
        ticket=$1
        attempt=$2
        result=$3
        shift 3
        set -- finish "$ticket" --attempt "$attempt" --result "$result" "$@"
        ;;
    models)
        shift
        exec python3 -B "$directory/sync_models.py" "$@"
        ;;
esac

exec python3 -B "$directory/workflow.py" "$@"
