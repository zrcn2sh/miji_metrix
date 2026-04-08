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
from common.trade_redis import is_buy_cooldown_active, record_buy_success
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
SCORE_MIN_BUY = 70.0
SCORE_MAX_BUY = 100.0

# 리스크·익절 (%)
STOP_LOSS_PCT = -5.0
PARTIAL_TP_PCT = 7.0
FULL_TP_PCT = 15.0
ANALYST_EXIT_SCORE_LT = 40.0
PARTIAL_TP_FRACTION = 0.5

# 추가 매수 허용: 보유 포지션 시가총액이 이 값(USD) 이하일 때만
MAX_ADD_POSITION_USD = 300.0

# Alpaca notional 최소(분할 매수 일반 규칙에 맞춤)
MIN_BUY_NOTIONAL_USD = 1.0

MONITOR_INTERVAL_SEC = 60

logger = logging.getLogger("miji_metrix.executor")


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
    if q is None or q <= 0:
        return "—"
    s = f"{q:.8f}".rstrip("0").rstrip(".")
    return s or "—"


def _order_filled_qty_usd(order: Any) -> tuple[float, float]:
    fap = getattr(order, "filled_avg_price", None)
    fq = getattr(order, "filled_qty", None)
    try:
        fp = float(fap) if fap is not None else 0.0
        q = float(fq) if fq is not None else 0.0
    except (TypeError, ValueError):
        fp, q = 0.0, 0.0
    if fp > 0 and q > 0:
        return q, fp * q
    n = getattr(order, "notional", None)
    if n is not None:
        try:
            return 0.0, float(n)
        except (TypeError, ValueError):
            pass
    return 0.0, 0.0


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
    """최신 analyst JSON에서 해당 심볼의 ai_score. 뉴스 없음 스킵이면 None (청산 판단에 미사용)."""
    if path.resolve() == ANALYST_OUTPUT_PATH.resolve():
        if not snapshot_valid_for_same_day_trading_session(path):
            return None
    want = symbol.strip().upper()
    for row in load_analyst_decisions(path):
        if str(row.get("symbol") or "").strip().upper() != want:
            continue
        if row.get("skipped_no_news"):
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


def buy_notional_from_ai_score(ai_score: Any) -> float | None:
    """70~100 점을 달러 금액으로 매핑. None/비정상 시 None."""
    if ai_score is None:
        return None
    try:
        s = float(ai_score)
    except (TypeError, ValueError):
        return None
    if s < SCORE_MIN_BUY:
        return None
    return max(SCORE_MIN_BUY, min(SCORE_MAX_BUY, s))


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
    """현금 잔고를 넘지 않도록 notional을 줄여 시장가 매수. 불가면 lines에 사유만 남기고 None."""
    eff, cash_snap = _effective_buy_notional(api, notional)
    if eff is None:
        lines.append(
            f"{symbol} 매수 스킵 (현금 ${cash_snap:,.0f}, "
            f"AI 주문 ${notional:,.0f} 반영 불가 — 최소 ${MIN_BUY_NOTIONAL_USD:.0f} 이상 필요)",
        )
        return None
    if eff < notional:
        lines.append(
            f"{symbol} 매수액 ${notional:,.0f} → ${eff:,.0f} (현금 상한 ${cash_snap:,.0f})",
        )
    if submit_buys_only_when_market_open():
        open_ok, open_msg = _alpaca_regular_session_open(api)
        if not open_ok:
            lines.append(f"{symbol} 실행결과: {open_msg} — 매수 미실행")
            return None
    return api.submit_order(
        symbol=symbol,
        notional=eff,
        side="buy",
        type="market",
        time_in_force="day",
    )


def _load_tier_state() -> dict[str, Any]:
    if not TIER_STATE_PATH.is_file():
        return {"partial_tp_done": {}}
    try:
        data = json.loads(TIER_STATE_PATH.read_text(encoding="utf-8"))
        if "partial_tp_done" not in data or not isinstance(data["partial_tp_done"], dict):
            data["partial_tp_done"] = {}
        return data
    except (json.JSONDecodeError, OSError):
        return {"partial_tp_done": {}}


