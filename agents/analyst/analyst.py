"""
뉴스 + Gemini 기반 종목별 감성·액션 분석. Executor가 읽을 JSON을 `data/`에 기록한다.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import google.generativeai as genai
import yfinance as yf
from alpaca_trade_api.common import get_base_url
from alpaca_trade_api.rest import REST

from common.env_util import load_project_env
from common.us_market_hours import agents_should_run_now_et, ignore_market_hours_for_agents
from common.logger import get_logger, setup_logging
from common.telegram_client import send_telegram_message
from common.analyst_news_cache import get_stored_title_hash, set_stored_title_hash
from common.trade_redis import is_buy_cooldown_active, load_target_stocks

# 프로젝트 루트 기준 (executor가 동일 경로를 참조할 수 있음)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ANALYST_OUTPUT_PATH = PROJECT_ROOT / "data" / "analyst_output.json"

# Google AI Flash 계열 기본값 (429/쿼터 이슈 시 GEMINI_MODEL로 재지정)
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
NEWS_PER_TICKER = 5
MAX_CONCURRENT_ANALYSIS = 3

SYSTEM_PROMPT = (
    "너는 20년 경력의 월가 분석가야. 제공된 뉴스와 보유 여부를 반영해 단기 방향을 분석한다. "
    "직전 분석 결과가 프롬프트에 주어지면 반드시 참고해 판단의 연속성을 유지하되, "
    "이번 뉴스가 직전 결론을 바꿀 만큼 중요하면 갱신한다. "
    "뉴스들 사이에 호재와 악재가 동시에 뚜렷이 공존해 방향을 단정하기 어렵다면 공격적 매수·매도를 피하고 유보한다: "
    "미보유면 action은 WAIT, 보유면 action은 HOLD이며 score는 보수적으로 중립에 가깝게(-40~+40 근처) 둔다. "
    "보유 중일 때는 특히 매도·청산 시점 판단에 무게를 둔다. "
    "score는 -100(극도의 악재)부터 +100(극도의 호재)까지의 정수. "
    "보유 중(is_holding=true)일 때 action은 반드시 ADD_BUY, HOLD, SELL 중 하나: "
    "ADD_BUY=추가 매수 의향, HOLD=유지, SELL=매도. "
    "미보유(is_holding=false)일 때 action은 반드시 NEW_BUY, WAIT 중 하나: "
    "NEW_BUY=신규 진입 의향, WAIT=관망. "
    'JSON 한 개만 출력: {"score": 85, "reason": "한 문장", "action": "NEW_BUY"}'
)

NEWS_SUMMARY_SYSTEM = (
    "너는 미국 주식 관련 뉴스를 한국어로 간결히 전달하는 편집자다. "
    "개인 투자 권유나 매수·매도 조언은 하지 말고, 사실과 맥락 위주로 요약한다."
)


def _normalize_alpaca_symbol(symbol: str) -> str:
    return symbol.strip().upper().replace("-", ".")


def _normalize_yahoo_symbol(symbol: str) -> str:
    return symbol.strip().upper().replace(".", "-")


def fetch_news_items(symbol: str, limit: int = NEWS_PER_TICKER) -> list[dict[str, Any]]:
    """yfinance 최신 뉴스."""
    t = yf.Ticker(_normalize_yahoo_symbol(symbol))
    raw = t.get_news(count=limit)
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        c = item.get("content") if isinstance(item.get("content"), dict) else None
        if not isinstance(c, dict):
            c = item if isinstance(item, dict) else {}
        title = str(c.get("title") or item.get("title") or "")
        summary = str(
            c.get("summary") or c.get("description") or item.get("summary") or "",
        )
        out.append({"title": title, "summary": summary})
    return out


def meaningful_news_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """제목·요약 중 하나라도 비어 있지 않은 항목만."""
    out: list[dict[str, Any]] = []
    for n in items:
        t = str(n.get("title") or "").strip()
        s = str(n.get("summary") or "").strip()
        if t or s:
            out.append(n)
    return out


def _normalize_title_for_dedup(title: str) -> str:
    t = re.sub(r"\s+", " ", str(title).strip().lower())
    t = re.sub(r"[^a-z0-9 ]+", "", t)
    return t


def deduplicate_news_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """제목 기준 유사 중복 뉴스를 제거(첫 항목 유지)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for n in items:
        key = _normalize_title_for_dedup(str(n.get("title") or ""))
        if not key:
            key = str(n.get("title") or "").strip().lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(n)
    return out


