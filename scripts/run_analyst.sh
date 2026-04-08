#!/usr/bin/env bash
# 프로젝트 루트에서 애널리스트 실행 (cron·수동 공용)
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"
exec "${ROOT}/.venv/bin/python" "${ROOT}/agents/analyst/analyst.py" "$@"
