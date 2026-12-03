"""업종별 수집 현황 요약: python -m sector_monitor.coverage

각 종목의 '편입 기간' 안에서 거래일(수집된 전체 종목 날짜의 합집합)마다 데이터가 있는지 본다.
- 상장 전/데이터 시작 전: 편입 기간인데 첫 데이터보다 앞선 거래일 (보통 신규상장)
- 상장폐지/데이터 끝 후: 편입 기간인데 마지막 데이터보다 뒤의 거래일 (보통 상장폐지·합병)
- 중간 누락: 첫 데이터와 마지막 데이터 사이에 빠진 거래일 (수집 오류 가능성 → 확인 필요)
"""
from __future__ import annotations

import sys

import pandas as pd

from . import storage, universe
from .collect import PRICES_KR
from .settings import today_kst


def _ranges(dates: list[pd.Timestamp], calendar: pd.DatetimeIndex) -> str:
    """연속 거래일을 묶어 'YYYY-MM-DD~YYYY-MM-DD' 형태로."""
    if not dates:
        return ""
    pos = calendar.get_indexer(dates)
    out, s = [], 0
    for i in range(1, len(pos) + 1):
        if i == len(pos) or pos[i] != pos[i - 1] + 1:
            a, b = dates[s].date(), dates[i - 1].date()
            out.append(f"{a}" if a == b else f"{a}~{b}")
            s = i
    return ", ".join(out)


def ticker_gaps(periods: pd.DataFrame, prices: pd.DataFrame) -> pd.DataFrame:
    calendar = pd.DatetimeIndex(sorted(prices["date"].unique()))
    by_t = {t: pd.DatetimeIndex(g["date"]) for t, g in prices.groupby("ticker")}
    cap_na = prices[prices["mktcap"].isna()].groupby("ticker").size().to_dict()
    rows = []
    for (sector, ticker), g in periods.groupby(["sector", "ticker"]):
        mask = pd.Series(False, index=calendar)
        for r in g.itertuples():
            mask |= (calendar >= r.start) & (calendar <= r.end)
        need = calendar[mask.to_numpy()]
        have = by_t.get(ticker, pd.DatetimeIndex([]))
        missing = need.difference(have)
        first, last = (have.min(), have.max()) if len(have) else (None, None)
        pre = [d for d in missing if first is None or d < first]
        post = [d for d in missing if last is not None and d > last]
        mid = [d for d in missing if first is not None and first < d < last]
        rows.append({
            "sector": sector, "ticker": ticker, "name": g["name"].iloc[-1],
            "need_days": len(need), "have_days": len(need) - len(missing),
            "mktcap_missing_rows": cap_na.get(ticker, 0),
            "before_first": len(pre), "after_last": len(post), "middle_gap": len(mid),
            "before_first_range": _ranges(pre, calendar), "after_last_range": _ranges(post, calendar),
            "middle_gap_range": _ranges(mid, calendar),
        })
    return pd.DataFrame(rows)


def sector_summary(gaps: pd.DataFrame, prices: pd.DataFrame, periods: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for sector, g in gaps.groupby("sector", sort=False):
        tickers = set(g["ticker"])
        p = prices[prices["ticker"].isin(tickers)]
        rows.append({
            "업종": sector,
            "편입 종목 수(기간 전체)": len(tickers),
            "수집 행 수(편입 기간 밖 포함)": len(p),
            "필요 행 수": int(g["need_days"].sum()),
            "확보율%": round(100 * g["have_days"].sum() / max(g["need_days"].sum(), 1), 1),
            "시총 빈 행": int(p["mktcap"].isna().sum()),
            "상장 전 구간 종목": int((g["before_first"] > 0).sum()),
            "상장폐지 후 구간 종목": int((g["after_last"] > 0).sum()),
            "중간 누락 종목": int((g["middle_gap"] > 0).sum()),
        })
    return pd.DataFrame(rows)


def main() -> int:
    prices = storage.read(PRICES_KR)
    cons = storage.read(universe.PATH)
    if prices.empty or cons.empty:
        print("아직 수집된 데이터가 없습니다. 먼저 python -m sector_monitor.collect 를 실행하세요.")
        return 1
    periods = universe.membership_periods(cons, today_kst())
    gaps = ticker_gaps(periods, prices)
    pd.set_option("display.width", 200, "display.max_columns", 20, "display.max_colwidth", 80)
    print(sector_summary(gaps, prices, periods).to_string(index=False))
    issues = gaps[(gaps["middle_gap"] > 0) | (gaps["after_last"] > 0) | (gaps["before_first"] > 0)]
    if not issues.empty:
        print("\n[빠진 기간이 있는 종목]")
        print(issues[["sector", "ticker", "name", "before_first_range", "after_last_range",
                      "middle_gap_range"]].to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
