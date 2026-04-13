"""매수/매도 쿨다운 및 스캐너 추천 종목 Redis 유틸."""

from __future__ import annotations

import json
import logging
import os
from typing import Optional

import redis

from .env_util import load_project_env

logger = logging.getLogger("miji_metrix.trade_redis")

_redis: Optional[redis.Redis] = None


def _redis_unreachable_hint(exc: BaseException) -> str:
    """Connection refused 등일 때 사용자 조치 안내(로그용)."""
    msg = str(exc).lower()
    if "connection refused" in msg or "error 111" in msg or "111 connecting" in msg:
        return (
            " — Redis에 연결하지 못했습니다. "
            "`docker compose up -d redis` 또는 `redis-server`로 기동하거나, "
            "애널리스트 실행 시 티커를 인자로 직접 지정하세요."
        )
    return ""


def _cooldown_sec() -> int:
    load_project_env()
    return int(os.environ.get("LAST_TRADE_COOLDOWN_SEC", "3600"))


def _sell_cooldown_sec() -> int:
    load_project_env()
    return int(os.environ.get("LAST_SELL_COOLDOWN_SEC", "10800"))


def _client() -> redis.Redis:
    global _redis
    if _redis is None:
        load_project_env()
        url = os.environ.get("REDIS_URL", "redis://localhost:6379/0").strip()
        _redis = redis.from_url(url, decode_responses=True)
    return _redis


def last_trade_key(ticker: str) -> str:
    return f"last_trade:{ticker.strip().upper()}"


def last_sell_key(ticker: str) -> str:
    return f"last_sell:{ticker.strip().upper()}"


def first_buy_ts_key(ticker: str) -> str:
    return f"position:first_buy_ts:{ticker.strip().upper()}"


def _norm_symbol(s: str) -> str:
    return s.strip().upper().replace("-", ".")


def target_stocks_redis_key() -> str:
    load_project_env()
    k = os.environ.get("SCANNER_TARGET_STOCKS_REDIS_KEY", "target_stocks").strip()
    return k or "target_stocks"


def save_target_stocks(symbols: list[str]) -> None:
    """스캐너 추천 심볼 목록을 Redis에 JSON 배열로 저장 (애널리스트 합집합 소스)."""
    norm = sorted({_norm_symbol(s) for s in symbols if s and str(s).strip()})
    try:
        _client().set(target_stocks_redis_key(), json.dumps(norm, ensure_ascii=False))
    except Exception as e:
        logger.warning("Redis target_stocks 저장 실패: %s", e)


def load_target_stocks() -> list[str]:
    """Redis에 저장된 추천 심볼 목록. 없거나 오류 시 빈 리스트."""
    try:
        raw = _client().get(target_stocks_redis_key())
        if not raw:
            return []
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        out = [_norm_symbol(str(x)) for x in data if x is not None and str(x).strip()]
        return sorted(set(out))
    except Exception as e:
        logger.warning(
            "Redis target_stocks 조회 실패: %s%s",
            e,
            _redis_unreachable_hint(e),
        )
        return []


def record_buy_success(ticker: str) -> None:
    """매수 성공 직후 호출. 키 TTL = 쿨다운 시간."""
    try:
        _client().set(last_trade_key(ticker), "1", ex=_cooldown_sec())
    except Exception as e:
        logger.warning("Redis last_trade 기록 실패: %s", e)


def is_buy_cooldown_active(ticker: str) -> bool:
    """최근 매수 후 쿨다운 중이면 True."""
    try:
        return bool(_client().exists(last_trade_key(ticker)))
    except Exception as e:
        logger.warning("Redis 쿨다운 조회 실패(쿨다운 없음으로 처리): %s", e)
        return False


def record_sell_success(ticker: str) -> None:
    """전량 매도 성공 직후 호출. 재진입 방지용 매도 쿨다운 TTL 기록."""
    try:
        _client().set(last_sell_key(ticker), "1", ex=_sell_cooldown_sec())
    except Exception as e:
        logger.warning("Redis last_sell 기록 실패: %s", e)


def is_sell_cooldown_active(ticker: str) -> bool:
    """최근 매도 직후 재진입 쿨다운 중이면 True."""
    try:
        return bool(_client().exists(last_sell_key(ticker)))
    except Exception as e:
        logger.warning("Redis 매도 쿨다운 조회 실패(쿨다운 없음으로 처리): %s", e)
        return False


def mark_position_entry_if_absent(ticker: str) -> None:
    """최초 진입 시각(unix ts)을 없을 때만 기록."""
    try:
        _client().set(first_buy_ts_key(ticker), str(int(__import__("time").time())), nx=True)
    except Exception as e:
        logger.warning("Redis 최초 진입 시각 기록 실패: %s", e)


def clear_position_entry(ticker: str) -> None:
    """포지션 종료 후 최초 진입 시각 키 삭제."""
    try:
        _client().delete(first_buy_ts_key(ticker))
    except Exception as e:
        logger.warning("Redis 최초 진입 시각 삭제 실패: %s", e)


def get_position_entry_age_sec(ticker: str) -> int | None:
    """최초 진입 후 경과 초. 없거나 오류면 None."""
    try:
        v = _client().get(first_buy_ts_key(ticker))
        if not v:
            return None
        ts = int(str(v))
        now = int(__import__("time").time())
        return max(0, now - ts)
    except Exception as e:
        logger.warning("Redis 최초 진입 시각 조회 실패: %s", e)
        return None


def analyst_title_hash_key(symbol: str) -> str:
    """애널리스트: 최근 뉴스 제목 묶음 SHA256 (Gemini 성공 후에만 갱신)."""
    return f"analyst:last_title_hash:{_norm_symbol(symbol)}"


def get_analyst_title_hash_redis(symbol: str) -> str | None:
    try:
        v = _client().get(analyst_title_hash_key(symbol))
        return str(v) if v else None
    except Exception as e:
        logger.warning("Redis analyst title hash 조회 실패: %s", e)
        return None


def set_analyst_title_hash_redis(symbol: str, fingerprint: str) -> None:
    try:
        _client().set(analyst_title_hash_key(symbol), fingerprint)
    except Exception as e:
        logger.warning("Redis analyst title hash 저장 실패: %s", e)


def delete_all_analyst_title_hashes_redis() -> int:
    """`analyst:last_title_hash:*` 키 전부 삭제. 삭제한 키 개수."""
    try:
        r = _client()
        n = 0
        for key in r.scan_iter(match="analyst:last_title_hash:*"):
            r.delete(key)
            n += 1
        return n
    except Exception as e:
        logger.warning(
            "Redis analyst title hash 일괄 삭제 실패: %s%s",
            e,
            _redis_unreachable_hint(e),
        )
        return 0
