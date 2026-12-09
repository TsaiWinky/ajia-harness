#!/usr/bin/env bash
set -eu

if [[ -n "${PYTHON_BIN:-}" ]]; then
    exec "$PYTHON_BIN" "$@"
fi

case "$OSTYPE" in
    msys*|cygwin*) candidates=(python py python3) ;;
    *) candidates=(python3 python) ;;
esac

shopt -s nocasematch
for name in "${candidates[@]}"; do
    interpreter=$(type -P "$name") || continue
    case "$interpreter" in
        */windowsapps/python.exe|*/windowsapps/python3.exe|*/windowsapps/python|*/windowsapps/python3) continue ;;
    esac
    if [[ "$name" == py ]]; then
        exec "$interpreter" -3 "$@"
    fi
    exec "$interpreter" "$@"
done

echo 'Ajia Harness: install Python 3.11+ on PATH, then fully restart Antigravity.' >&2
exit 127
