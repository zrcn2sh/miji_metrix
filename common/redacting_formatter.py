"""로그 포맷 결과에 시크릿 문자열이 섞이면 치환한다."""

from __future__ import annotations

import logging

from .secrets import redact_text


class RedactingFormatter(logging.Formatter):
    """포맷 직후 `redact_text`로 한 번 더 정제한다."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))
