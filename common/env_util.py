"""프로젝트 루트 `.env` 로드 (프로세스당 한 번)."""

from __future__ import annotations

import os
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_LOADED = False


def _load_dotenv_fallback(path: Path) -> None:
    """`python-dotenv` 없을 때 단순 KEY=VALUE 줄만 반영(기존 환경 변수는 덮어쓰지 않음)."""
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].strip()
        if "=" not in s:
            continue
        key, _, rest = s.partition("=")
        key = key.strip()
        if not key:
            continue
        val = rest.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key not in os.environ:
            os.environ[key] = val


def load_project_env() -> None:
    global _LOADED
    if _LOADED:
        return
    path = _ROOT / ".env"
    try:
        from dotenv import load_dotenv

        load_dotenv(path)
    except ModuleNotFoundError:
        _load_dotenv_fallback(path)
    _LOADED = True
