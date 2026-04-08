"""Alpaca Trading API `/calendar`·`/clock` — 미국 증시 매매일·장 운영 여부(휴장 반영)."""

from __future__ import annotations

import logging
import os
from datetime import datetime, time
from typing import Any

from zoneinfo import ZoneInfo

from common.env_util import load_project_env

logger = logging.getLogger("miji_metrix.alpaca_calendar")

NY = ZoneInfo("America/New_York")


def _have_alpaca_keys() -> bool:
    load_project_env()
    return bool((os.environ.get("APCA_API_KEY_ID") or "").strip())


def alpaca_is_trading_day_date(d: date) -> bool | None:
    """
    해당 **현지(미국) 날짜**가 Alpaca 기준 매매일이면 True, 아니면 False.
    API 실패·키 없음이면 None (호출부에서 요일 등으로 폴백).

    GET /v2/calendar?start=YYYY-MM-DD&end=YYYY-MM-DD 는 해당 구간의 **실제 매매 세션**만 반환한다.
    휴장·주말이면 빈 리스트.
    """
    if not _have_alpaca_keys():
        return None
    try:
        from alpaca_trade_api.rest import REST

        api = REST()
        ds = d.isoformat()
        cal = api.get_calendar(start=ds, end=ds)
        return len(cal) > 0
    except Exception as e:
        logger.warning("Alpaca calendar 조회 실패(폴백 가능): %s", e)
        return None


def today_regular_session_bounds_et() -> tuple[datetime, datetime] | None:
    """
    오늘(미국 동부 날짜)의 정규장 개장·종료 시각(ET tz-aware datetime).
    비매매일이면 None. Alpaca 키 없으면 평일만 가정하고 09:30~16:00 ET.
    """
    now = datetime.now(tz=NY)
    d = now.date()
    if not _have_alpaca_keys():
        if d.weekday() >= 5:
            return None
        o = datetime.combine(d, time(9, 30), tzinfo=NY)
        c = datetime.combine(d, time(16, 0), tzinfo=NY)
        return o, c
    try:
        from alpaca_trade_api.rest import REST

        api = REST()
        ds = d.isoformat()
        cal = api.get_calendar(start=ds, end=ds)
        if not cal:
            return None
        row = cal[0]
        open_dt = datetime.combine(d, row.open, tzinfo=NY)
        close_dt = datetime.combine(d, row.close, tzinfo=NY)
        return open_dt, close_dt
    except Exception as e:
        logger.warning("Alpaca calendar(세션 시각) 조회 실패, 폴백: %s", e)
        if d.weekday() >= 5:
            return None
        o = datetime.combine(d, time(9, 30), tzinfo=NY)
        c = datetime.combine(d, time(16, 0), tzinfo=NY)
        return o, c


def alpaca_get_clock() -> Any | None:
    """
    GET /v2/clock — 서버 시각 기준 장 열림 여부.
    반환 객체에 보통 `is_open`, `timestamp`, `next_open`, `next_close` (Alpaca 문서 참고).
    키 없음·오류 시 None.
    """
    if not _have_alpaca_keys():
        return None
    try:
        from alpaca_trade_api.rest import REST

        return REST().get_clock()
    except Exception as e:
        logger.warning("Alpaca clock 조회 실패: %s", e)
        return None
