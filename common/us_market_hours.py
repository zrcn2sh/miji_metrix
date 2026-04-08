"""미국 동부(ET) 정규장·에이전트 활동 구간 유틸. 실행기는 `analyst_output.json` 당일 스냅샷을 검증한다."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from common.alpaca_calendar import alpaca_is_trading_day_date, today_regular_session_bounds_et
from common.env_util import load_project_env

NY = ZoneInfo("America/New_York")

# 에이전트(실행기·애널리스트 모니터): 정규장 개장 이전 이 분 수부터 활성
AGENT_PREOPEN_MINUTES = 30


def now_et() -> datetime:
    return datetime.now(tz=NY)


def parse_iso_to_et(iso: str) -> datetime | None:
    try:
        s = iso.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(NY)
    except Exception:
        return None


def validate_same_day_analyst_snapshot_for_orders(path: Path) -> tuple[bool, str]:
    """
    `analyst_output.json` 연동: `generated_at` 날짜가 오늘(ET)이고 매매일이면 유효.
    """
    if not path.is_file():
        return False, f"분석 결과 파일 없음 ({path.name})"

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        return False, f"스냅샷 JSON 오류: {e}"

    if data.get("analysis_skipped"):
        return False, "analysis_skipped 스냅샷은 매매에 사용하지 않음"

    ga = data.get("generated_at")
    if not ga or not isinstance(ga, str):
        return False, "generated_at 없음"

    gen_et = parse_iso_to_et(ga)
    if gen_et is None:
        return False, "generated_at 파싱 실패"

    ref = now_et()
    td = alpaca_is_trading_day_date(ref.date())
    if td is False:
        return False, "오늘(ET)은 Alpaca 기준 비매매일(휴장 등) — 매매 신호 적용 안 함"

    if gen_et.date() != ref.date():
        return (
            False,
            f"스냅샷 날짜(ET)가 오늘과 다름 ({gen_et.date()} vs {ref.date()})",
        )

    return True, ""


def snapshot_valid_for_same_day_trading_session(path: Path) -> bool:
    ok, _ = validate_same_day_analyst_snapshot_for_orders(path)
    return ok


def ignore_market_hours_for_agents() -> bool:
    """MIJI_IGNORE_MARKET_HOURS=1|true|yes|on 이면 에이전트 장중 스케줄을 무시(개발용)."""
    load_project_env()
    return os.environ.get("MIJI_IGNORE_MARKET_HOURS", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def agents_should_run_now_et() -> tuple[bool, str]:
    """
    실행기·애널리스트 모니터가 동작해야 할 때 True.
    정규장 개장 AGENT_PREOPEN_MINUTES 분 전 ~ 정규장 종료(ET) 전까지.
    """
    if ignore_market_hours_for_agents():
        return True, ""
    bounds = today_regular_session_bounds_et()
    if bounds is None:
        return False, "비매매일이거나 세션 정보 없음"
    open_dt, close_dt = bounds
    window_start = open_dt - timedelta(minutes=AGENT_PREOPEN_MINUTES)
    now = now_et()
    if now < window_start:
        return (
            False,
            f"에이전트 시작 전 (활성 {window_start.strftime('%H:%M')}~{close_dt.strftime('%H:%M')} ET)",
        )
    if now >= close_dt:
        return False, f"정규장 종료 후 (종료 {close_dt.strftime('%H:%M')} ET)"
    return True, ""
