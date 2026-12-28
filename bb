#!/bin/sh
set -eu

directory=$(CDPATH= cd -P "$(dirname "$0")" && pwd)

case "${1-}" in
    ""|-h|--help)
        cat <<'HELP'
Usage: bb COMMAND [OPTIONS]

Tickets and workers
  new TICKET [OPTIONS]                    Create a ticket.
  touch TICKET                            Record a Markdown edit.
  assign TICKET WORKER [OPTIONS]          Create a worker handoff.
  run [OPTIONS] TICKET WORKER -- COMMAND  Assign and launch with monitoring.
  monitor TICKET ATTEMPT -- COMMAND       Launch a previously assigned worker.
  ask QUESTION                            Ask the user from a monitored worker.
  report RESULT [OPTIONS]                 Submit the current worker's verdict.
  evidence-dir TICKET ATTEMPT             Locate temporary evidence for an attempt.
  result TICKET ATTEMPT RESULT [OPTIONS]  Record a verdict manually.
  request-changes TICKET [OPTIONS]        Return a passing handoff for changes.
  done TICKET --merge-ref REF             Record a reviewed merge.

Board and model data
  serve [--port PORT]                     Open the local Board server.
  board [--output PATH]                   Export an offline Board snapshot.
  recover-trace TICKET ATTEMPT            Recover available output without restarting.
  performance [OPTIONS]                   Compare model configurations by ticket.
  models [OPTIONS]                        Sync the CLI model catalog.

Installation
  init [PROJECT]                          Install bb_mini from this checkout.
  update [PROJECT]                        Update an existing installation.

Run bb COMMAND --help for options.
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