def compute_title_hash_from_items(items: list[dict[str, Any]]) -> str:
    """제목만 정렬 후 합쳐 SHA256."""
    titles = sorted(str(x.get("title") or "").strip() for x in items)
    titles = [t for t in titles if t]
    raw = "\n".join(titles)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def to_gemini_news_list(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {"title": str(x.get("title") or ""), "summary": str(x.get("summary") or "")}
        for x in items
    ]


def load_previous_analyst_snapshot(path: Path) -> dict[str, dict[str, Any]]:
    """
    같은 경로에 이미 저장된 analyst JSON(직전 실행 결과)에서 티커별 요약을 읽는다.
    이번 `run_analysis`가 파일을 덮어쓰기 **전**에 호출해야 한다.
    """
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in data.get("decisions") or []:
        sym = str(row.get("symbol") or "").strip().upper()
        if not sym:
            continue
        out[sym] = {
            "ai_score": row.get("ai_score"),
            "trade_signal": row.get("trade_signal"),
            "final_action": row.get("final_action"),
            "ai_reason": str(row.get("ai_reason") or "").strip(),
        }
    return out


def _parse_gemini_json(text: str) -> dict[str, Any]:
    text = text.strip()
    m = re.search(r"\{[\s\S]*\}", text)
    if m:
        text = m.group(0)
    return json.loads(text)


def get_position_market_value_usd(symbol: str) -> float | None:
    """보유 시 시장가치(USD). 미보유면 None."""
    try:
        api = REST()
        p = api.get_position(symbol)
        return float(getattr(p, "market_value", None) or 0)
    except Exception:
        return None


