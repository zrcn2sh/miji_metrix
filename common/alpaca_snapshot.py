"""Alpaca 계좌·포지션 스냅샷 (잔고·수익률). 실행기·텔레그램 명령 등에서 공용."""

from __future__ import annotations

from typing import Any

from alpaca_trade_api.rest import REST


def position_unrealized_pct(pos: Any) -> float:
    """보유 수익률(%). cost_basis·unrealized_pl 기준."""
    try:
        cost = float(getattr(pos, "cost_basis", None) or 0)
        upl = float(getattr(pos, "unrealized_pl", None) or 0)
    except (TypeError, ValueError):
        return 0.0
    if cost <= 0:
        return 0.0
    return (upl / cost) * 100.0


def account_equity_buying_power(api: REST) -> tuple[float, float]:
    acct = api.get_account()
    return float(acct.equity), float(acct.buying_power)


def account_cash_usd(api: REST) -> float:
    """매수 상한용 현금(cash) USD. buying_power(신용·레버 포함)와 별도."""
    acct = api.get_account()
    try:
        return max(0.0, float(acct.cash))
    except (TypeError, ValueError):
        return 0.0


def positions_pnl_list(positions: list[Any]) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    for p in positions:
        sym = str(getattr(p, "symbol", "") or "")
        if not sym:
            continue
        out.append((sym, position_unrealized_pct(p)))
    return out


def portfolio_unrealized_pct(positions: list[Any]) -> float | None:
    """보유 전체 미실현 수익률(%). 포지션 없거나 원가 합 0이면 None."""
    if not positions:
        return None
    total_cost = 0.0
    total_upl = 0.0
    for p in positions:
        try:
            c = float(getattr(p, "cost_basis", None) or 0)
            u = float(getattr(p, "unrealized_pl", None) or 0)
        except (TypeError, ValueError):
            continue
        total_cost += c
        total_upl += u
    if total_cost <= 0:
        return None
    return (total_upl / total_cost) * 100.0


def position_current_price_usd(pos: Any) -> float | None:
    """종목 현재가(USD). Alpaca `current_price` 우선, 없으면 market_value/qty."""
    try:
        cp = getattr(pos, "current_price", None)
        if cp is not None:
            v = float(cp)
            if v > 0:
                return v
    except (TypeError, ValueError):
        pass
    try:
        mv = float(getattr(pos, "market_value", None) or 0)
        q = float(getattr(pos, "qty", None) or 0)
        if q != 0:
            v = abs(mv / q)
            if v > 0:
                return v
    except (TypeError, ValueError):
        pass
    return None


def format_portfolio_status_message() -> str:
    """Alpaca 동기 조회. 잔고·포트폴리오 미실현 수익률·종목별 현재가·수량·손익."""
    from .env_util import load_project_env

    load_project_env()
    api = REST()
    eq, _ = account_equity_buying_power(api)
    positions = list(api.list_positions())
    pup = portfolio_unrealized_pct(positions)
    lines: list[str] = [
        "[Miji-Metrix] 보유·잔고 (조회 시점·현재가 기준)",
        "",
        f"잔고(Equity): ${eq:,.2f}",
    ]
    if pup is None:
        lines.append("포트폴리오 수익률: — (보유 없음)")
    else:
        lines.append(f"포트폴리오 수익률: {pup:+.2f}% (원가 대비 미실현, 현재 시세 반영)")
    lines.append("")
    if not positions:
        lines.append("보유 종목: 없음")
    else:
        lines.append("보유 종목:")
        for p in sorted(positions, key=lambda x: str(getattr(x, "symbol", ""))):
            sym = str(getattr(p, "symbol", "") or "")
            if not sym:
                continue
            try:
                q = float(getattr(p, "qty", 0) or 0)
            except (TypeError, ValueError):
                q = 0.0
            upl = float(getattr(p, "unrealized_pl", 0) or 0)
            pct = position_unrealized_pct(p)
            px = position_current_price_usd(p)
            px_s = f"${px:,.2f}" if px is not None else "—"
            lines.append(
                f"  · {sym}  현재가 {px_s}  수량 {q:+.3f}  수익률 {pct:+.1f}%  미실현손익 ${upl:+,.2f}",
            )
    return "\n".join(lines)
