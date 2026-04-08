"""Redis `target_stocks`(스캐너 추천) 종목별 뉴스 한글 요약. 텔레그램 /news용."""

from __future__ import annotations


def build_scanned_tickers_news_chunks(
    *,
    max_per_ticker: int = 5,
    max_len: int = 3900,
) -> list[str]:
    """
    `load_target_stocks()` 심볼마다 뉴스를 조회한 뒤 Gemini로 티커별 한국어 요약을 붙인다.
    스캔 종목이 없으면 안내 한 통만 반환한다.
    """
    from .env_util import load_project_env
    from .trade_redis import load_target_stocks

    load_project_env()
    symbols = load_target_stocks()
    if not symbols:
        return [
            "[Miji-Metrix] 스캔 종목 뉴스\n\n"
            "Redis에 스캔 추천 종목이 없습니다. 먼저 /scan 을 실행하세요.",
        ]

    from agents.analyst.analyst import (
        _configure_gemini_news_summary,
        fetch_news_items,
        meaningful_news_items,
        summarize_ticker_news_korean_sync,
    )

    summarizer = None
    try:
        summarizer, _ = _configure_gemini_news_summary()
    except ValueError:
        pass

    sections: list[str] = []
    for sym in symbols:
        lines = [f"━━ {sym} ━━"]
        try:
            raw_items = fetch_news_items(sym, limit=max_per_ticker)
            items = meaningful_news_items(raw_items)
        except Exception as e:
            lines.append(f"(뉴스 조회 실패: {e})")
            sections.append("\n".join(lines))
            continue
        if not items:
            lines.append("(표시할 뉴스 없음)")
        elif summarizer is None:
            lines.append(
                "(한글 요약을 쓰려면 GOOGLE_API_KEY가 필요합니다. 제목만 표시합니다.)",
            )
            for n in items:
                title = str(n.get("title") or "").strip()
                if title:
                    lines.append(f"· {title[:280]}")
        else:
            try:
                ko = summarize_ticker_news_korean_sync(
                    sym,
                    items,
                    _model=summarizer,
                )
                lines.append(ko)
            except Exception as e:
                lines.append(f"(한글 요약 실패: {e})")
                t0 = str(items[0].get("title") or "").strip()
                if t0:
                    lines.append(f"참고 제목: {t0[:300]}")
        sections.append("\n".join(lines))

    header = f"[Miji-Metrix] 스캔 종목 뉴스 ({len(symbols)}종목)\n\n"
    return _chunk_sections_for_telegram(header, sections, max_len=max_len)


def _chunk_sections_for_telegram(header: str, sections: list[str], *, max_len: int) -> list[str]:
    chunks: list[str] = []
    buf = header
    for sec in sections:
        if len(sec) > max_len - 100:
            sec = sec[: max_len - 120] + "…"
        if buf == header:
            candidate = buf + sec
        else:
            candidate = buf + "\n\n" + sec
        if len(candidate) > max_len:
            chunks.append(buf)
            buf = f"(이어서)\n{sec}"
        else:
            buf = candidate
    if buf:
        chunks.append(buf)
    return chunks