def _call_gemini_sync(
    symbol: str,
    news_items: list[dict[str, str]],
    model: genai.GenerativeModel,
    *,
    is_holding: bool,
    position_value_usd: float | None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    lines = []
    for i, n in enumerate(news_items, 1):
        lines.append(f"{i}. 제목: {n['title']}\n   요약: {n['summary']}")
    news_block = "\n".join(lines)

    sym = _normalize_alpaca_symbol(symbol)
    if is_holding:
        pv = (
            f"추정 포지션 가치 약 ${position_value_usd:,.0f} USD."
            if position_value_usd is not None
            else "포지션 가치 정보 없음."
        )
        hold_line = (
            f"현재 이 종목을 **보유 중**이다. {pv} "
            "**우리가 이 포지션을 보유 중이므로, 매도 시점(청산·축소·리밸런싱)을 잡는 데 집중해 주세요.** "
            "ADD_BUY는 추가 매수가 충분히 정당할 때만. action은 ADD_BUY / HOLD / SELL 중 하나만."
        )
    else:
        hold_line = "현재 이 종목은 **미보유**이다. action은 NEW_BUY / WAIT 중 하나만."

    prev_block = ""
    if previous:
        sc = previous.get("ai_score")
        ts = previous.get("trade_signal")
        fa = previous.get("final_action")
        rs = str(previous.get("ai_reason") or "").strip()
        if len(rs) > 450:
            rs = rs[:447] + "…"
        rs_disp = rs if rs else "(없음)"
        prev_block = f"""
【직전 분석 스냅샷】(바로 이전에 저장된 동일 종목 결과 — 이번 최신 뉴스와 함께 고려할 것)
- 직전 점수(score): {sc}
- 직전 trade_signal: {ts}, final_action: {fa}
- 직전 한줄 근거: {rs_disp}

위 직전 결과와 아래 **최신 뉴스**를 함께 반영해 판단을 갱신하라. 새 뉴스가 직전 결론을 뒤집을 만큼 강하면 과감히 수정한다.
**여러 뉴스가 호재와 악재를 동시에 강하게 시사**해 방향을 단정하기 어렵다면 유보한다: 미보유면 action=WAIT, 보유면 action=HOLD, score는 중립에 가깝게 보수적으로. reason에 그 취지를 한 문장 넣는다.

"""

    user_prompt = f"""종목 티커: {sym}

{hold_line}
{prev_block}
최신 뉴스:
{news_block}

직전 스냅샷이 있으면 위 지침대로 연속성·상충 뉴스 유보를 반영하고, score·reason·action을 담은 JSON 한 개만 출력하세요."""

    response = model.generate_content(
        user_prompt,
        generation_config=genai.GenerationConfig(
            temperature=0.2,
            response_mime_type="application/json",
        ),
    )
    raw = (response.text or "").strip()
    if not raw:
        raise RuntimeError("Gemini 응답이 비었습니다.")
    parsed = _parse_gemini_json(raw)
    return parsed


HOLDING_ACTIONS = frozenset({"ADD_BUY", "HOLD", "SELL"})
FLAT_ACTIONS = frozenset({"NEW_BUY", "WAIT"})


def normalize_trade_signal(raw: Any, is_holding: bool) -> str:
    """Gemini action을 표준 trade_signal로 정규화."""
    a = str(raw or "").strip().upper()
    if is_holding:
        if a in HOLDING_ACTIONS:
            return a
        if a == "BUY":
            return "ADD_BUY"
        if a == "SELL":
            return "SELL"
        if a in ("HOLD", "WAIT", "NEW_BUY"):
            return "HOLD"
        return "HOLD"
    if a in FLAT_ACTIONS:
        return a
    if a == "BUY":
        return "NEW_BUY"
    if a in ("SELL", "ADD_BUY", "HOLD"):
        return "WAIT"
    return "WAIT"


def trade_signal_to_final_action(signal: str) -> str:
    if signal in ("NEW_BUY", "ADD_BUY"):
        return "BUY"
    if signal == "SELL":
        return "SELL"
    return "HOLD"


def _score_to_float(val: Any) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def _score_ema_alpha() -> float:
    load_project_env()
    raw = os.environ.get("ANALYST_SCORE_EMA_ALPHA", "0.3").strip()
    try:
        a = float(raw)
    except ValueError:
        a = 0.3
    return max(0.0, min(1.0, a))


def smooth_score_with_previous(score: float, previous_row: dict[str, Any] | None) -> float:
    if not previous_row:
        return score
    prev = previous_row.get("ai_score")
    try:
        p = float(prev)
    except (TypeError, ValueError):
        return score
    alpha = _score_ema_alpha()
    return (alpha * score) + ((1.0 - alpha) * p)


def fetch_alpaca_holdings_sync() -> set[str]:
    load_project_env()
    api = REST()
    positions = api.list_positions()
    return {_normalize_alpaca_symbol(p.symbol) for p in positions}


@dataclass
class TickerDecision:
    symbol: str
    ai_score: float
    ai_reason: str
    ai_action_in_json: str | None
    trade_signal: str
    final_action: str
    is_holding: bool
    position_value_usd: float | None
    news_count: int
    error: str | None = None
    skipped_cooldown: bool = False
    skipped_no_news: bool = False
    skipped_duplicate_news: bool = False
    gemini_invoked: bool = False


def _decision_to_dict(d: TickerDecision) -> dict[str, Any]:
    return asdict(d)


async def analyze_ticker(
    symbol: str,
    holdings: set[str],
    model: genai.GenerativeModel,
    sem: asyncio.Semaphore,
    previous_row: dict[str, Any] | None = None,
) -> TickerDecision:
    sym_alpaca = _normalize_alpaca_symbol(symbol)
    holding = sym_alpaca in holdings

    if await asyncio.to_thread(is_buy_cooldown_active, sym_alpaca):
        pv = (
            await asyncio.to_thread(get_position_market_value_usd, sym_alpaca)
            if holding
            else None
        )
        return TickerDecision(
            symbol=sym_alpaca,
            ai_score=0.0,
            ai_reason="최근 매수 후 쿨다운(기본 1시간)으로 Gemini 분석 생략",
            ai_action_in_json=None,
            trade_signal="WAIT",
            final_action="HOLD",
            is_holding=holding,
            position_value_usd=pv,
            news_count=0,
            error=None,
            skipped_cooldown=True,
            skipped_no_news=False,
            skipped_duplicate_news=False,
            gemini_invoked=False,
        )

    log = logging.getLogger("miji_metrix.analyst")
    async with sem:
        news_items: list[dict[str, Any]] = []
        try:
            news_items = await asyncio.to_thread(fetch_news_items, symbol, NEWS_PER_TICKER)
            pos_val = None
            if holding:
                pos_val = await asyncio.to_thread(get_position_market_value_usd, sym_alpaca)

            meaningful = deduplicate_news_items(meaningful_news_items(news_items))
            if not meaningful:
                return TickerDecision(
                    symbol=sym_alpaca,
                    ai_score=0.0,
                    ai_reason="신규 뉴스 없음 — 분석·판단 생략 (Gemini 미호출)",
                    ai_action_in_json=None,
                    trade_signal="WAIT",
                    final_action="HOLD",
                    is_holding=holding,
                    position_value_usd=pos_val,
                    news_count=len(news_items),
                    error=None,
                    skipped_cooldown=False,
                    skipped_no_news=True,
                    skipped_duplicate_news=False,
                    gemini_invoked=False,
                )

            title_hash = compute_title_hash_from_items(meaningful)
            last_hash = await asyncio.to_thread(get_stored_title_hash, sym_alpaca)
            if last_hash is not None and title_hash == last_hash:
                log.info("%s No new updates (title hash unchanged)", sym_alpaca)
                return TickerDecision(
                    symbol=sym_alpaca,
                    ai_score=0.0,
                    ai_reason="직전 분석과 동일한 뉴스 제목 스냅샷 — Gemini 미호출",
                    ai_action_in_json=None,
                    trade_signal="WAIT",
                    final_action="HOLD",
                    is_holding=holding,
                    position_value_usd=pos_val,
                    news_count=len(news_items),
                    error=None,
                    skipped_cooldown=False,
                    skipped_no_news=True,
                    skipped_duplicate_news=True,
                    gemini_invoked=False,
                )

            news_for_gemini = to_gemini_news_list(meaningful)
            parsed = await asyncio.to_thread(
                _call_gemini_sync,
                symbol,
                news_for_gemini,
                model,
                is_holding=holding,
                position_value_usd=pos_val,
                previous=previous_row,
            )
            score = _score_to_float(parsed.get("score"))
            score = smooth_score_with_previous(score, previous_row)
            reason = str(parsed.get("reason") or "").strip()
            ai_act = parsed.get("action")
            ai_act_s = str(ai_act).strip().upper() if ai_act is not None else None
            t_sig = normalize_trade_signal(ai_act, holding)
            final = trade_signal_to_final_action(t_sig)
            await asyncio.to_thread(set_stored_title_hash, sym_alpaca, title_hash)
            return TickerDecision(
                symbol=sym_alpaca,
                ai_score=score,
                ai_reason=reason,
                ai_action_in_json=ai_act_s,
                trade_signal=t_sig,
                final_action=final,
                is_holding=holding,
                position_value_usd=pos_val,
                news_count=len(news_items),
                error=None,
                skipped_cooldown=False,
                skipped_no_news=False,
                skipped_duplicate_news=False,
                gemini_invoked=True,
            )
        except Exception as e:
            pv_e = None
            if holding:
                try:
                    pv_e = await asyncio.to_thread(get_position_market_value_usd, sym_alpaca)
                except Exception:
                    pv_e = None
            return TickerDecision(
                symbol=sym_alpaca,
                ai_score=0.0,
                ai_reason="",
                ai_action_in_json=None,
                trade_signal="WAIT",
                final_action="HOLD",
                is_holding=holding,
                position_value_usd=pv_e,
                news_count=len(news_items),
                error=str(e),
                skipped_cooldown=False,
                skipped_no_news=False,
                skipped_duplicate_news=False,
                gemini_invoked=False,
            )


def _configure_gemini() -> tuple[genai.GenerativeModel, str]:
    load_project_env()
    key = os.getenv("GOOGLE_API_KEY", "").strip()
    if not key:
        raise ValueError("GOOGLE_API_KEY가 설정되지 않았습니다.")
    genai.configure(api_key=key)
    model_name = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    model = genai.GenerativeModel(
        model_name,
        system_instruction=SYSTEM_PROMPT,
    )
    return model, model_name


def _configure_gemini_news_summary() -> tuple[genai.GenerativeModel, str]:
    load_project_env()
    key = os.getenv("GOOGLE_API_KEY", "").strip()
    if not key:
        raise ValueError("GOOGLE_API_KEY가 설정되지 않았습니다.")
    genai.configure(api_key=key)
    model_name = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    model = genai.GenerativeModel(
        model_name,
        system_instruction=NEWS_SUMMARY_SYSTEM,
    )
    return model, model_name


def trigger_executor_on_analyst_enabled() -> bool:
    """EXECUTOR_TRIGGER_ON_ANALYST=0|false|no|off 이면 분석 종료 후 실행기 트리거를 끈다."""
    load_project_env()
    v = os.environ.get("EXECUTOR_TRIGGER_ON_ANALYST", "true").strip().lower()
    return v not in ("0", "false", "no", "off")


async def _trigger_executor_after_analysis_once(
    output_path: Path,
    *,
    log: logging.Logger,
) -> None:
    """분석 결과 저장 직후 실행기 주문 단계를 1회 트리거."""
    if not trigger_executor_on_analyst_enabled():
        return
    if not ignore_market_hours_for_agents():
        ok, reason = agents_should_run_now_et()
        if not ok:
            log.info("분석 후 실행기 트리거 생략(장외): %s", reason)
            return
    try:
        from agents.executor.executor import run_orders_then_report, run_risk_once_then_report

        await run_orders_then_report(output_path)
        await run_risk_once_then_report(output_path)
        log.info("분석 후 실행기 트리거 완료")
    except Exception as e:
        log.warning("분석 후 실행기 트리거 실패: %s", e)


def summarize_ticker_news_korean_sync(
    symbol: str,
    items: list[dict[str, Any]],
    *,
    _model: genai.GenerativeModel | None = None,
) -> str:
    """
    뉴스 항목(제목·요약)을 티커별 한국어 짧은 요약 문단으로 변환.
    `meaningful_news_items` 통과 후 목록을 넘기는 것을 권장.
    `_model`을 넘기면 여러 티커 처리 시 클라이언트 재생성을 줄일 수 있다.
    """
    if not items:
        return ""
    sym = _normalize_alpaca_symbol(symbol)
    model = _model if _model is not None else _configure_gemini_news_summary()[0]
    parts: list[str] = []
    for i, n in enumerate(items, 1):
        title = str(n.get("title") or "").strip()
        summary = str(n.get("summary") or "").strip()
        if len(title) > 400:
            title = title[:397] + "…"
        if len(summary) > 600:
            summary = summary[:597] + "…"
        parts.append(f"[{i}] 제목: {title}\n요약: {summary}")
    block = "\n\n".join(parts)
    user_prompt = (
        f"종목 티커: {sym}\n\n"
        f"{block}\n\n"
        "위 뉴스를 종합해 한국어로 핵심만 2~5문장으로 요약하라. "
        "문단 형식(불릿·번호 없이 서술형)으로만 출력한다."
    )
    response = model.generate_content(
        user_prompt,
        generation_config=genai.GenerationConfig(
            temperature=0.25,
            max_output_tokens=600,
        ),
    )
    text = (response.text or "").strip()
    if not text:
        raise RuntimeError("Gemini 요약 응답이 비었습니다.")
    return text


def build_telegram_summary(decisions: list[TickerDecision]) -> str:
    lines = ["[Miji-Metrix][ANALYST] 분석 결과"]
    for d in decisions:
        if d.error:
            lines.append(f"• {d.symbol}: 오류 — {d.error[:200]}")
        elif d.skipped_no_news:
            if d.skipped_duplicate_news:
                lines.append(
                    f"• {d.symbol}: 뉴스 변동 없음(직전과 동일) — Gemini 생략 "
                    f"(보유={'Y' if d.is_holding else 'N'})"
                )
            else:
                lines.append(
                    f"• {d.symbol}: 뉴스 없음 — 분석 생략 (보유={'Y' if d.is_holding else 'N'})"
                )
        else:
            sk = " [쿨다운스킵]" if d.skipped_cooldown else ""
            lines.append(
                f"• {d.symbol}: signal={d.trade_signal} → {d.final_action}{sk} "
                f"(점수={d.ai_score:.0f}, 보유={'Y' if d.is_holding else 'N'})\n"
                f"  {d.ai_reason}"
            )
    return "\n".join(lines)


def any_decision_invoked_gemini(decisions: list[TickerDecision]) -> bool:
    """쿨다운·뉴스 없음·중복 스킵이 아닌, 실제 Gemini 호출이 있었는지."""
    for d in decisions:
        if d.error:
            return True
        if d.skipped_cooldown:
            continue
        if d.skipped_no_news:
            continue
        return True
    return False


async def run_analysis(
    tickers: list[str],
    *,
    holdings: set[str] | None = None,
    output_path: Path | None = None,
    send_telegram: bool = True,
    telegram_only_if_gemini: bool = False,
    target_stocks_from_redis: list[str] | None = None,
    send_telegram_lifecycle: bool = True,
) -> dict[str, Any]:
    """
    티커 리스트를 분석하고 결과를 `data/analyst_output.json`에 저장한다.

    holdings가 None이면 Alpaca `list_positions()`로 보유 심볼을 조회한다.
    tickers가 비어 있으면 Gemini·뉴스(yfinance)를 호출하지 않고 스킵한다.
    """
    log = logging.getLogger("miji_metrix.analyst")
    out_path = output_path or ANALYST_OUTPUT_PATH
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if holdings is None:
        holdings = await asyncio.to_thread(fetch_alpaca_holdings_sync)

    lifecycle = send_telegram and send_telegram_lifecycle

    async def _lifecycle_msg(text: str) -> None:
        if not lifecycle:
            return
        try:
            await send_telegram_message(text)
        except Exception as e:
            log.warning("텔레그램 전송 실패: %s", e)

    if lifecycle:
        await _lifecycle_msg(
            "[Miji-Metrix][ANALYST] 시작\n"
            f"티커 {len(tickers)}개 (Redis·보유 합집합 기준)",
        )

    analysis_exc: BaseException | None = None
    outcome = "error"
    decisions: list[TickerDecision] | None = None
    payload: dict[str, Any] = {}

    try:
        if not tickers:
            log.warning(
                "분석 대상 없음(no_targets): Redis target_stocks ∪ Alpaca 보유가 비어 있습니다. "
                "Redis가 꺼져 있으면 기동 후 재시도하거나 `python agents/analyst/analyst.py TICKER …`로 "
                "티커를 직접 지정하세요.",
            )
            payload = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "model": None,
                "tickers_input": [],
                "holdings_symbols": sorted(holdings),
                "target_stocks_from_redis": list(target_stocks_from_redis or []),
                "analysis_skipped": True,
                "skip_reason": "no_targets",
                "output_file": str(out_path),
                "decisions": [],
            }
            out_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            if send_telegram and not send_telegram_lifecycle and not telegram_only_if_gemini:
                try:
                    await send_telegram_message(
                        "[Miji-Metrix] 분석 대상 없음 (Redis target_stocks ∪ 보유 포지션). "
                        "Gemini·뉴스 호출 생략.",
                    )
                except Exception as e:
                    log.warning("텔레그램 전송 실패: %s", e)
            outcome = "empty"
            return payload

        model, resolved_model_name = await asyncio.to_thread(_configure_gemini)
        sem = asyncio.Semaphore(MAX_CONCURRENT_ANALYSIS)
        prev_by_symbol = load_previous_analyst_snapshot(out_path)
        tasks = [
            analyze_ticker(
                t,
                holdings,
                model,
                sem,
                prev_by_symbol.get(_normalize_alpaca_symbol(t)),
            )
            for t in tickers
        ]
        decisions = list(await asyncio.gather(*tasks))

        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "model": resolved_model_name,
            "tickers_input": [_normalize_alpaca_symbol(t) for t in tickers],
            "holdings_symbols": sorted(holdings),
            "target_stocks_from_redis": list(target_stocks_from_redis or []),
            "analysis_skipped": False,
            "output_file": str(out_path),
            "decisions": [_decision_to_dict(d) for d in decisions],
        }

        out_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if send_telegram:
            try:
                if telegram_only_if_gemini and not any_decision_invoked_gemini(decisions):
                    pass
                else:
                    msg = build_telegram_summary(decisions)
                    await send_telegram_message(msg)
            except Exception as e:
                log.warning("텔레그램 전송 실패: %s", e)

        await _trigger_executor_after_analysis_once(out_path, log=log)
        outcome = "ok"

        return payload
    except BaseException as e:
        analysis_exc = e
        raise
    finally:
        if not lifecycle:
            pass
        elif analysis_exc is not None:
            err_s = str(analysis_exc)[:500]
            try:
                await send_telegram_message(
                    "[Miji-Metrix][ANALYST] 종료 (비정상)\n"
                    f"{type(analysis_exc).__name__}: {err_s}",
                )
            except Exception as e:
                log.warning("텔레그램 전송 실패: %s", e)
        elif outcome == "empty":
            try:
                await send_telegram_message(
                    "[Miji-Metrix][ANALYST] 종료\n"
                    "분석 대상 없음 — Gemini·뉴스 호출 생략.",
                )
            except Exception as e:
                log.warning("텔레그램 전송 실패: %s", e)
        elif outcome == "ok" and decisions is not None:
            n_err = sum(1 for d in decisions if d.error)
            line = f"{len(decisions)}종목 처리 완료"
            if n_err:
                line += f" (오류 {n_err}건)"
            try:
                await send_telegram_message(f"[Miji-Metrix][ANALYST] 종료\n{line}")
            except Exception as e:
                log.warning("텔레그램 전송 실패: %s", e)