def _save_tier_state(state: dict[str, Any]) -> None:
    TIER_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    TIER_STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _clear_partial_tp_symbol(state: dict[str, Any], symbol: str) -> None:
    state.setdefault("partial_tp_done", {}).pop(symbol, None)


def execute_signals_from_analyst_file(
    api: REST,
    path: Path,
    state: dict[str, Any],
) -> list[str]:
    """
    trade_signal: NEW_BUY / ADD_BUY / SELL / HOLD / WAIT
    - 신규 매수: 미보유 + Redis 쿨다운 아님
    - 추가 매수: 보유 + 포지션 가치 ≤ MAX_ADD_POSITION_USD
    """
    decisions = load_analyst_decisions(path)
    lines: list[str] = []

    for row in decisions:
        if row.get("skipped_cooldown"):
            sym = str(row.get("symbol") or "").strip().upper()
            lines.append(f"{sym} 스킵 (Redis 매수 후 1h 분석 쿨다운, 분석 미적용)")
            continue
        if row.get("skipped_no_news"):
            sym = str(row.get("symbol") or "").strip().upper()
            lines.append(f"{sym} 스킵 (신규 뉴스 없음, 분석·주문 신호 미적용)")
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
                lines.append(f"{sym} 매도 스킵 (보유 없음)")
                continue
            try:
                pos = positions[sym]
                mv = float(getattr(pos, "market_value", 0) or 0)
                qty_close = abs(float(getattr(pos, "qty", 0) or 0))
                api.close_position(sym)
                _clear_partial_tp_symbol(state, sym)
                lines.append(_format_executed_sell_line(sym, qty_close, mv))
            except Exception as e:
                lines.append(f"{sym} 매도 실패 ({e})")
            continue

        if sig not in ("NEW_BUY", "ADD_BUY"):
            continue

        notional = buy_notional_from_ai_score(row.get("ai_score"))
        if notional is None:
            lines.append(
                f"{sym} 매수 스킵 (AI 점수 없음 또는 {SCORE_MIN_BUY:.0f}점 미만)",
            )
            continue

        if executor_buys_disabled():
            lines.append(f"{sym} 매수 스킵 (EXECUTOR_DISABLE_BUYS 활성화 — 매수 주문 전면 비활성)")
            continue

        if sig == "NEW_BUY":
            if is_buy_cooldown_active(sym):
                lines.append(f"{sym} 신규 매수 스킵 (Redis 매수 후 1h 쿨다운)")
                continue
            if sym in positions:
                lines.append(f"{sym} 신규 매수 스킵 (이미 보유)")
                continue
            try:
                o = _submit_buy_notional_capped(api, sym, notional, lines)
                if o is None:
                    continue
                record_buy_success(sym)
                _clear_partial_tp_symbol(state, sym)
                lines.append(_format_executed_buy_line(sym, o))
            except Exception as e:
                lines.append(f"{sym} 신규 매수 실패 ({e})")
            continue

        # ADD_BUY
        if sym not in positions:
            lines.append(f"{sym} 추가 매수 스킵 (미보유)")
            continue
        pos = positions[sym]
        mv = float(getattr(pos, "market_value", 0) or 0)
        if mv > MAX_ADD_POSITION_USD:
            lines.append(
                f"{sym} 추가 매수 스킵 (보유 평가액 ${mv:,.0f} > ${MAX_ADD_POSITION_USD:.0f})",
            )
            continue
        try:
            o = _submit_buy_notional_capped(api, sym, notional, lines)
            if o is None:
                continue
            record_buy_success(sym)
            lines.append(_format_executed_buy_line(sym, o))
        except Exception as e:
            lines.append(f"{sym} 추가 매수 실패 ({e})")

    _save_tier_state(state)
    return lines


