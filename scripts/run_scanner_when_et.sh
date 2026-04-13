#!/usr/bin/env bash
# cron 해석(CRON_TZ)과 무관하게 ET 슬롯에서만 스캐너 실행
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# 기본 슬롯: 장 시작 30분 전, 장 중간, 장 마감 1시간 전 (ET)
SLOTS_CSV="${SCANNER_ET_SLOTS:-09:00,12:45,15:00}"
ET_NOW="$(TZ=America/New_York date +%H:%M)"
ET_DOW="$(TZ=America/New_York date +%u)" # 1=Mon ... 7=Sun

# ET 기준 평일만 허용 (cron에서 1-5를 걸어도 이중 안전장치)
if [[ "$ET_DOW" -gt 5 ]]; then
  exit 0
fi

IFS=',' read -r -a _slots <<<"$SLOTS_CSV"
for slot in "${_slots[@]}"; do
  if [[ "$ET_NOW" == "$slot" ]]; then
    exec "${ROOT}/scripts/run_scanner.sh" "$@"
  fi
done

exit 0
