"""
S&P 500 전 종목에 대해 완화된 후보 필터(forwardPE·영업이익률)로 후보군(최대 50)을 만든 뒤,
Miji-Score = (1/PEG) + (operatingMargin * 2) 로 상대 순위를 매겨 상위 N개만 최종 선정한다.
모든 블로킹 I/O는 asyncio.to_thread로 실행한다.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
import sys
import urllib.request
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import yfinance as yf

from common.env_util import load_project_env
from common.logger import get_logger, setup_logging
from common.telegram_client import send_telegram_message
from common.trade_redis import save_target_stocks

logger = logging.getLogger("miji_metrix.scanner")

SP500_WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
MAX_CONCURRENT_TICKERS = 8

# 후보 필터 (넉넉히)
DEFAULT_CANDIDATE_FORWARD_PE_MAX = 35.0
DEFAULT_CANDIDATE_MARGIN_MIN = 0.10
DEFAULT_CANDIDATE_POOL_MAX = 50
DEFAULT_FINAL_TOP_N = 10
DEFAULT_MIJI_MARGIN_WEIGHT = 2.0
PEG_FLOOR = 1e-6

SCAN_CACHE_SCHEMA_VERSION = 6


def _candidate_forward_pe_max() -> float:
    load_project_env()
    raw = os.environ.get("SCANNER_CANDIDATE_FORWARD_PE_MAX", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return DEFAULT_CANDIDATE_FORWARD_PE_MAX


def _candidate_margin_min() -> float:
    load_project_env()
    raw = os.environ.get("SCANNER_CANDIDATE_MARGIN_MIN", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return DEFAULT_CANDIDATE_MARGIN_MIN


def _candidate_pool_max() -> int:
    load_project_env()
    raw = os.environ.get("SCANNER_CANDIDATE_POOL_MAX", "").strip()
    if raw.isdigit():
        return max(10, min(int(raw), 200))
    return DEFAULT_CANDIDATE_POOL_MAX


def _final_top_n() -> int:
    load_project_env()
    raw = os.environ.get("SCANNER_FINAL_TOP_N", "").strip()
    if raw.isdigit():
        return max(1, min(int(raw), 50))
    return DEFAULT_FINAL_TOP_N


def _miji_margin_weight() -> float:
    load_project_env()
    raw = os.environ.get("SCANNER_MIJI_MARGIN_WEIGHT", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return DEFAULT_MIJI_MARGIN_WEIGHT


@dataclass
class TickerScanRow:
    symbol: str
    company_name: str
    conditions: dict[str, bool]
    score: int
    recommended: bool
    detail: dict[str, Any]


def _normalize_yahoo_symbol(symbol: str) -> str:
    return symbol.strip().replace(".", "-")


def _fetch_sp500_html() -> str:
    req = urllib.request.Request(
        SP500_WIKI_URL,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; Miji-Metrix/1.0; +https://example.local)",
            "Accept-Language": "en-US,en;q=0.9",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_sp500_symbols_all() -> list[str]:
    html = _fetch_sp500_html()
    tables = pd.read_html(io.StringIO(html))
    df = tables[0]
    col = "Symbol" if "Symbol" in df.columns else df.columns[0]
    raw = df[col].astype(str).tolist()
    out: list[str] = []
    for s in raw:
        s = s.strip()
        if not s or s == "nan":
            continue
        out.append(_normalize_yahoo_symbol(s))
    return out


def _safe_float(x: Any) -> float | None:
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return None
    try:
        v = float(x)
        if math.isnan(v) or math.isinf(v):
            return None
        return v
    except (TypeError, ValueError):
        return None


def _normalize_operating_margin(raw: Any) -> float | None:
    v = _safe_float(raw)
    if v is None:
        return None
    if v > 1.5:
        return v / 100.0
    return v


def _effective_peg_and_source(info: dict[str, Any]) -> tuple[float | None, str]:
    direct = _safe_float(info.get("pegRatio"))
    if direct is not None and direct > 0:
        return direct, "quote"

    pe = _safe_float(info.get("forwardPE"))
    if pe is None or pe <= 0:
        return None, "none"

    eg = _safe_float(info.get("earningsQuarterlyGrowth"))
    if eg is None:
        eg = _safe_float(info.get("earningsGrowth"))
    if eg is None:
        return None, "none"

    if abs(eg) < 1.5:
        g_pct = eg * 100.0
    else:
        g_pct = eg
    if g_pct <= 0:
        return None, "none"
    est = pe / g_pct
    return (est if est > 0 else None), "estimated"


def _company_name_from_info(info: dict[str, Any]) -> str:
    for k in ("longName", "shortName", "displayName", "name"):
        val = info.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip().replace("\n", " ")
    return ""


def compute_miji_score(peg: float, op_margin: float, margin_weight: float) -> float:
    """Miji-Score = (1/PEG) + margin_weight * operatingMargin (PEG는 양수로 클램프)."""
    peg_safe = max(peg, PEG_FLOOR)
    return (1.0 / peg_safe) + (op_margin * margin_weight)


def analyze_sp500_ticker_sync(symbol: str) -> TickerScanRow:
    sym = _normalize_yahoo_symbol(symbol)
    fpe_max = _candidate_forward_pe_max()
    margin_min = _candidate_margin_min()
    mw = _miji_margin_weight()

    try:
        t = yf.Ticker(sym)
        info = t.info or {}
        cname = _company_name_from_info(info)

        forward_pe = _safe_float(info.get("forwardPE"))
        peg, peg_src = _effective_peg_and_source(info)
        op_margin = _normalize_operating_margin(info.get("operatingMargins"))
        mcap = _safe_float(info.get("marketCap"))

        loose_ok = (
            forward_pe is not None
            and forward_pe >= 1.0
            and forward_pe < fpe_max
            and op_margin is not None
            and op_margin > margin_min
        )

        miji: float | None = None
        if loose_ok and peg is not None and peg > 0 and op_margin is not None:
            miji = compute_miji_score(peg, op_margin, mw)

        detail: dict[str, Any] = {
            "forwardPE": forward_pe,
            "pegRatio": peg,
            "pegRatio_source": peg_src,
            "operatingMargins": op_margin,
            "operatingMargins_raw": info.get("operatingMargins"),
            "marketCap": mcap,
            "candidate_filters": {
                "forward_pe_max": fpe_max,
                "margin_min": margin_min,
            },
            "is_loose_candidate": loose_ok,
            "miji_score": miji,
            "miji_formula": "(1 / max(PEG, ε)) + (operatingMargins * w)",
            "miji_margin_weight": mw,
        }
        if loose_ok and miji is None:
            detail["miji_excluded_reason"] = "PEG 없음 또는 비양수 — 점수 계산 불가"

        score_int = int(round((miji or 0.0) * 1_000))

        return TickerScanRow(
            symbol=sym,
            company_name=cname,
            conditions={
                "loose_candidate": loose_ok,
                "scorable_miji": miji is not None,
            },
            score=score_int,
            recommended=False,
            detail=detail,
        )
    except Exception as e:
        return TickerScanRow(
            symbol=sym,
            company_name="",
            conditions={"loose_candidate": False, "scorable_miji": False},
            score=0,
            recommended=False,
            detail={"error": str(e)},
        )


async def _analyze_sp500_async(symbol: str, sem: asyncio.Semaphore) -> TickerScanRow:
    async with sem:
        return await asyncio.to_thread(analyze_sp500_ticker_sync, symbol)


def apply_miji_ranking(rows: list[TickerScanRow], pool_max: int, top_n: int) -> list[TickerScanRow]:
    """후보군(PEG·점수 가능)에서 시총으로 pool_max 자른 뒤 Miji-Score 상위 top_n 추천."""
    scorable = [
        r
        for r in rows
        if r.detail.get("is_loose_candidate")
        and r.detail.get("miji_score") is not None
        and isinstance(r.detail.get("miji_score"), (int, float))
    ]
    if not scorable:
        return [replace(r, recommended=False) for r in rows]

    scorable.sort(key=lambda r: float(r.detail.get("marketCap") or 0.0), reverse=True)
    pool = scorable[:pool_max]

    pool.sort(key=lambda r: float(r.detail.get("miji_score") or 0.0), reverse=True)
    keep = {r.symbol for r in pool[:top_n]}

    out: list[TickerScanRow] = []
    for r in rows:
        if r.symbol in keep:
            out.append(replace(r, recommended=True))
        else:
            out.append(replace(r, recommended=False))
    return out


def _build_result_payload(rows: list[TickerScanRow]) -> dict[str, Any]:
    recommended = [r for r in rows if r.recommended]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "universe": (
            f"S&P 500 전체 → 후보(forwardPE<{_candidate_forward_pe_max()}, margin>{_candidate_margin_min()}) "
            f"최대 {_candidate_pool_max()}종 → Miji-Score 상위 {_final_top_n()}"
        ),
        "universe_size": len(rows),
        "scan_config": {
            "schema_version": SCAN_CACHE_SCHEMA_VERSION,
            "candidate_forward_pe_max": _candidate_forward_pe_max(),
            "candidate_margin_min": _candidate_margin_min(),
            "candidate_pool_max": _candidate_pool_max(),
            "final_top_n": _final_top_n(),
            "miji_margin_weight": _miji_margin_weight(),
        },
        "recommended_count": len(recommended),
        "recommended": [asdict(r) for r in recommended],
        "all": [asdict(r) for r in rows],
    }


def _symbols_from_payload(payload: dict[str, Any]) -> list[str]:
    rec = payload.get("recommended") or []
    out: list[str] = []
    for r in rec:
        if isinstance(r, dict):
            s = r.get("symbol")
            if s:
                out.append(str(s))
    return out


def _persist_target_stocks(payload: dict[str, Any]) -> None:
    try:
        save_target_stocks(_symbols_from_payload(payload))
    except Exception as e:
        logger.warning("target_stocks Redis 반영 실패: %s", e)


def _telegram_scan_date_yyyymmdd() -> str:
    """미국 동부(장 일자) 기준 년월일. 실패 시 UTC 날짜."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/New_York")).strftime("%Y%m%d")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y%m%d")