def check_risk_and_manage_positions(
    api: REST,
    analyst_path: Path,
    state: dict[str, Any],
) -> list[str]:
    """
    -5%: Panic 전량 매도.
    +15% 또는 최신 AI 점수 < 40: 전량 매도.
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
                qty_close = abs(float(getattr(pos, "qty", 0) or 0))
                api.close_position(sym)
                _clear_partial_tp_symbol(state, sym)
                lines.append(
                    _format_executed_sell_line(sym, qty_close, mv, "Panic 손절(≤-5%)"),
                )
            except Exception as e:
                lines.append(f"{sym} Panic 손절 실패 ({e})")
            continue

        ai = get_analyst_ai_score(sym, analyst_path)
        score_exit = ai is not None and ai < ANALYST_EXIT_SCORE_LT
        if pct >= FULL_TP_PCT or score_exit:
            try:
                qty_close = abs(float(getattr(pos, "qty", 0) or 0))
                api.close_position(sym)
                _clear_partial_tp_symbol(state, sym)
                parts: list[str] = []
                if pct >= FULL_TP_PCT:
                    parts.append(f"2차 익절(+{FULL_TP_PCT:.0f}%)")
                if score_exit and ai is not None:
                    parts.append(f"분석점수 {ai:.0f}<{ANALYST_EXIT_SCORE_LT:.0f}")
                note = " · ".join(parts) if parts else "전량 청산"
                lines.append(_format_executed_sell_line(sym, qty_close, mv, note))
            except Exception as e:
                lines.append(f"{sym} 전량 매도 실패 ({e})")
            continue

        if pct >= PARTIAL_TP_PCT and not partial_done.get(sym, False):
            half = round(qty * PARTIAL_TP_FRACTION, 8)
            if half <= 0:
                continue
            try:
                api.close_position(sym, qty=half)
                partial_done[sym] = True
                est = mv * PARTIAL_TP_FRACTION
                lines.append(
                    _format_executed_sell_line(
                        sym,
                        abs(half),
                        est,
                        f"1차 익절 50% (수익률 {pct:+.1f}%)",
                    ),
                )
            except Exception as e:
                lines.append(f"{sym} 1차 익절(50%) 실패 ({e})")

    _save_tier_state(state)
    return lines


async def run_orders_then_report(path: Path | None = None) -> None:
    load_project_env()
    p = path or ANALYST_OUTPUT_PATH

    def _go() -> tuple[list[str], float, float, list[tuple[str, float]], float | None]:
        api = _rest()
        if fractional_trading_enabled_from_env():
            ensure_fractional_trading(api)
        st = _load_tier_state()
        if path is None:
            ok, msg = validate_same_day_analyst_snapshot_for_orders(p)
            if not ok:
                exec_lines = [f"매매 신호 미적용: {msg}"]
                eq, bp = account_equity_buying_power(api)
                pos = api.list_positions()
                pnls = positions_pnl_list(pos)
                pup = portfolio_unrealized_pct(pos)
                return exec_lines, eq, bp, pnls, pup
        exec_lines = execute_signals_from_analyst_file(api, p, st)
        eq, bp = account_equity_buying_power(api)
        pos = api.list_positions()
        pnls = positions_pnl_list(pos)
        pup = portfolio_unrealized_pct(pos)
        return exec_lines, eq, bp, pnls, pup

    exec_lines, equity, bp, pnls, pup = await asyncio.to_thread(_go)
    display = exec_lines if exec_lines else ["(주문 없음 또는 analyst 파일/신호 없음)"]
    await send_miji_report(display, equity, bp, pnls, pup)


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
        help="1분 모니터링 루프만",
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
                while True:
                    await wait_until_agents_window_executor()
                    await run_orders_then_report(ap)
                    await monitoring_loop_forever(ap)
        finally:
            listener.stop()

    asyncio.run(_run())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
