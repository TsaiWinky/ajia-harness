#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DATA_DIR="${AJIA_HARNESS_DATA_DIR:-${PLUGIN_ROOT}}"
LOG_DIR="${DATA_DIR}/logs"
BOOTSTRAP_LOG="${LOG_DIR}/bootstrap.log"

case "$OSTYPE" in
  msys*|cygwin*) VENV_EXECUTABLE=Scripts/python.exe ;;
  *) VENV_EXECUTABLE=bin/python ;;
esac

mkdir -p "${LOG_DIR}"

# 1. Fast path: local dev .venv inside plugin root
if [[ -x "${PLUGIN_ROOT}/.venv/${VENV_EXECUTABLE}" ]]; then
  exec "${PLUGIN_ROOT}/.venv/${VENV_EXECUTABLE}" "${PLUGIN_ROOT}/server.py" "$@"
fi

# 2. Persistent plugin venv in DATA_DIR.
VENV_DIR="${DATA_DIR}/.venv"
VENV_PY="${VENV_DIR}/${VENV_EXECUTABLE}"
STAMP_FILE="${VENV_DIR}/.deps_installed"

if [[ ! -x "${VENV_PY}" || ! -f "${STAMP_FILE}" ]]; then
  if ! bash "${SCRIPT_DIR}/run-python.sh" "${SCRIPT_DIR}/bootstrap-python.py" "${DATA_DIR}" >>"${BOOTSTRAP_LOG}" 2>&1; then
    echo "Ajia Harness bootstrap failed. See ${BOOTSTRAP_LOG}" >&2
    exit 1
  fi
fi

exec "${VENV_PY}" "${PLUGIN_ROOT}/server.py" "$@"