def _review_ticker_lines(payload: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for r in payload.get("recommended") or []:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("symbol") or "").strip()
        if not sym:
            continue
        raw = r.get("company_name")
        name = str(raw).strip().replace("\n", " ") if raw else ""
        if not name:
            name = "—"
        d = r.get("detail") or {}
        miji = d.get("miji_score")
        miji_s = f"{float(miji):.4f}" if isinstance(miji, (int, float)) else "—"
        lines.append(f"{sym}_{name} [Miji {miji_s}]")
    return lines


def _telegram_scanner_chunks(payload: dict[str, Any], *, max_len: int = 3900) -> list[str]:
    ticker_lines = _review_ticker_lines(payload)
    n = len(ticker_lines)
    day = _telegram_scan_date_yyyymmdd()
    header = f"{day}_추천종목({n}건)\n\n"

    if not ticker_lines:
        return [header + "(추천 종목 없음)"]

    chunks: list[str] = []
    buf = header
    for line in ticker_lines:
        if len(line) > max_len - 100:
            line = line[: max_len - 120] + "…"
        if buf == header:
            candidate = buf + line
        else:
            candidate = buf + "\n" + line
        if len(candidate) > max_len:
            chunks.append(buf)
            buf = f"(이어서)\n{line}"
        else:
            buf = candidate
    if buf:
        chunks.append(buf)
    return chunks


