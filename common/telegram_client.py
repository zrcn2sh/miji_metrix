"""텔레그램 봇 알림 (`python-telegram-bot` asyncio)."""

from __future__ import annotations

import os

from telegram import Bot
from telegram.constants import ParseMode

from .env_util import load_project_env


def _ensure_env() -> None:
    load_project_env()


def get_telegram_config() -> tuple[str, str]:
    """
    (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID) 반환.
    CHAT_ID는 그룹/채널이면 음수 문자열일 수 있다.
    """
    _ensure_env()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN이 설정되지 않았습니다.")
    if not chat_id:
        raise ValueError("TELEGRAM_CHAT_ID가 설정되지 않았습니다.")
    return token, chat_id


async def send_telegram_message(
    text: str,
    *,
    parse_mode: str | None = None,
) -> int:
    """
    텔레그램으로 텍스트 전송. 성공 시 message_id.
    Telegram 제한(약 4096자) 초과 시 앞부분만 잘라 전송한다.
    """
    token, chat_id = get_telegram_config()
    max_len = 4090
    if len(text) > max_len:
        text = text[: max_len - 20] + "\n…(truncated)"

    bot = Bot(token)
    async with bot:
        msg = await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
        )
    return msg.message_id


async def send_telegram_html(text: str) -> int:
    """HTML parse_mode로 전송."""
    return await send_telegram_message(text, parse_mode=ParseMode.HTML)
