"""
Alpaca 계좌 연결 확인.

`alpaca-trade-api`의 `rest_async` 모듈과 동일하게 aiohttp로 비동기 HTTP를 수행한다.
(AsyncRest 클래스는 시세 전용이라 `/account`는 동일 패턴으로 직접 호출한다.)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import aiohttp

from alpaca_trade_api import __version__ as alpaca_sdk_version
from alpaca_trade_api.common import get_api_version, get_base_url, get_credentials
from alpaca_trade_api.entity import Account

from .env_util import load_project_env
from .secrets import env_presence, redact_text


def _load_env() -> None:
    load_project_env()


async def fetch_account_async() -> Account:
    _load_env()
    key_id, secret_key, oauth = get_credentials()
    if oauth:
        raise RuntimeError("이 스크립트는 OAuth 토큰(APCA_API_OAUTH_TOKEN) 대신 키/시크릿만 지원합니다.")

    base = get_base_url()
    version = get_api_version(os.environ.get("APCA_API_VERSION"))
    url = f"{base}/{version}/account"

    headers = {
        "APCA-API-KEY-ID": key_id,
        "APCA-API-SECRET-KEY": secret_key,
        "User-Agent": f"APCA-TRADE-SDK-PY/{alpaca_sdk_version}",
    }

    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers, allow_redirects=False) as resp:
            if resp.status >= 400:
                body = await resp.text()
                raise RuntimeError(f"Alpaca API 오류 {resp.status}: {body}")
            data = await resp.json()

    return Account(data)


async def main() -> None:
    acct = await fetch_account_async()
    print("--- Alpaca 계좌 ---")
    print(f"계좌 ID: {acct.id}")
    print(f"상태: {acct.status}")
    print(f"현금(cash): {acct.cash}")
    print(f"매수가능(buying_power): {acct.buying_power}")
    print(f"포트폴리오 가치(portfolio_value): {acct.portfolio_value}")
    print(f"순자산(equity): {acct.equity}")
    print(f"통화: {acct.currency}")


def _print_env_only() -> None:
    _load_env()
    print("--- 환경 변수 설정 여부 (값은 출력하지 않음) ---")
    for key, ok in sorted(env_presence().items()):
        print(f"  {key}: {'예' if ok else '아니오'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Alpaca 계좌 연결 확인")
    parser.add_argument(
        "--env-only",
        action="store_true",
        help="API 호출 없이 .env 로드 후 키 설정 여부만 출력",
    )
    args = parser.parse_args()
    if args.env_only:
        try:
            _print_env_only()
        except Exception as e:
            print(f"오류: {redact_text(str(e))}", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    try:
        asyncio.run(main())
    except Exception as e:
        print(f"오류: {redact_text(str(e))}", file=sys.stderr)
        sys.exit(1)
