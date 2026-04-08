"""
텔레그램 봇 연결 확인: getMe + 선택적 테스트 메시지 전송.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from .env_util import load_project_env
from .secrets import env_presence, redact_text

# `telegram` / `python-telegram-bot`는 API 호출 경로에서만 지연 import 한다.
# `--env-only`는 시스템 python + venv 미사용에서도 동작해야 한다.


def _load_env() -> None:
    load_project_env()


def _print_env_only() -> None:
    _load_env()
    keys = (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
    )
    print("--- 텔레그램 환경 변수 (값은 출력하지 않음) ---")
    for key, ok in sorted(env_presence(keys).items()):
        print(f"  {key}: {'예' if ok else '아니오'}")


async def _run_check(send_test: bool) -> None:
    from telegram import Bot

    from .telegram_client import get_telegram_config

    token, chat_id = get_telegram_config()
    bot = Bot(token)
    async with bot:
        me = await bot.get_me()
        print("--- 텔레그램 봇 ---")
        print(f"  username: @{me.username}")
        print(f"  id: {me.id}")
        if send_test:
            await bot.send_message(
                chat_id=chat_id,
                text="Miji-Metrix: 텔레그램 연결 테스트",
            )
            print("  테스트 메시지를 채팅으로 전송했습니다.")


def main() -> None:
    parser = argparse.ArgumentParser(description="텔레그램 봇 연결 확인")
    parser.add_argument(
        "--env-only",
        action="store_true",
        help="토큰/채팅 ID 설정 여부만 출력",
    )
    parser.add_argument(
        "--no-send",
        action="store_true",
        help="getMe만 수행하고 메시지는 보내지 않음",
    )
    args = parser.parse_args()

    if args.env_only:
        try:
            _print_env_only()
        except Exception as e:
            print(f"오류: {redact_text(str(e))}", file=sys.stderr)
            sys.exit(1)
        return

    try:
        asyncio.run(_run_check(send_test=not args.no_send))
    except ModuleNotFoundError as e:
        if e.name == "telegram":
            print(
                "오류: 'telegram' 모듈이 없습니다. 아래 중 하나를 하세요.\n"
                "  • 프로젝트 가상환경 사용: .venv/bin/python -m common.check_telegram\n"
                "  • 또는: python3 -m pip install --user python-telegram-bot",
                file=sys.stderr,
            )
            sys.exit(1)
        raise
    except Exception as e:
        if getattr(type(e), "__module__", "") == "telegram.error":
            print(f"Telegram API 오류: {redact_text(str(e))}", file=sys.stderr)
        else:
            print(f"오류: {redact_text(str(e))}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