async def monitor_forever(
    args: argparse.Namespace,
    *,
    interval_sec: float,
    log: logging.Logger,
) -> None:
    """
    Redis ∪ 보유 티커를 주기적으로 다시 읽고, 매 주기마다 뉴스를 조회한다.
    뉴스가 없거나 직전과 동일하면 Gemini는 호출하지 않는다(기존 analyze_ticker 로직).
    텔레그램은 기본적으로 이번 주기에 Gemini가 한 번이라도 호출되었을 때만 보낸다.
    """
    while True:
        if not ignore_market_hours_for_agents():
            ok, reason = agents_should_run_now_et()
            if not ok:
                log.info("애널리스트 모니터 대기(장외): %s", reason)
                await asyncio.sleep(60)
                continue

        explicit = [t.strip() for t in args.tickers if t.strip()]
        redis_part: list[str] | None = None
        if explicit:
            tickers = [_normalize_alpaca_symbol(t) for t in explicit]
            holdings: set[str] | None = None
            if args.holdings:
                holdings = {_normalize_alpaca_symbol(x) for x in args.holdings}
        else:
            redis_part = await asyncio.to_thread(load_target_stocks)
            holdings = await asyncio.to_thread(fetch_alpaca_holdings_sync)
            tickers = sorted(set(redis_part) | holdings)

        log.info(
            "analyst monitor: tickers=%d interval=%.0fs",
            len(tickers),
            interval_sec,
        )
        await run_analysis(
            tickers,
            holdings=holdings,
            send_telegram=not args.no_telegram,
            telegram_only_if_gemini=not args.monitor_telegram_always,
            target_stocks_from_redis=redis_part,
            send_telegram_lifecycle=args.monitor_telegram_lifecycle,
        )
        await asyncio.sleep(interval_sec)


