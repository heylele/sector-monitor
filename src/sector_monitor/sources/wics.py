"""WICS(wiseindex.com) 업종 구성종목 어댑터.

응답의 MKT_VAL은 유동주식 기준 시가총액(백만원)이다. 휴장일 날짜로 물으면 빈 목록이 오므로
하루씩 앞당겨 가장 가까운 거래일 값을 쓴다.
"""
from __future__ import annotations

import logging
import time
from datetime import date, timedelta

import pandas as pd
import requests

URL = "https://www.wiseindex.com/Index/GetIndexComponets"
HEADERS = {"User-Agent": "Mozilla/5.0 (sector-monitor)"}
log = logging.getLogger(__name__)


def fetch_components(code: str, on: date, session: requests.Session | None = None) -> pd.DataFrame:
    """해당 날짜의 구성종목. 열: ticker, name, float_mktcap(원)."""
    s = session or requests
    r = s.get(URL, params={"ceil_yn": 0, "dt": on.strftime("%Y%m%d"), "sec_cd": code},
              headers=HEADERS, timeout=30)
    r.raise_for_status()
    r.encoding = "utf-8"
    items = r.json().get("list") or []
    return pd.DataFrame(
        [{"ticker": x["CMP_CD"], "name": x["CMP_KOR"], "float_mktcap": float(x["MKT_VAL"]) * 1e6}
         for x in items],
        columns=["ticker", "name", "float_mktcap"],
    )


def fetch_on_or_before(code: str, on: date, max_back: int = 10,
                       session: requests.Session | None = None) -> tuple[date | None, pd.DataFrame]:
    """on 이전 가장 가까운 거래일의 구성종목. 못 찾으면 (None, 빈 표)."""
    for i in range(max_back + 1):
        d = on - timedelta(days=i)
        if d.weekday() >= 5:
            continue
        df = fetch_components(code, d, session)
        time.sleep(0.2)
        if not df.empty:
            return d, df
    log.warning("WICS %s: %s 이전 %d일 안에 데이터 없음", code, on, max_back)
    return None, pd.DataFrame(columns=["ticker", "name", "float_mktcap"])
