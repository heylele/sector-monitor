"""공식 종가 기준 수정주가(수익률 계산용).

- KRX 공식 종가(close)는 정확하지만 분할·병합·무상증자 때 가격이 기계적으로 튄다.
  (pykrx로 받는 KRX '수정종가'는 실제로 수정되지 않아 쓸 수 없음 — 2026-12-03 확인)
- 네이버 수정주가(adj_close_naver)는 그런 이벤트를 반영하지만, 종가에 시간외 거래가 섞여
  공식 종가와 가끔 1~2% 어긋난다.
→ 평소에는 공식 종가로 일간 수익률을 계산하고, 기업 이벤트가 있는 날(두 수익률 차이가 EVENT_GAP 초과
  또는 상장주식수 변경)에만 네이버 수익률을 쓴다. 마지막 날 값 = 마지막 공식 종가가 되도록 맞춘다.
"""
from __future__ import annotations

import pandas as pd

EVENT_GAP = 0.05        # 공식·네이버 일간 수익률 차이가 이보다 크면 기업 이벤트로 본다(실측 99.9% 구간 ≈ 4.9%)
SHARE_CHANGE = 0.005    # 상장주식수가 0.5% 넘게 바뀐 날도 이벤트로 본다


def daily_returns(one: pd.DataFrame) -> pd.Series:
    """한 종목(날짜순)의 일간 수익률. 첫날은 NaN."""
    one = one.sort_values("date")
    raw = one["close"].pct_change(fill_method=None)
    nav = one["adj_close_naver"].pct_change(fill_method=None)
    shares = one["shares"].pct_change(fill_method=None).abs() > SHARE_CHANGE
    event = shares | ((raw - nav).abs() > EVENT_GAP) | raw.isna()
    r = raw.where(~event, nav)
    r.iloc[0] = float("nan")
    return r.set_axis(one["date"].to_numpy())


def adjusted_close(one: pd.DataFrame) -> pd.Series:
    """daily_returns를 누적해 만든 수정종가. 마지막 날 = 마지막 공식 종가(없으면 네이버 값)."""
    r = daily_returns(one)
    growth = (1 + r.fillna(0)).cumprod()
    one = one.sort_values("date")
    last = one["close"].iloc[-1]
    if pd.isna(last):
        last = one["adj_close_naver"].iloc[-1]
    return growth / growth.iloc[-1] * last


def add_adjusted(prices: pd.DataFrame) -> pd.DataFrame:
    """전체 표에 adj_close(공식 종가 기준 수정주가)와 ret(일간 수익률) 열을 붙인다."""
    parts = []
    for _, g in prices.sort_values(["ticker", "date"]).groupby("ticker", sort=False):
        g = g.copy()
        g["ret"] = daily_returns(g).to_numpy()
        g["adj_close"] = adjusted_close(g).to_numpy()
        parts.append(g)
    return pd.concat(parts, ignore_index=True)
