"""
Analyst 신호 기반 Alpaca 시장가 주문(AI 점수 비례 notional) 및 1분 주기 보유 관리(분할 익절·손절).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from alpaca_trade_api.rest import REST

from common.alpaca_fractional import ensure_fractional_trading, fractional_trading_enabled_from_env
from common.alpaca_snapshot import (
    account_cash_usd,
    account_equity_buying_power,
    portfolio_unrealized_pct,
    position_unrealized_pct,
    positions_pnl_list,
)
from common.env_util import load_project_env
from common.logger import setup_logging
from common.telegram_bot import send_miji_report
from common.trade_redis import (
    clear_position_entry,
    get_position_entry_age_sec,
    is_buy_cooldown_active,
    is_sell_cooldown_active,
    mark_position_entry_if_absent,
    record_buy_success,
    record_sell_success,
)
from common.us_market_hours import (
    agents_should_run_now_et,
    ignore_market_hours_for_agents,
    snapshot_valid_for_same_day_trading_session,
    validate_same_day_analyst_snapshot_for_orders,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ANALYST_OUTPUT_PATH = PROJECT_ROOT / "data" / "analyst_output.json"
TIER_STATE_PATH = PROJECT_ROOT / "data" / "executor_tier_state.json"

# 가변 매수: AI 점수(70~100) ≈ 달러 notional (예: 80점 → $80)
SCORE_MAX_BUY = 100.0

# 리스크·익절 (%)
STOP_LOSS_PCT = -5.0
PARTIAL_TP_PCT = 7.0
FULL_TP_PCT = 15.0
PARTIAL_TP_FRACTION = 0.5

# 추가 매수 허용: 보유 포지션 시가총액이 이 값(USD) 이하일 때만
MAX_ADD_POSITION_USD = 300.0

# Alpaca notional 최소(분할 매수 일반 규칙에 맞춤)
MIN_BUY_NOTIONAL_USD = 1.0

# 로그·텔레그램 주문 줄에 표시할 수량 소수 자릿수(실제 체결 수량은 Alpaca 값 그대로)
QTY_DISPLAY_DECIMALS = 3

MONITOR_INTERVAL_SEC = 60
ORDER_FILL_POLL_SEC_DEFAULT = 5.0
ORDER_FILL_TIMEOUT_SEC_DEFAULT = 120.0

logger = logging.getLogger("miji_metrix.executor")


def _env_float(name: str, default: float, min_value: float | None = None) -> float:
    load_project_env()
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if min_value is not None:
        val = max(min_value, val)
    return val


def _env_int(name: str, default: int, min_value: int | None = None) -> int:
    load_project_env()
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    if min_value is not None:
        val = max(min_value, val)
    return val


def score_min_new_buy() -> float:
    return _env_float("ANALYST_NEW_BUY_SCORE_MIN", 78.0)


def score_min_add_buy() -> float:
    return _env_float("ANALYST_ADD_BUY_SCORE_MIN", 82.0)


def analyst_exit_score_lt() -> float:
    return _env_float("ANALYST_EXIT_SCORE_LT", 30.0)


def min_hold_sec_for_ai_sell() -> int:
    return _env_int("EXECUTOR_MIN_HOLD_SEC_FOR_AI_SELL", 7200, min_value=0)


def buy_confirmation_needed() -> int:
    return _env_int("EXECUTOR_BUY_CONFIRMATION_COUNT", 2, min_value=1)


def sell_confirmation_needed() -> int:
    return _env_int("EXECUTOR_SELL_CONFIRMATION_COUNT", 2, min_value=1)


def executor_buys_disabled() -> bool:
    """환경 변수 EXECUTOR_DISABLE_BUYS=1|true|yes|on 이면 신규·추가 매수 주문을 넣지 않는다(매도·리스크 청산은 유지)."""
    load_project_env()
    v = os.environ.get("EXECUTOR_DISABLE_BUYS", "").strip().lower()
    return v in ("1", "true", "yes", "on")


def submit_buys_only_when_market_open() -> bool:
    """EXECUTOR_SUBMIT_BUYS_ONLY_WHEN_MARKET_OPEN=1|true|이면 정규장 비개장 시 매수 API를 호출하지 않는다(대기 주문 방지)."""
    load_project_env()
    v = os.environ.get("EXECUTOR_SUBMIT_BUYS_ONLY_WHEN_MARKET_OPEN", "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _alpaca_regular_session_open(api: REST) -> tuple[bool, str]:
    """Alpaca GET /v2/clock — 정규장 개장 중이면 (True, \"\")."""
    try:
        c = api.get_clock()
        if bool(getattr(c, "is_open", False)):
            return True, ""
        return False, "정규장 비개장"
    except Exception as e:
        logger.warning("Alpaca clock 조회 실패(매수 허용으로 진행): %s", e)
        return True, ""


def _rest() -> REST:
    return REST()


def _yahoo_symbol(symbol: str) -> str:
    return symbol.strip().upper().replace(".", "-")


@lru_cache(maxsize=256)
def _company_name_sync(symbol_upper: str) -> str:
    try:
        import yfinance as yf

        t = yf.Ticker(_yahoo_symbol(symbol_upper))
        info = t.info or {}
        name = (info.get("longName") or info.get("shortName") or "").strip()
        return name or symbol_upper
    except Exception:
        return symbol_upper


def _fmt_qty(q: float) -> str:
    if q is None:
        return "0"
    aq = abs(float(q))
    if aq == 0:
        return "0"
    aq = round(aq, QTY_DISPLAY_DECIMALS)
    if aq == 0:
        return "0"
    s = f"{aq:.{QTY_DISPLAY_DECIMALS}f}".rstrip("0").rstrip(".")
    return s or "—"


def _order_filled_qty_usd(order: Any) -> tuple[float, float]:
    fap = getattr(order, "filled_avg_price", None)
    fq = getattr(order, "filled_qty", None)
    try:
        fp = float(fap) if fap is not None else 0.0
        q = float(fq) if fq is not None else 0.0
    except (TypeError, ValueError):
        fp, q = 0.0, 0.0
    if fp > 0 and q != 0:
        aq = abs(q)
        return aq, fp * aq
    n = getattr(order, "notional", None)
    if n is not None:
        try:
            return 0.0, float(n)
        except (TypeError, ValueError):
            pass
    return 0.0, 0.0


def _order_id(order: Any) -> str:
    if order is None:
        return ""
    if isinstance(order, dict):
        return str(order.get("id") or "").strip()
    return str(getattr(order, "id", "") or "").strip()


def _order_status(order: Any) -> str:
    if order is None:
        return ""
    if isinstance(order, dict):
        return str(order.get("status") or "").strip().lower()
    return str(getattr(order, "status", "") or "").strip().lower()


def _order_fill_poll_sec() -> float:
    load_project_env()
    raw = os.environ.get("EXECUTOR_ORDER_FILL_POLL_SEC", "").strip()
    if not raw:
        return ORDER_FILL_POLL_SEC_DEFAULT
    try:
        v = float(raw)
        return max(1.0, v)
    except ValueError:
        return ORDER_FILL_POLL_SEC_DEFAULT


def _order_fill_timeout_sec() -> float:
    load_project_env()
    raw = os.environ.get("EXECUTOR_ORDER_FILL_TIMEOUT_SEC", "").strip()
    if not raw:
        return ORDER_FILL_TIMEOUT_SEC_DEFAULT
    try:
        v = float(raw)
        return max(5.0, v)
    except ValueError:
        return ORDER_FILL_TIMEOUT_SEC_DEFAULT


def _wait_order_terminal(api: REST, order: Any) -> tuple[str, Any]:
    """
    주문 상태를 폴링하여 최종 상태를 확인.
    반환 status:
      filled | partially_filled | canceled | expired | rejected | suspended
      accepted(타임아웃 포함 진행중) | unknown | error
    """
    oid = _order_id(order)
    if not oid:
        return "unknown", order
    timeout_sec = _order_fill_timeout_sec()
    poll_sec = _order_fill_poll_sec()
    deadline = time.monotonic() + timeout_sec
    latest = order
    latest_status = _order_status(latest)
    terminal = {"filled", "canceled", "expired", "rejected", "suspended"}
    while True:
        if latest_status in terminal:
            return latest_status, latest
        if latest_status == "partially_filled":
            # 부분 체결도 중요한 결과이므로 즉시 보고한다.
            return latest_status, latest
        if time.monotonic() >= deadline:
            return (latest_status or "accepted"), latest
        time.sleep(poll_sec)
        try:
            latest = api.get_order(oid)
            latest_status = _order_status(latest)
        except Exception:
            return "error", latest


def _buy_result_line(symbol: str, status: str, order: Any) -> str:
    q, usd = _order_filled_qty_usd(order)
    if status in ("filled", "partially_filled") and (q > 0 or usd > 0):
        return _format_executed_buy_line(symbol, order)
    return ""


def _sell_result_line(symbol: str, status: str, order: Any, note: str = "") -> str:
    q, usd = _order_filled_qty_usd(order)
    if status in ("filled", "partially_filled") and (q > 0 or usd > 0):
        base = _format_executed_sell_line(symbol, q, usd)
        return f"{base} · {note}" if note else base
    return ""


def _format_executed_buy_line(symbol: str, order: Any) -> str:
    u = symbol.strip().upper()
    name = _company_name_sync(u)
    q, usd = _order_filled_qty_usd(order)
    return f"{u} | {name} | 매수 | 수량 {_fmt_qty(q)} | 금액 ${usd:,.2f}"


def _format_executed_sell_line(
    symbol: str, qty: float, amount_usd: float, note: str = ""
) -> str:
    u = symbol.strip().upper()
    name = _company_name_sync(u)
    base = f"{u} | {name} | 매도 | 수량 {_fmt_qty(qty)} | 금액 ${amount_usd:,.2f}"
    return f"{base} · {note}" if note else base


def load_analyst_decisions(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return list(data.get("decisions") or [])


def get_analyst_ai_score(symbol: str, path: Path) -> float | None:
    """최신 analyst JSON에서 해당 심볼의 ai_score.
    뉴스 없음·쿨다운 생략·분석 오류 행은 None (청산 판단 미사용; 매수 실행 스킵과 동일 기준).
    이때 JSON에는 ai_score=0.0이 들어갈 수 있어, 숫자만으로는 '미평가'와 구분할 수 없다."""
    if path.resolve() == ANALYST_OUTPUT_PATH.resolve():
        if not snapshot_valid_for_same_day_trading_session(path):
            return None
    want = symbol.strip().upper()
    for row in load_analyst_decisions(path):
        if str(row.get("symbol") or "").strip().upper() != want:
            continue
        # 명시 플래그가 있으면 Gemini 실제 호출분만 점수 청산에 사용.
        # (legacy JSON 호환: 플래그가 없으면 기존 휴리스틱으로 판정)
        if "gemini_invoked" in row and not bool(row.get("gemini_invoked")):
            return None
        if row.get("skipped_no_news"):
            return None
        if row.get("skipped_cooldown"):
            return None
        if row.get("error"):
            return None
        if "gemini_invoked" not in row:
            # 과거 스냅샷 대응: 실제 분석 결과로 보이는 경우만 허용
            if row.get("ai_action_in_json") is None:
                return None
        v = row.get("ai_score")
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    return None


def infer_trade_signal(row: dict[str, Any]) -> str:
    """analyst JSON의 trade_signal 또는 레거시 final_action + is_holding 보정."""
    ts = row.get("trade_signal")
    if isinstance(ts, str) and ts.strip():
        return ts.strip().upper()
    fa = str(row.get("final_action") or "HOLD").strip().upper()
    ih = bool(row.get("is_holding"))
    if fa == "BUY":
        return "ADD_BUY" if ih else "NEW_BUY"
    if fa == "SELL":
        return "SELL"
    return "WAIT"


def buy_notional_from_ai_score(ai_score: Any, signal: str) -> float | None:
    """신호별 히스테리시스 문턱을 적용해 달러 notional을 계산."""
    if ai_score is None:
        return None
    try:
        s = float(ai_score)
    except (TypeError, ValueError):
        return None
    need = score_min_add_buy() if signal == "ADD_BUY" else score_min_new_buy()
    if s < need:
        return None
    return max(need, min(SCORE_MAX_BUY, s))


def _effective_buy_notional(api: REST, desired: float) -> tuple[float | None, float]:
    """
    AI 기준 desired를 계좌 현금(cash) 이하로 맞춘 실주문 금액.
    buying_power(신용·레버리지)는 사용하지 않는다.
    반환: (주문 금액 또는 불가 시 None, 현금 스냅샷 USD).
    """
    cash = account_cash_usd(api)
    eff = min(float(desired), cash)
    if eff < MIN_BUY_NOTIONAL_USD:
        return None, cash
    return eff, cash


def _submit_buy_notional_capped(
    api: REST,
    symbol: str,
    notional: float,
    lines: list[str],
) -> Any | None:
    """현금 상한 notional로 시장가 매수. 기준가는 로그용(추정 수량 계산)으로만 사용."""
    eff, cash_snap = _effective_buy_notional(api, notional)
    if eff is None:
        return None
    _ = cash_snap
    if submit_buys_only_when_market_open():
        open_ok, open_msg = _alpaca_regular_session_open(api)
        if not open_ok:
            _ = open_msg
            return None
    px: float | None = None
    try:
        t = api.get_latest_trade(symbol)
        px = float(getattr(t, "price", 0) or 0)
    except Exception:
        px = None
    if not px or px <= 0:
        try:
            q = api.get_latest_quote(symbol)
            ask = float(getattr(q, "askprice", 0) or 0)
            bid = float(getattr(q, "bidprice", 0) or 0)
            px = ask if ask > 0 else (bid if bid > 0 else None)
        except Exception:
            px = None
    _ = px
    return api.submit_order(
        symbol=symbol,
        notional=eff,
        side="buy",
        type="market",
        time_in_force="day",
    )


def _submit_sell_qty_market(
    api: REST,
    symbol: str,
    qty: float,
    lines: list[str],
) -> Any | None:
    """시장가 매도 주문을 수량으로 명시 전송."""
    sqty = abs(float(qty))
    if sqty <= 0:
        return None
    return api.submit_order(
        symbol=symbol,
        qty=sqty,
        side="sell",
        type="market",
        time_in_force="day",
    )


def _has_open_order(api: REST, symbol: str, side: str) -> bool:
    """같은 심볼/방향의 미체결(open) 주문이 있으면 True."""
    try:
        orders = api.list_orders(status="open", limit=200)
    except Exception:
        return False
    want_sym = symbol.strip().upper()
    want_side = side.strip().lower()
    for o in orders:
        osym = str(getattr(o, "symbol", "") or "").strip().upper()
        oside = str(getattr(o, "side", "") or "").strip().lower()
        if osym == want_sym and oside == want_side:
            return True
    return False


def _load_tier_state() -> dict[str, Any]:
    if not TIER_STATE_PATH.is_file():
        return {"partial_tp_done": {}, "signal_confirm": {}}
    try:
        data = json.loads(TIER_STATE_PATH.read_text(encoding="utf-8"))
        if "partial_tp_done" not in data or not isinstance(data["partial_tp_done"], dict):
            data["partial_tp_done"] = {}
        if "signal_confirm" not in data or not isinstance(data["signal_confirm"], dict):
            data["signal_confirm"] = {}
        return data
    except (json.JSONDecodeError, OSError):
        return {"partial_tp_done": {}, "signal_confirm": {}}


def _save_tier_state(state: dict[str, Any]) -> None:
    TIER_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    TIER_STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _clear_partial_tp_symbol(state: dict[str, Any], symbol: str) -> None:
    state.setdefault("partial_tp_done", {}).pop(symbol, None)


def _signal_ready(state: dict[str, Any], symbol: str, direction: str) -> bool:
    """
    같은 방향 신호가 N회 연속일 때만 True.
    direction: "buy" | "sell"
    """
    conf = state.setdefault("signal_confirm", {})
    row = conf.setdefault(symbol, {"last_signal": "", "buy_count": 0, "sell_count": 0})
    last_signal = str(row.get("last_signal") or "")
    if last_signal == direction:
        key = "buy_count" if direction == "buy" else "sell_count"
        row[key] = int(row.get(key, 0) or 0) + 1
    else:
        row["last_signal"] = direction
        row["buy_count"] = 1 if direction == "buy" else 0
        row["sell_count"] = 1 if direction == "sell" else 0
    need = buy_confirmation_needed() if direction == "buy" else sell_confirmation_needed()
    key = "buy_count" if direction == "buy" else "sell_count"
    return int(row.get(key, 0) or 0) >= need


def _reset_signal_confirm(state: dict[str, Any], symbol: str) -> None:
    state.setdefault("signal_confirm", {}).pop(symbol, None)


def execute_signals_from_analyst_file(
    api: REST,
    path: Path,
    state: dict[str, Any],
) -> list[str]:
    """
    trade_signal: NEW_BUY / ADD_BUY / SELL / HOLD / WAIT
    - 신규 매수: 미보유 + Redis 쿨다운 아님
    - 추가 매수: 보유 + 포지션 가치 ≤ MAX_ADD_POSITION_USD
    - 신호 확인: 매수/매도 모두 연속 N회 확인 후 실행
    """
    decisions = load_analyst_decisions(path)
    lines: list[str] = []

    for row in decisions:
        if row.get("skipped_cooldown"):
            continue
        if row.get("skipped_no_news"):
            continue
        if row.get("error"):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        if not sym:
            continue

        positions = {p.symbol: p for p in api.list_positions()}
        sig = infer_trade_signal(row)

        if sig == "SELL":
            if sym not in positions:
                continue
            if not _signal_ready(state, sym, "sell"):
                continue
            age_sec = get_position_entry_age_sec(sym)
            min_hold = min_hold_sec_for_ai_sell()
            if age_sec is not None and age_sec < min_hold:
                continue
            try:
                if _has_open_order(api, sym, "sell"):
                    continue
                pos = positions[sym]
                qty_close = float(getattr(pos, "qty", 0) or 0)
                close_order = _submit_sell_qty_market(api, sym, qty_close, lines)
                if close_order is None:
                    continue
                status, latest = _wait_order_terminal(api, close_order)
                _clear_partial_tp_symbol(state, sym)
                line = _sell_result_line(sym, status, latest)
                if line:
                    lines.append(line)
                fq, _ = _order_filled_qty_usd(latest)
                if fq > 0:
                    record_sell_success(sym)
                    clear_position_entry(sym)
                    _reset_signal_confirm(state, sym)
            except Exception:
                pass
            continue

        if sig not in ("NEW_BUY", "ADD_BUY"):
            _reset_signal_confirm(state, sym)
            continue

        if not _signal_ready(state, sym, "buy"):
            continue

        notional = buy_notional_from_ai_score(row.get("ai_score"), sig)
        if notional is None:
            continue

        if executor_buys_disabled():
            continue

        # Alpaca short 포지션(qty<0)에서 BUY 신호가 오면 먼저 숏을 청산한다.
        # 기존에는 "이미 보유"로 분류되어 신규 매수가 막힐 수 있었다.
        if sym in positions:
            try:
                cur_qty = float(getattr(positions[sym], "qty", 0) or 0)
            except (TypeError, ValueError):
                cur_qty = 0.0
            if cur_qty < 0:
                try:
                    api.close_position(sym)
                    _clear_partial_tp_symbol(state, sym)
                except Exception:
                    pass
                continue

        if sig == "NEW_BUY":
            if is_buy_cooldown_active(sym):
                continue
            if is_sell_cooldown_active(sym):
                continue
            if sym in positions:
                continue
            if _has_open_order(api, sym, "buy"):
                continue
            try:
                o = _submit_buy_notional_capped(api, sym, notional, lines)
                if o is None:
                    continue
                status, latest = _wait_order_terminal(api, o)
                fq, _ = _order_filled_qty_usd(latest)
                if fq > 0:
                    record_buy_success(sym)
                    mark_position_entry_if_absent(sym)
                    _reset_signal_confirm(state, sym)
                _clear_partial_tp_symbol(state, sym)
                line = _buy_result_line(sym, status, latest)
                if line:
                    lines.append(line)
            except Exception:
                pass
            continue

        # ADD_BUY
        if sym not in positions:
            continue
        pos = positions[sym]
        mv = float(getattr(pos, "market_value", 0) or 0)
        if mv > MAX_ADD_POSITION_USD:
            continue
        if _has_open_order(api, sym, "buy"):
            continue
        try:
            o = _submit_buy_notional_capped(api, sym, notional, lines)
            if o is None:
                continue
            status, latest = _wait_order_terminal(api, o)
            fq, _ = _order_filled_qty_usd(latest)
            if fq > 0:
                record_buy_success(sym)
                mark_position_entry_if_absent(sym)
                _reset_signal_confirm(state, sym)
            line = _buy_result_line(sym, status, latest)
            if line:
                lines.append(line)
        except Exception:
            pass

    _save_tier_state(state)
    return lines


def check_risk_and_manage_positions(
    api: REST,
    analyst_path: Path,
    state: dict[str, Any],
) -> list[str]:
    """
    -5%: Panic 전량 매도.
    +15% 또는 최신 AI 점수 < 임계값: 전량 매도.
    +7% (1회): 보유 수량의 50% 시장가 매도.
    """
    lines: list[str] = []
    partial_done: dict[str, bool] = state.setdefault("partial_tp_done", {})

    positions = list(api.list_positions())
    held = {p.symbol for p in positions}

    for sym in list(partial_done.keys()):
        if sym not in held:
            del partial_done[sym]

    for pos in positions:
        sym = str(getattr(pos, "symbol", "") or "")
        if not sym:
            continue
        pct = position_unrealized_pct(pos)
        qty = float(getattr(pos, "qty", 0) or 0)
        mv = float(getattr(pos, "market_value", 0) or 0)

        if pct <= STOP_LOSS_PCT:
            try:
                close_order = _submit_sell_qty_market(api, sym, qty, lines)
                if close_order is None:
                    continue
                status, latest = _wait_order_terminal(api, close_order)
                _clear_partial_tp_symbol(state, sym)
                line = _sell_result_line(sym, status, latest, "Panic 손절(≤-5%)")
                if line:
                    lines.append(line)
                fq, _ = _order_filled_qty_usd(latest)
                if fq > 0:
                    record_sell_success(sym)
                    clear_position_entry(sym)
                    _reset_signal_confirm(state, sym)
            except Exception:
                pass
            continue

        ai = get_analyst_ai_score(sym, analyst_path)
        score_exit = ai is not None and ai < analyst_exit_score_lt()
        if score_exit:
            age_sec = get_position_entry_age_sec(sym)
            min_hold = min_hold_sec_for_ai_sell()
            if age_sec is not None and age_sec < min_hold:
                score_exit = False
        if pct >= FULL_TP_PCT or score_exit:
            try:
                close_order = _submit_sell_qty_market(api, sym, qty, lines)
                if close_order is None:
                    continue
                status, latest = _wait_order_terminal(api, close_order)
                _clear_partial_tp_symbol(state, sym)
                parts: list[str] = []
                if pct >= FULL_TP_PCT:
                    parts.append(f"2차 익절(+{FULL_TP_PCT:.0f}%)")
                if score_exit and ai is not None:
                    parts.append(f"분석점수 {ai:.0f}<{analyst_exit_score_lt():.0f}")
                note = " · ".join(parts) if parts else "전량 청산"
                line = _sell_result_line(sym, status, latest, note)
                if line:
                    lines.append(line)
                fq, _ = _order_filled_qty_usd(latest)
                if fq > 0:
                    record_sell_success(sym)
                    clear_position_entry(sym)
                    _reset_signal_confirm(state, sym)
            except Exception:
                pass
            continue

        if pct >= PARTIAL_TP_PCT and not partial_done.get(sym, False):
            half = round(qty * PARTIAL_TP_FRACTION, 8)
            if half <= 0:
                continue
            try:
                close_order = _submit_sell_qty_market(api, sym, half, lines)
                if close_order is None:
                    continue
                status, latest = _wait_order_terminal(api, close_order)
                partial_done[sym] = True
                line = _sell_result_line(sym, status, latest, f"1차 익절 50% (수익률 {pct:+.1f}%)")
                if line:
                    lines.append(line)
            except Exception:
                pass

    _save_tier_state(state)
    return lines


async def run_orders_then_report(path: Path | None = None) -> bool:
    load_project_env()
    p = path or ANALYST_OUTPUT_PATH

    def _go() -> tuple[list[str], float, float, list[tuple[str, float]], float | None, bool]:
        api = _rest()
        if fractional_trading_enabled_from_env():
            ensure_fractional_trading(api)
        st = _load_tier_state()
        if path is None:
            ok, msg = validate_same_day_analyst_snapshot_for_orders(p)
            if not ok:
                _ = msg
                exec_lines: list[str] = []
                eq, bp = account_equity_buying_power(api)
                pos = api.list_positions()
                pnls = positions_pnl_list(pos)
                pup = portfolio_unrealized_pct(pos)
                return exec_lines, eq, bp, pnls, pup, False
        exec_lines = execute_signals_from_analyst_file(api, p, st)
        eq, bp = account_equity_buying_power(api)
        pos = api.list_positions()
        pnls = positions_pnl_list(pos)
        pup = portfolio_unrealized_pct(pos)
        return exec_lines, eq, bp, pnls, pup, True

    exec_lines, equity, bp, pnls, pup, applied = await asyncio.to_thread(_go)
    if exec_lines:
        await send_miji_report(exec_lines, equity, bp, pnls, pup)
    return applied


async def run_risk_once_then_report(path: Path | None = None) -> list[str]:
    """리스크 규칙(손절/익절/점수청산) 1회 실행 후 이벤트가 있으면 텔레그램 보고."""
    load_project_env()
    ap = path or ANALYST_OUTPUT_PATH

    def _go() -> tuple[list[str], float, float, list[tuple[str, float]], float | None]:
        api = _rest()
        st = _load_tier_state()
        risk_lines = check_risk_and_manage_positions(api, ap, st)
        eq, bp = account_equity_buying_power(api)
        pos = api.list_positions()
        pnls = positions_pnl_list(pos)
        pup = portfolio_unrealized_pct(pos)
        return risk_lines, eq, bp, pnls, pup

    risk_lines, equity, bp, pnls, pup = await asyncio.to_thread(_go)
    if risk_lines:
        await send_miji_report(risk_lines, equity, bp, pnls, pup)
    return risk_lines


async def wait_until_agents_window_executor() -> None:
    """미국 정규장 기준 에이전트 활성 구간(개장 30분 전~종료)까지 대기."""
    while True:
        ok, reason = agents_should_run_now_et()
        if ok:
            return
        logger.info("실행기 대기(장외): %s", reason)
        await asyncio.sleep(60)


async def monitoring_loop_forever(analyst_path: Path | None = None) -> None:
    """1분마다 리스크·분할 익절. 이벤트 발생 시 텔레그램 보고. 정규장 종료 시 루프 종료."""
    load_project_env()
    ap = analyst_path or ANALYST_OUTPUT_PATH

    def _bootstrap_fractional() -> None:
        api = _rest()
        if fractional_trading_enabled_from_env():
            ensure_fractional_trading(api)

    await asyncio.to_thread(_bootstrap_fractional)

    while True:
        if not ignore_market_hours_for_agents():
            ok, reason = agents_should_run_now_et()
            if not ok:
                logger.info("모니터 루프 종료(장외): %s", reason)
                return

        def _tick() -> tuple[list[str], float, float, list[tuple[str, float]], float | None]:
            api = _rest()
            st = _load_tier_state()
            risk_lines = check_risk_and_manage_positions(api, ap, st)
            eq, bp = account_equity_buying_power(api)
            pos = api.list_positions()
            pnls = positions_pnl_list(pos)
            pup = portfolio_unrealized_pct(pos)
            return risk_lines, eq, bp, pnls, pup

        risk_lines, equity, bp, pnls, pup = await asyncio.to_thread(_tick)
        logger.info(
            "monitor equity=%.2f buying_power=%.2f holdings=%s",
            equity,
            bp,
            pnls,
        )
        for line in risk_lines:
            await send_miji_report([line], equity, bp, pnls, pup)
        await asyncio.sleep(MONITOR_INTERVAL_SEC)


def main() -> None:
    parser = argparse.ArgumentParser(description="Miji-Metrix Alpaca 실행·모니터링")
    parser.add_argument(
        "--orders-only",
        action="store_true",
        help="analyst JSON 기준 주문·보고만 하고 종료",
    )
    parser.add_argument(
        "--monitor-only",
        action="store_true",
        help="1분 리스크 모니터링 루프만(일반 운용에서는 비권장)",
    )
    parser.add_argument(
        "--analyst-path",
        type=str,
        default="",
        help=(
            f"analyst JSON 경로. 미지정 시 {ANALYST_OUTPUT_PATH.name} "
            f"(당일 ET·매매일 `generated_at` 검증). 직접 지정 시 검증 생략."
        ),
    )
    args = parser.parse_args()
    if args.orders_only and args.monitor_only:
        parser.error("--orders-only 와 --monitor-only 는 동시에 사용할 수 없습니다.")

    ap = Path(args.analyst_path) if args.analyst_path else None

    async def _run() -> None:
        listener = setup_logging("miji_metrix")
        try:
            if args.orders_only:
                await wait_until_agents_window_executor()
                await run_orders_then_report(ap)
            elif args.monitor_only:
                while True:
                    await wait_until_agents_window_executor()
                    await monitoring_loop_forever(ap)
            else:
                # 기본 모드는 대기형. 신호 주문·리스크 점검은 analyst 트리거 경로에서 수행한다.
                while True:
                    await wait_until_agents_window_executor()
                    logger.info("대기 모드: 신호/리스크는 analyst 트리거에서 처리")
                    await asyncio.sleep(60)
        finally:
            listener.stop()

    asyncio.run(_run())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
