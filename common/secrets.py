"""환경 변수 값 노출 방지: 로그·에러 메시지에서 시크릿 문자열 치환."""

from __future__ import annotations

import os
import re
from typing import FrozenSet

# 로그/출력에서 치환할 환경 변수 이름 (값이 설정된 경우만 조각으로 등록)
_SENSITIVE_ENV_KEYS: FrozenSet[str] = frozenset(
    {
        "APCA_API_KEY_ID",
        "APCA_API_SECRET_KEY",
        "APCA_API_OAUTH_TOKEN",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "TELEGRAM_BOT_TOKEN",
    }
)

# REDIS_URL 등 비밀번호가 포함될 수 있는 URL — user:pass@ 호스트 부분 마스킹
_RE_URL_CREDENTIALS = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/@\s]+@)([^\s]+)",
    re.ASCII,
)


def _fragments_from_env() -> list[str]:
    out: list[str] = []
    for key in _SENSITIVE_ENV_KEYS:
        val = os.environ.get(key)
        if val and len(val.strip()) >= 4:
            out.append(val.strip())
    return out


def redact_text(text: str, extra_fragments: list[str] | None = None) -> str:
    """
    알려진 환경 변수 값 및 extra 문자열을 메시지에서 제거(***).
    """
    if not text:
        return text
    s = text
    for frag in _fragments_from_env():
        if frag in s:
            s = s.replace(frag, "***")
    if extra_fragments:
        for frag in extra_fragments:
            if len(frag) >= 4 and frag in s:
                s = s.replace(frag, "***")
    # redis://user:pass@host → redis://***@host 형태로만 노출 완화
    s = _RE_URL_CREDENTIALS.sub(r"\1***@\3", s)
    return s


def env_presence(keys: tuple[str, ...] | None = None) -> dict[str, bool]:
    """
    값은 반환하지 않고, 각 키가 비어 있지 않은지 여부만 반환한다.
    """
    if keys is None:
        keys = (
            "APCA_API_KEY_ID",
            "APCA_API_SECRET_KEY",
            "APCA_API_BASE_URL",
            "REDIS_URL",
            "GOOGLE_API_KEY",
        )
    return {k: bool(os.getenv(k, "").strip()) for k in keys}
