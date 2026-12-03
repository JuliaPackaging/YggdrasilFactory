#!/bin/sh
set -eu
cd "$(dirname "$0")"
case "${1:-plan}" in
    chat|cycle)
        exec python3 console.py "$@"
        ;;
    status)
        python3 console.py cycle status
        exec python3 master.py status
        ;;
    models)
        exec python3 master.py review-policy
        ;;
    plan|doctor|review-policy|merge|tick)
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
        printf '%s\n' 'Usage: ./goal.sh [chat [auto|claude|codex|devin|opencode|gemini]|tick|cycle|status|plan|doctor|models|review-policy|merge|start [--once]]' >&2
        exit 2
        ;;
esac