async def main_async(args: argparse.Namespace) -> None:
    listener = setup_logging("miji_metrix")
    log = get_logger("miji_metrix.analyst")
    try:
        if args.clear_news_cache_once:
            load_project_env()
            from common.analyst_news_cache import clear_all_stored_title_hashes

            n_r, had_file = await asyncio.to_thread(clear_all_stored_title_hashes)
            log.info(
                "--clear-news-cache-once: 뉴스 제목 해시 캐시 비움 (Redis %d키, analyzed_news.json=%s)",
                n_r,
                "삭제" if had_file else "없음",
            )

        if args.monitor:
            interval = float(
                os.environ.get("ANALYST_MONITOR_INTERVAL_SEC", str(args.interval_sec)),
            )
            if interval < 10:
                interval = 10.0
            await monitor_forever(args, interval_sec=interval, log=log)
            return

        explicit = [t.strip() for t in args.tickers if t.strip()]
        redis_part: list[str] | None = None
        if explicit:
            tickers = [_normalize_alpaca_symbol(t) for t in explicit]
            holdings: set[str] | None = None
            if args.holdings:
                holdings = {_normalize_alpaca_symbol(x) for x in args.holdings}
        else:
            redis_part = await asyncio.to_thread(load_target_stocks)
            holdings = await asyncio.to_thread(fetch_alpaca_holdings_sync)
            tickers = sorted(set(redis_part) | holdings)

        payload = await run_analysis(
            tickers,
            holdings=holdings,
            send_telegram=not args.no_telegram,
            target_stocks_from_redis=redis_part,
            send_telegram_lifecycle=True,
        )
        log.info(json.dumps(payload, ensure_ascii=False, indent=2))
    finally:
        listener.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Miji-Metrix 뉴스·Gemini 분석")
    parser.add_argument(
        "tickers",
        nargs="*",
        default=[],
        help="분석할 티커. 비우면 Redis target_stocks ∪ Alpaca 보유 포지션",
    )
    parser.add_argument(
        "--holdings",
        nargs="*",
        help="보유 심볼을 직접 지정하면 Alpaca 조회를 건너뜀 (예: --holdings AAPL NVDA)",
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="텔레그램 전송 생략",
    )
    parser.add_argument(
        "--monitor",
        action="store_true",
        help="1회 실행 대신 상시 루프: 주기마다 뉴스를 조회하고, 변화 있을 때만 Gemini",
    )
    parser.add_argument(
        "--interval-sec",
        type=float,
        default=300.0,
        help="--monitor 시 주기(초). 기본 300. 환경 변수 ANALYST_MONITOR_INTERVAL_SEC 가 있으면 우선",
    )
    parser.add_argument(
        "--monitor-telegram-always",
        action="store_true",
        help="--monitor 시 매 주기마다 텔레그램(기본은 Gemini가 호출된 주기만)",
    )
    parser.add_argument(
        "--monitor-telegram-lifecycle",
        action="store_true",
        help="--monitor 시에도 매 주기 시작/종료 텔레그램(기본은 끔, 주기마다 2통)",
    )
    parser.add_argument(
        "--clear-news-cache-once",
        action="store_true",
        help="실행 전에 저장된 뉴스 제목 해시(Redis·data/analyzed_news.json)만 삭제 후 분석",
    )
    ns = parser.parse_args()
    asyncio.run(main_async(ns))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
