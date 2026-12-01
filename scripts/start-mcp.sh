#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DATA_DIR="${AJIA_HARNESS_DATA_DIR:-${PLUGIN_ROOT}}"
LOG_DIR="${DATA_DIR}/logs"
BOOTSTRAP_LOG="${LOG_DIR}/bootstrap.log"

mkdir -p "${LOG_DIR}"

# 1. Fast path: local dev .venv inside plugin root
if [[ -x "${PLUGIN_ROOT}/.venv/bin/python" ]]; then
  exec "${PLUGIN_ROOT}/.venv/bin/python" "${PLUGIN_ROOT}/server.py" "$@"
fi

# 2. Persistent plugin venv in DATA_DIR (prefer uv if available, else python3 -m venv)
VENV_DIR="${DATA_DIR}/.venv"
VENV_PY="${VENV_DIR}/bin/python"
STAMP_FILE="${VENV_DIR}/.deps_installed"

if [[ ! -x "${VENV_PY}" || ! -f "${STAMP_FILE}" ]]; then
  {
    echo "[$(date -Iseconds)] Bootstrapping Python environment in ${VENV_DIR}"
    if command -v uv >/dev/null 2>&1; then
      uv venv "${VENV_DIR}"
      uv pip install --python "${VENV_PY}" -r "${PLUGIN_ROOT}/requirements.txt"
    else
      PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || command -v python)}"
      if [[ -z "${PYTHON_BIN}" ]]; then
        echo "Error: python3 is required to run ajia-harness." >&2
        exit 1
      fi
      "${PYTHON_BIN}" -m venv "${VENV_DIR}"
      "${VENV_PY}" -m pip install --upgrade pip
      "${VENV_PY}" -m pip install -r "${PLUGIN_ROOT}/requirements.txt"
    fi
    touch "${STAMP_FILE}"
    echo "[$(date -Iseconds)] Bootstrap complete"
  } >>"${BOOTSTRAP_LOG}" 2>&1
fi

exec "${VENV_PY}" "${PLUGIN_ROOT}/server.py" "$@"
