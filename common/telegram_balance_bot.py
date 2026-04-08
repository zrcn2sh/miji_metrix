"""
텔레그램 명령 봇 (폴링): 잔고·스캐너·뉴스·애널리스트.

프로젝트 루트에서:
  python -m common.telegram_balance_bot

- TELEGRAM_BALANCE_COMMAND(기본 balance) → /balance : 잔고·보유 수익률
- TELEGRAM_SCANNER_COMMAND(기본 scan) → /scan : S&P 500 스캐너 전체 실행
- TELEGRAM_NEWS_COMMAND(기본 news) → /news : Redis 스캔 종목(target_stocks) 뉴스
- TELEGRAM_ANALYST_COMMAND(기본 analyst) → /analyst : Redis∪보유 티커 애널리스트(Gemini)
- TELEGRAM_RUN_COMMAND(기본 run) → /run : 스캐너 → 애널리스트 → 실행기 순차 실행(장전·비개장 사유는 각 단계 텔레그램 보고에 따름)

지정된 TELEGRAM_CHAT_ID와 같은 채팅에서만 응답한다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from .alpaca_snapshot import format_portfolio_status_message
from .env_util import load_project_env
from .scan_tickers_news import build_scanned_tickers_news_chunks
from .telegram_client import get_telegram_config
from .trade_redis import load_target_stocks

logger = logging.getLogger("miji_metrix.telegram_balance")


def _allowed_chat(update: Update) -> bool:
    load_project_env()
    allowed = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not allowed or not update.effective_chat:
        return False
    return str(update.effective_chat.id) == allowed


async def _ensure_authorized(update: Update) -> bool:
    """TELEGRAM_CHAT_ID 와 일치하면 True. 아니면 안내 메시지·로그 후 False."""
    if _allowed_chat(update):
        return True
    cid = update.effective_chat.id if update.effective_chat else None
    logger.warning(
        "텔레그램 명령 거부: chat_id=%s (TELEGRAM_CHAT_ID 와 불일치)",
        cid,
    )
    em = update.effective_message
    if em:
        try:
            await em.reply_text(
                "이 채팅은 .env 의 TELEGRAM_CHAT_ID 와 일치하지 않아 명령을 실행할 수 없습니다.\n"
                "봇과 대화 중인 채팅 ID를 확인한 뒤 .env 를 맞추세요.",
            )
        except Exception as e:
            logger.warning("거부 안내 전송 실패: %s", e)
    return False


async def _cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    try:
        text = await asyncio.to_thread(format_portfolio_status_message)
    except Exception as e:
        logger.exception("잔고 조회 실패")
        text = f"조회 실패: {e}"
    await update.message.reply_text(text[:4090])


async def _cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    await update.message.reply_text(
        "[Miji-Metrix] 스캐너 실행 중… (S&P 500 전체, 수 분 걸릴 수 있습니다)",
    )
    try:
        from agents.scanner.scanner import run_scan_with_notifications_async

        await run_scan_with_notifications_async()
        await update.message.reply_text("스캐너 실행이 완료되었습니다.")
    except Exception as e:
        logger.exception("스캐너 실패")
        await update.message.reply_text(f"스캐너 실패: {e}"[:4090])


async def _cmd_news(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    await update.message.reply_text("[Miji-Metrix] 스캔 종목 뉴스 한글 요약 중…")
    try:
        chunks = await asyncio.to_thread(build_scanned_tickers_news_chunks)
    except Exception as e:
        logger.exception("뉴스 조회 실패")
        await update.message.reply_text(f"뉴스 조회 실패: {e}"[:4090])
        return
    for chunk in chunks:
        await update.message.reply_text(chunk[:4090])


async def _cmd_analyst(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    try:
        from agents.analyst.analyst import fetch_alpaca_holdings_sync, run_analysis

        redis_part = await asyncio.to_thread(load_target_stocks)
        holdings = await asyncio.to_thread(fetch_alpaca_holdings_sync)
        tickers = sorted(set(redis_part) | holdings)
        await run_analysis(
            tickers,
            holdings=holdings,
            send_telegram=True,
            target_stocks_from_redis=redis_part,
            send_telegram_lifecycle=True,
        )
    except Exception as e:
        logger.exception("애널리스트 실패")
        await update.message.reply_text(f"애널리스트 실패: {e}"[:4090])


async def _cmd_run(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """스캐너 → 애널리스트 → 실행기. 장전/비개장 사유는 실행기·분석 기존 텔레그램 보고에 위임."""
    if not await _ensure_authorized(update):
        return
    await update.message.reply_text(
        "[Miji-Metrix] /run: 스캐너 → 애널리스트 → 실행기 순으로 진행합니다.\n"
        "(장전·비개장 등 상세 사유는 단계별 자동 보고를 확인하세요.)",
    )
    try:
        from agents.scanner.scanner import run_scan_with_notifications_async

        await run_scan_with_notifications_async()
    except Exception as e:
        logger.exception("run: 스캐너 실패")
        await update.message.reply_text(f"[run] 스캐너 실패: {e}"[:4090])
        return
    await update.message.reply_text("[run] 1/3 스캐너 완료")

    try:
        from agents.analyst.analyst import fetch_alpaca_holdings_sync, run_analysis

        redis_part = await asyncio.to_thread(load_target_stocks)
        holdings = await asyncio.to_thread(fetch_alpaca_holdings_sync)
        tickers = sorted(set(redis_part) | holdings)
        await run_analysis(
            tickers,
            holdings=holdings,
            send_telegram=True,
            target_stocks_from_redis=redis_part,
            send_telegram_lifecycle=False,
        )
    except Exception as e:
        logger.exception("run: 애널리스트 실패")
        await update.message.reply_text(f"[run] 애널리스트 실패: {e}"[:4090])
        return
    await update.message.reply_text("[run] 2/3 애널리스트 완료")

    try:
        from agents.executor.executor import run_orders_then_report

        await run_orders_then_report()
    except Exception as e:
        logger.exception("run: 실행기 실패")
        await update.message.reply_text(f"[run] 실행기 실패: {e}"[:4090])
        return
    await update.message.reply_text(
        "[run] 3/3 실행기 완료 (잔고·주문 줄은 [Miji-Metrix Report] 메시지를 확인하세요.)",
    )


def _balance_command_name() -> str:
    load_project_env()
    raw = os.getenv("TELEGRAM_BALANCE_COMMAND", "balance").strip().lower()
    if not raw or not re.match(r"^[a-z][a-z0-9_]{0,31}$", raw):
        return "balance"
    return raw


def _scanner_command_name() -> str:
    load_project_env()
    raw = os.getenv("TELEGRAM_SCANNER_COMMAND", "scan").strip().lower()
    if not raw or not re.match(r"^[a-z][a-z0-9_]{0,31}$", raw):
        return "scan"
    return raw


def _news_command_name() -> str:
    load_project_env()
    raw = os.getenv("TELEGRAM_NEWS_COMMAND", "news").strip().lower()
    if not raw or not re.match(r"^[a-z][a-z0-9_]{0,31}$", raw):
        return "news"
    return raw


def _analyst_command_name() -> str:
    load_project_env()
    raw = os.getenv("TELEGRAM_ANALYST_COMMAND", "analyst").strip().lower()
    if not raw or not re.match(r"^[a-z][a-z0-9_]{0,31}$", raw):
        return "analyst"
    return raw


def _run_command_name() -> str:
    load_project_env()
    raw = os.getenv("TELEGRAM_RUN_COMMAND", "run").strip().lower()
    if not raw or not re.match(r"^[a-z][a-z0-9_]{0,31}$", raw):
        return "run"
    return raw


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    load_project_env()
    token, _ = get_telegram_config()
    cmd_b = _balance_command_name()
    cmd_s = _scanner_command_name()
    cmd_n = _news_command_name()
    cmd_a = _analyst_command_name()
    cmd_r = _run_command_name()
    cmds = {cmd_b, cmd_s, cmd_n, cmd_a, cmd_r}
    if len(cmds) < 5:
        logger.error(
            "TELEGRAM_*_COMMAND 다섯 개는 서로 달라야 합니다: balance=%s scan=%s news=%s analyst=%s run=%s",
            cmd_b,
            cmd_s,
            cmd_n,
            cmd_a,
            cmd_r,
        )
        sys.exit(1)
    logger.info(
        "텔레그램 명령: /%s /%s /%s /%s /%s — TELEGRAM_CHAT_ID 일치 시에만 응답",
        cmd_b,
        cmd_s,
        cmd_n,
        cmd_a,
        cmd_r,
    )

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler(cmd_b, _cmd_balance))
    app.add_handler(CommandHandler(cmd_s, _cmd_scan))
    app.add_handler(CommandHandler(cmd_n, _cmd_news))
    app.add_handler(CommandHandler(cmd_a, _cmd_analyst))
    app.add_handler(CommandHandler(cmd_r, _cmd_run))

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
