"""Miji-Metrix 보고용 텔레그램 메시지 포맷·전송 (`telegram_client` 래퍼)."""

from __future__ import annotations

from typing import Sequence

from .telegram_client import send_telegram_message


def format_miji_report(
    execution_lines: Sequence[str],
    equity: float,
    buying_power: float,
    position_pnls: Sequence[tuple[str, float]],
    portfolio_unrealized_pct: float | None,
) -> str:
    """
    [Miji-Metrix Report] 고정 형식.

    execution_lines: 스킵·실패 등은 짧은 문장, 실제 체결만
      `티커 | 기업명 | 매수/매도 | 수량 … | 금액 …` 형태 권장.
    position_pnls: (심볼, 종목별 미실현 수익률%) 튜플 목록.
    portfolio_unrealized_pct: 보유 전체 기준 미실현 수익률(%). 보유 없으면 None.
    """
    _ = buying_power  # executor 보고에서는 매수가능(buying power)을 노출하지 않음
    lines: list[str] = ["[Miji-Metrix][EXECUTOR] Report", ""]
    for ex in execution_lines:
        lines.append(ex)
        lines.append("")
    lines.append("────────")
    # 정수 반올림(,.0f) 때문에 소폭 변동이 모두 같은 숫자로 보일 수 있어 소수 2자리로 표시한다.
    lines.append(f"잔고: ${equity:,.2f}")
    if portfolio_unrealized_pct is None:
        lines.append("수익률: — (보유 없음)")
    else:
        lines.append(f"수익률: {portfolio_unrealized_pct:+.2f}% (포트폴리오 미실현)")
    if position_pnls:
        parts = [f"{sym} {pct:+.1f}%" for sym, pct in position_pnls]
        lines.append(f"종목별: {', '.join(parts)}")
    else:
        lines.append("종목별: —")
    return "\n".join(lines)


async def send_miji_report(
    execution_lines: Sequence[str],
    equity: float,
    buying_power: float,
    position_pnls: Sequence[tuple[str, float]],
    portfolio_unrealized_pct: float | None,
) -> int:
    """포맷 후 전송. message_id 반환."""
    text = format_miji_report(
        execution_lines, equity, buying_power, position_pnls, portfolio_unrealized_pct
    )
    return await send_telegram_message(text)
