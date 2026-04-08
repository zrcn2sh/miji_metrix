"""
봇이 받은 최근 업데이트에서 `chat.id` 후보를 출력한다.

봇은 사용자에게 먼저 말을 걸 수 없으므로, **본인이 봇에게 `/start` 등 메시지를 보낸 뒤**
이 스크립트를 실행해야 목록이 나온다. (봇이 답장하지 않아도 `getUpdates`에는 쌓인다.)

의존성: `aiohttp`만 사용 (`python-telegram-bot` 불필요).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

import aiohttp

from .env_util import load_project_env
from .secrets import redact_text


def _chat_label(chat: dict[str, Any]) -> str:
    parts: list[str] = []
    if chat.get("title"):
        parts.append(str(chat["title"]))
    if chat.get("username"):
        parts.append(f"@{chat['username']}")
    if chat.get("first_name"):
        parts.append(str(chat["first_name"]))
    typ = chat.get("type", "?")
    return f"{typ} | {' / '.join(parts) if parts else '(이름 없음)'}"


def _extract_chat_from_update(u: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("message", "edited_message", "channel_post", "edited_channel_post"):
        inner = u.get(key)
        if inner and isinstance(inner, dict):
            c = inner.get("chat")
            if isinstance(c, dict):
                return c
    # 인라인 쿼리 등
    iq = u.get("inline_query")
    if isinstance(iq, dict) and "from" in iq:
        # inline은 chat이 없고 from만 있음 — DM 알림용으론 message 쪽이 일반적
        pass
    return None


async def _fetch_updates(token: str, limit: int) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    params = {"limit": min(limit, 100)}
    async with aiohttp.ClientSession() as session:
        async with session.get(url, params=params) as resp:
            text = await resp.text()
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                raise RuntimeError(f"응답이 JSON이 아닙니다 (HTTP {resp.status})") from None
            if not data.get("ok"):
                raise RuntimeError(data.get("description") or text)
            return data


async def main_async() -> None:
    parser = argparse.ArgumentParser(
        description="getUpdates로 최근 채팅 id 후보 출력 (봇에게 먼저 메시지를 보낸 뒤 실행)"
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="가져올 업데이트 개수 (최대 100)",
    )
    args = parser.parse_args()

    load_project_env()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("오류: TELEGRAM_BOT_TOKEN이 .env에 없습니다.", file=sys.stderr)
        sys.exit(1)

    try:
        data = await _fetch_updates(token, args.limit)
    except Exception as e:
        print(f"오류: {redact_text(str(e))}", file=sys.stderr)
        sys.exit(1)

    rows: list[tuple[int, str]] = []
    seen: set[int] = set()
    for u in data.get("result", []):
        if not isinstance(u, dict):
            continue
        chat = _extract_chat_from_update(u)
        if not chat:
            continue
        try:
            cid = int(chat["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if cid in seen:
            continue
        seen.add(cid)
        rows.append((cid, _chat_label(chat)))

    print("--- 최근 업데이트에 나타난 chat id (TELEGRAM_CHAT_ID 후보) ---")
    if not rows:
        print(
            "  (없음) 봇에게 텔레그램 앱에서 먼저 `/start` 또는 아무 메시지나 보낸 뒤 다시 실행하세요.\n"
            "  봇이 답장하지 않아도, 보낸 메시지는 서버에 기록됩니다.",
        )
        return

    for cid, label in rows:
        print(f"  {cid}  ←  {label}")
    print()
    print("개인 DM 알림이면 보통 양수 id 한 줄을 TELEGRAM_CHAT_ID에 넣으면 됩니다.")


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
