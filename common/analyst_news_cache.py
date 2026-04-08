"""애널리스트: 티커별 '마지막으로 분석한 뉴스 제목 해시' — Redis 우선, 실패 시 data/analyzed_news.json."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .trade_redis import (
    delete_all_analyst_title_hashes_redis,
    get_analyst_title_hash_redis,
    set_analyst_title_hash_redis,
)

logger = logging.getLogger("miji_metrix.analyst_news_cache")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ANALYZED_NEWS_FILE = PROJECT_ROOT / "data" / "analyzed_news.json"


def _norm_sym(symbol: str) -> str:
    return symbol.strip().upper().replace("-", ".")


def _load_file_hashes() -> dict[str, str]:
    if not ANALYZED_NEWS_FILE.is_file():
        return {}
    try:
        raw = json.loads(ANALYZED_NEWS_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {str(k).strip().upper(): str(v) for k, v in raw.items() if isinstance(v, str)}
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("analyzed_news.json 로드 실패: %s", e)
        return {}


def _save_file_hashes(data: dict[str, str]) -> None:
    try:
        ANALYZED_NEWS_FILE.parent.mkdir(parents=True, exist_ok=True)
        ANALYZED_NEWS_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as e:
        logger.warning("analyzed_news.json 저장 실패: %s", e)


def get_stored_title_hash(symbol: str) -> str | None:
    """Redis에 있으면 사용, 없으면 파일."""
    sym = _norm_sym(symbol)
    r = get_analyst_title_hash_redis(sym)
    if r:
        return r
    return _load_file_hashes().get(sym)


def set_stored_title_hash(symbol: str, fingerprint: str) -> None:
    """Gemini 분석 성공 직후만 호출. Redis·파일 모두 갱신."""
    sym = _norm_sym(symbol)
    set_analyst_title_hash_redis(sym, fingerprint)
    data = _load_file_hashes()
    data[sym] = fingerprint
    _save_file_hashes(data)


def clear_all_stored_title_hashes() -> tuple[int, bool]:
    """
    Redis·파일에 저장된 '직전 분석 뉴스 제목 해시'를 모두 제거.
    다음 분석부터는 해시 비교 없이 Gemini까지 갈 수 있다(이번 실행용).
    """
    n_redis = delete_all_analyst_title_hashes_redis()
    removed_file = False
    try:
        if ANALYZED_NEWS_FILE.is_file():
            ANALYZED_NEWS_FILE.unlink()
            removed_file = True
    except OSError as e:
        logger.warning("analyzed_news.json 삭제 실패: %s", e)
    logger.info(
        "뉴스 제목 해시 캐시 삭제: Redis 키 %d개, analyzed_news.json=%s",
        n_redis,
        "삭제" if removed_file else "없음",
    )
    return n_redis, removed_file
