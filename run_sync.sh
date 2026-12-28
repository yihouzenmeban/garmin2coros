#!/usr/bin/env bash
set -euo pipefail

case "${BASH_SOURCE[0]}" in
  */*) ROOT_DIR="${BASH_SOURCE[0]%/*}/" ;;
  *) ROOT_DIR="./" ;;
esac
ROOT_DIR="$(cd "$ROOT_DIR" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3 || true)"
  fi
fi
if [[ -z "$PYTHON_BIN" ]]; then
  printf '[sync] 未找到可用的 Python 解释器。\n' >&2
  exit 1
fi
export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"
if [[ "${SYNC_ACCOUNT_WORKER:-}" == "1" ]]; then
  exec "$PYTHON_BIN" "$ROOT_DIR/scripts/worker.py" "$@"
fi
exec "$PYTHON_BIN" "$ROOT_DIR/scripts/sync_accounts.py" "$@"
