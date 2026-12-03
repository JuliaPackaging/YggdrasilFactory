#!/bin/sh
set -eu
cd "$(dirname "$0")"
case "${1:-plan}" in
    chat|cycle)
        exec python3 console.py "$@"
        ;;
    plan|doctor|review-policy)
        if [ "$#" -eq 0 ]; then
            exec python3 master.py plan
        fi
        exec python3 master.py "$@"
        ;;
    start)
        shift
        exec python3 master.py run "$@"
        ;;
    *)
        printf '%s\n' 'Usage: ./goal.sh [chat [devin|claude]|cycle|plan|doctor|review-policy|start [--once]]' >&2
        exit 2
        ;;
esac