def log_selected_stocks(payload: dict[str, Any]) -> None:
    log = get_logger("miji_metrix.scanner")
    for r in payload.get("recommended") or []:
        if not isinstance(r, dict):
            continue
        sym = r.get("symbol", "?")
        d = r.get("detail") or {}
        log.info(
            "선정 [%s] %s — Miji-Score=%s | forwardPE=%s pegRatio=%s (%s) operatingMargins=%s marketCap=%s",
            sym,
            (r.get("company_name") or "").strip() or "—",
            d.get("miji_score"),
            d.get("forwardPE"),
            d.get("pegRatio"),
            d.get("pegRatio_source") or "?",
            d.get("operatingMargins"),
            d.get("marketCap"),
        )


async def run_scan_async() -> dict[str, Any]:
    """매 실행마다 S&P 500 전체를 새로 조회한다. 파일 캐시는 사용하지 않는다."""
    load_project_env()
    pool_max = _candidate_pool_max()
    top_n = _final_top_n()

    all_syms = await asyncio.to_thread(fetch_sp500_symbols_all)
    if not all_syms:
        raise RuntimeError("S&P 500 종목 리스트를 가져오지 못했습니다.")

    sem = asyncio.Semaphore(MAX_CONCURRENT_TICKERS)
    tasks = [_analyze_sp500_async(s, sem) for s in all_syms]
    rows = list(await asyncio.gather(*tasks))
    rows = apply_miji_ranking(rows, pool_max, top_n)
    payload = _build_result_payload(rows)

    await asyncio.to_thread(_persist_target_stocks, payload)
    return payload


async def run_scan_with_notifications_async() -> None:
    """
    S&P 500 스캔·Redis 반영·로그·텔레그램 청크 전송.
    CLI(`scanner.py`)와 텔레그램 명령에서 공통으로 사용한다.
    """
    listener = setup_logging("miji_metrix")
    log = get_logger("miji_metrix.scanner")
    try:
        payload = await run_scan_async()
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        log.info(text)

        log_selected_stocks(payload)

        try:
            for chunk in _telegram_scanner_chunks(payload):
                await send_telegram_message(chunk)
        except Exception as e:
            log.warning("텔레그램 전송 실패: %s", e)
    finally:
        listener.stop()


async def main_async() -> None:
    await run_scan_with_notifications_async()


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
