"""Alpaca 계좌 분할 매매(소수 주·notional 주문) 활성화."""

from __future__ import annotations

import logging
import os
from typing import Any

from alpaca_trade_api.rest import REST

from .env_util import load_project_env

logger = logging.getLogger("miji_metrix.alpaca")


def fractional_trading_enabled_from_env() -> bool:
    """기본: 활성화. ALPACA_ENABLE_FRACTIONAL=false 로 끌 수 있음."""
    load_project_env()
    v = os.environ.get("ALPACA_ENABLE_FRACTIONAL", "true").strip().lower()
    return v not in ("0", "false", "no", "off")


def ensure_fractional_trading(api: REST) -> dict[str, Any] | None:
    """
    PATCH /v2/account/configurations — fractional_trading=true
    (시장가 notional 주문·소수 주 체결에 필요)
    """
    try:
        resp = api.patch("/account/configurations", {"fractional_trading": True})
        logger.info("Alpaca fractional_trading 활성화 완료")
        return resp if isinstance(resp, dict) else None
    except Exception as e:
        logger.warning("Alpaca fractional_trading 설정 실패(주문은 계속 시도): %s", e)
        return None
