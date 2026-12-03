"""2단계 업종 지표 계산: python -m sector_monitor.metrics

결과 파일(data/)
  sector_daily_kr.parquet     일별 업종지수(시총가중 index_cw, 동일가중 index_ew, 시작일=100), 합산 시총·거래대금, PER
  sector_quarterly_kr.parquet 분기별 업종 합산 매출·이익과 전년동기 대비 증가율(YoY), 업종지수 분기 수익률
  sector_lag_kr.parquet       업종지수 분기 수익률 vs 이익 YoY 교차상관(시차 -4~+4분기)
  sector_flow_kr.parquet      최근 1주·1개월·3개월·1년 수익률, 거래대금 5일 평균 ÷ 20일 평균, 변동성(20일)과 1년 내 순위, 1년 고점 대비 하락폭

계산 원칙
  - 지수: 그날 편입된 종목들의 일간 수익률을 전일 시총으로 가중(동일가중은 단순평균)해 이어 붙인다.
    상장 첫날은 전일 값이 없어 다음 날부터 반영된다(상장일 이후 편입).
  - PER: 업종 합산 시총(보통주+우선주) ÷ 업종 합산 최근 4개 분기(TTM) 지배주주 순이익. 공시일 이후에만 그 실적을 쓴다
    (미래 정보 사용 방지). 실적이 있는 종목의 시총만 분자에 넣고, 합산 이익이 0 이하이면 비워 둔다.
  - 분기 합산 실적: 그 분기에 편입돼 있던 종목의 합. 구성 이력(5년)보다 앞선 분기는 가장 오래된 구성을 쓴다.
  - YoY: 같은 종목끼리 비교(올해와 작년 실적이 모두 있는 종목만 합산). 합산 이익이 적자인 쪽이 있으면 비움.
  - 이익 지표: 영업이익. 설정에서 profit: net_income 인 업종(은행)은 지배주주 순이익.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date

import numpy as np
import pandas as pd

from . import adjust, storage, universe
from .earnings import EARN
from .settings import DATA_DIR, load_config, setup_logging, today_kst

OUT = {k: DATA_DIR / f"sector_{k}_kr.parquet" for k in ("daily", "quarterly", "lag", "flow")}
LAGS = range(-4, 5)
SMALL_SAMPLE = 30      # 표본이 이보다 적으면 경고
SURGE_RATIO = 1.5      # 거래대금 5일 평균 ÷ 20일 평균이 이 이상이면 급증(README 결정 7)
TTM_MAX_AGE_DAYS = 270  # 마지막 분기말이 이보다 오래된 TTM 이익은 쓰지 않음(상장폐지 등)


# ---------------------------------------------------------------- 업종지수

def member_rows(prices: pd.DataFrame, periods: pd.DataFrame) -> pd.DataFrame:
    """가격표에 업종 편입 정보를 붙인다(편입 기간 안의 날짜만). prev_mktcap = 전 거래일 시총."""
    p = prices.sort_values(["ticker", "date"]).copy()
    p["prev_mktcap"] = p.groupby("ticker")["mktcap"].shift(1)
    m = p.merge(periods[["sector", "ticker", "start", "end"]], on="ticker")
    return m[(m["date"] >= m["start"]) & (m["date"] <= m["end"])].drop(columns=["start", "end"])


def sector_index(rows: pd.DataFrame) -> pd.DataFrame:
    """열: date, sector, ret_cw, ret_ew, index_cw, index_ew, mktcap, value_traded, n_members."""
    r = rows.copy()
    valid = r["ret"].notna() & r["prev_mktcap"].gt(0)
    r["w"] = r["prev_mktcap"].where(valid)
    r["wr"] = r["w"] * r["ret"].where(valid)
    g = r.groupby(["sector", "date"])
    out = pd.DataFrame({
        "ret_cw": g["wr"].sum(min_count=1) / g["w"].sum(min_count=1),
        "ret_ew": g["ret"].mean(),
        "mktcap": g["mktcap"].sum(min_count=1),
        "value_traded": g["value_traded"].sum(min_count=1),
        "n_members": g["ticker"].nunique(),
    }).reset_index().sort_values(["sector", "date"])
    first = out.groupby("sector").cumcount() == 0
    for k in ("cw", "ew"):
        out[f"ret_{k}"] = out[f"ret_{k}"].fillna(0.0)
        out.loc[first, f"ret_{k}"] = 0.0  # 시작일 = 100
        out[f"index_{k}"] = out.groupby("sector")[f"ret_{k}"].transform(lambda s: 100 * (1 + s).cumprod())
    return out.reset_index(drop=True)


# ---------------------------------------------------------------- PER

def company_caps(prices: pd.DataFrame, prefs: pd.DataFrame) -> pd.DataFrame:
    """회사 전체 시총·주식수 = 보통주 + 같은 회사 우선주(같은 날). 지배주주 순이익에는 우선주 몫도 들어 있어
    PER·EPS 는 이 값으로 계산한다(README 결정 20). 열: date, ticker(보통주), mktcap_total, shares_total."""
    base = prices[["date", "ticker", "mktcap", "shares"]]
    if prefs is None or prefs.empty:
        return base.rename(columns={"mktcap": "mktcap_total", "shares": "shares_total"})
    link = prefs[["ticker", "pref"]].rename(columns={"ticker": "common", "pref": "ticker"})
    p = base.merge(link, on="ticker")
    agg = (p.groupby(["common", "date"])[["mktcap", "shares"]].sum(min_count=1)
           .rename(columns={"mktcap": "pref_cap", "shares": "pref_shares"}).reset_index()
           .rename(columns={"common": "ticker"}))
    out = base[~base["ticker"].isin(link["ticker"])].merge(agg, on=["date", "ticker"], how="left")
    out["mktcap_total"] = out["mktcap"] + out["pref_cap"].fillna(0)
    out["shares_total"] = out["shares"] + out["pref_shares"].fillna(0)
    return out[["date", "ticker", "mktcap_total", "shares_total"]]


def ttm_net_income(earn: pd.DataFrame) -> pd.DataFrame:
    """종목별 TTM 지배주주 순이익과 그것을 알 수 있게 된 날(4개 분기 중 마지막 공시일).
    열: ticker, available, ttm_end, ttm_ni. 4개 분기가 연속일 때만."""
    rows = []
    for t, g in earn.dropna(subset=["net_income"]).sort_values("period_end").groupby("ticker"):
        g = g.drop_duplicates("quarter", keep="last")
        qn = pd.PeriodIndex(g["quarter"], freq="Q").asi8 if len(g) else []
        ni, filed, ends = g["net_income"].to_numpy(), g["filed"].to_numpy(), g["period_end"].to_numpy()
        for i in range(3, len(g)):
            if qn[i] - qn[i - 3] == 3:
                rows.append({"ticker": t, "available": pd.Timestamp(filed[i - 3:i + 1].max()),
                             "ttm_end": pd.Timestamp(ends[i]), "ttm_ni": float(ni[i - 3:i + 1].sum())})
    return pd.DataFrame(rows, columns=["ticker", "available", "ttm_end", "ttm_ni"])


def sector_per(rows: pd.DataFrame, ttm: pd.DataFrame) -> pd.DataFrame:
    """열: sector, date, per, per_coverage(실적이 있는 종목의 시총 비중)."""
    left = rows[["sector", "date", "ticker", "mktcap"]].sort_values("date")
    if ttm.empty:
        out = left.groupby(["sector", "date"]).size().reset_index()[["sector", "date"]]
        return out.assign(per=np.nan, per_coverage=0.0)
    right = ttm.sort_values("available")
    m = pd.merge_asof(left, right, left_on="date", right_on="available", by="ticker", direction="backward")
    stale = (m["date"] - m["ttm_end"]).dt.days > TTM_MAX_AGE_DAYS
    m.loc[stale, "ttm_ni"] = np.nan
    m["cap_with"] = m["mktcap"].where(m["ttm_ni"].notna())
    g = m.groupby(["sector", "date"])
    out = pd.DataFrame({"cap_with": g["cap_with"].sum(min_count=1), "ni": g["ttm_ni"].sum(min_count=1),
                        "cap": g["mktcap"].sum(min_count=1)}).reset_index()
    out["per"] = (out["cap_with"] / out["ni"]).where(out["ni"] > 0)
    out["per_coverage"] = (out["cap_with"] / out["cap"]).fillna(0.0)
    return out[["sector", "date", "per", "per_coverage"]]


# ---------------------------------------------------------------- 분기 실적 합산

def quarter_members(cons: pd.DataFrame, quarters: list[pd.Period]) -> pd.DataFrame:
    """분기별 편입 종목. 분기 q에는 직전 분기말(q-1 말) 재구성 결과를 쓴다.
    구성 이력이 없는 옛 분기는 가장 오래된 구성, 이후 분기는 가장 최근 구성. 열: quarter, sector, ticker, backfilled."""
    rb = sorted(pd.DatetimeIndex(cons["rebalance_date"].unique()))
    by_rb = {d.to_period("Q"): d for d in rb}
    first_q, last_q = min(by_rb), max(by_rb)
    parts = []
    for q in quarters:
        src = q - 1
        backfilled = src < first_q
        src = first_q if backfilled else min(src, last_q)
        c = cons[cons["rebalance_date"] == by_rb[src]][["sector", "ticker"]]
        parts.append(c.assign(quarter=str(q), backfilled=backfilled))
    return pd.concat(parts, ignore_index=True)


def _yoy(cur: pd.Series, prev: pd.Series) -> float:
    both = cur.notna() & prev.notna()
    a, b = cur[both].sum(), prev[both].sum()
    if not both.any() or a <= 0 or b <= 0:  # 적자가 낀 비교는 의미가 없어 비움(README 결정 5)
        return np.nan
    return a / b - 1


def sector_quarterly(earn: pd.DataFrame, cons: pd.DataFrame, profit_of: dict[str, str]) -> pd.DataFrame:
    """열: sector, quarter, revenue, profit, profit_metric, net_income, n_members, n_reported, complete,
    revenue_yoy, profit_yoy, backfilled."""
    e = earn.sort_values("period_end").drop_duplicates(["ticker", "quarter"], keep="last")
    quarters = sorted(pd.PeriodIndex(e["quarter"].unique(), freq="Q"))
    mem = quarter_members(cons, quarters)
    m = mem.merge(e[["ticker", "quarter", "revenue", "op_income", "net_income"]],
                  on=["ticker", "quarter"], how="left")
    m["profit"] = np.where(m["sector"].map(profit_of).eq("net_income"), m["net_income"], m["op_income"])
    has_any = set(e["ticker"])
    rows = []
    for (sector, q), g in m.groupby(["sector", "quarter"]):
        prev_e = e[e["quarter"] == str(pd.Period(q, "Q") - 4)].set_index("ticker")
        g = g.set_index("ticker")
        prev_rev = prev_e["revenue"].reindex(g.index)
        prev_profit = (prev_e["net_income"] if profit_of.get(sector) == "net_income" else prev_e["op_income"]).reindex(g.index)
        expected = [t for t in g.index if t in has_any]
        rows.append({
            "sector": sector, "quarter": q,
            "revenue": g["revenue"].sum(min_count=1), "profit": g["profit"].sum(min_count=1),
            "profit_metric": profit_of.get(sector, "op_income"),
            "net_income": g["net_income"].sum(min_count=1),
            "n_members": len(g), "n_reported": int(g["profit"].notna().sum()),
            "complete": bool(g.loc[expected, "profit"].notna().all()) if expected else False,
            "revenue_yoy": _yoy(g["revenue"], prev_rev), "profit_yoy": _yoy(g["profit"], prev_profit),
            "backfilled": bool(g["backfilled"].iloc[0]),
        })
    return pd.DataFrame(rows).sort_values(["sector", "quarter"]).reset_index(drop=True)


# ---------------------------------------------------------------- 시차 분석

def quarterly_returns(daily: pd.DataFrame, today: date) -> pd.DataFrame:
    """업종지수 분기 수익률(끝난 분기만, 직전 분기말 값이 있는 분기만). 열: sector, quarter, index_return."""
    d = daily.assign(quarter=daily["date"].dt.to_period("Q"))
    last = d.sort_values("date").groupby(["sector", "quarter"])["index_cw"].last().reset_index()
    last["index_return"] = last.groupby("sector")["index_cw"].pct_change(fill_method=None)
    first_q = d.groupby("sector")["quarter"].min()
    cur_q = pd.Period(today, "Q")
    last = last[(last["quarter"] < cur_q) & (last["quarter"] > last["sector"].map(first_q))]
    last["quarter"] = last["quarter"].astype(str)
    return last[["sector", "quarter", "index_return"]]


def lag_correlation(qret: pd.DataFrame, qearn: pd.DataFrame) -> pd.DataFrame:
    """corr(지수 수익률[t], 이익 YoY[t+lag]). lag > 0 이면 '주가가 실적보다 lag분기 먼저 움직임'."""
    rows = []
    for sector, r in qret.groupby("sector"):
        ret = r.set_index(pd.PeriodIndex(r["quarter"], freq="Q"))["index_return"]
        e = qearn[(qearn["sector"] == sector) & qearn["complete"]]
        yoy = e.set_index(pd.PeriodIndex(e["quarter"], freq="Q"))["profit_yoy"].dropna()
        for lag in LAGS:
            shifted = yoy.copy()
            shifted.index = shifted.index - lag  # yoy[t+lag] 를 t 위치로
            pair = pd.concat([ret, shifted], axis=1, join="inner").dropna()
            n = len(pair)
            corr = pair.iloc[:, 0].corr(pair.iloc[:, 1]) if n >= 3 else np.nan
            rows.append({"sector": sector, "lag": lag, "corr": corr, "n": n,
                         "warning": f"표본 {n}개 — 우연히 나온 값일 수 있음" if n < SMALL_SAMPLE else ""})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- 자금 흐름

def _ret(a: np.ndarray, k: int) -> float:
    return a[-1] / a[-1 - k] - 1 if len(a) > k else np.nan


VOL_WINDOW = 20        # 변동성 계산 기간(거래일)
TRADING_DAYS = 252


def volatility(ret: pd.Series) -> tuple[float, float, float]:
    """(최근 20일 변동성(연율), 최근 1년 20일 변동성의 중간값, 지금 변동성이 최근 1년 중 몇 % 위치인지 0~1)."""
    roll = ret.rolling(VOL_WINDOW).std() * np.sqrt(TRADING_DAYS)
    year = roll.dropna().tail(TRADING_DAYS)
    if year.empty:
        return np.nan, np.nan, np.nan
    now = year.iloc[-1]
    return float(now), float(year.median()), float((year <= now).mean())


def fund_flow(daily: pd.DataFrame, rows: pd.DataFrame, prices: pd.DataFrame) -> pd.DataFrame:
    """최근 수익률과 거래대금 급증 비율. 거래대금은 '지금 구성종목'의 최근 20거래일 거래대금으로 계산
    (분기 재구성 때 종목이 바뀌어 생기는 가짜 급증을 피함)."""
    out = []
    for sector, d in daily.sort_values("date").groupby("sector"):
        idx, ew = d["index_cw"].to_numpy(), d["index_ew"].to_numpy()
        last_day = d["date"].iloc[-1]
        cur = rows[(rows["sector"] == sector) & (rows["date"] == last_day)]["ticker"]
        vt = prices[prices["ticker"].isin(cur)]
        s = vt.groupby("date")["value_traded"].sum().sort_index().tail(20)
        avg20 = s.mean()
        r5 = s.tail(5).mean() / avg20 if avg20 else np.nan
        vol, vol_med, vol_rank = volatility(d["ret_cw"].iloc[1:])
        year = idx[-TRADING_DAYS:]
        out.append({"sector": sector, "date": last_day,
                    "ret_1w": _ret(idx, 5), "ret_1m": _ret(idx, 21), "ret_3m": _ret(idx, 63), "ret_1y": _ret(idx, 252),
                    "ret_1w_ew": _ret(ew, 5), "ret_1m_ew": _ret(ew, 21), "ret_3m_ew": _ret(ew, 63), "ret_1y_ew": _ret(ew, 252),
                    "vol_20d": vol, "vol_1y_median": vol_med, "vol_rank_1y": vol_rank,
                    "drawdown_1y": year[-1] / year.max() - 1 if len(year) else np.nan,
                    "value_traded_5d_vs_20d": r5,
                    "value_traded_1d_vs_20d": s.iloc[-1] / avg20 if avg20 else np.nan,
                    "surge": bool(r5 >= SURGE_RATIO) if pd.notna(r5) else False})
    return pd.DataFrame(out)


# ---------------------------------------------------------------- 실행

def run_kr(cfg: dict) -> int:
    log = setup_logging("metrics_kr")
    today = today_kst()
    prices = storage.read(DATA_DIR / "prices_kr.parquet")
    cons = storage.read(universe.PATH)
    earn = storage.read(EARN["kr"])
    if prices.empty or cons.empty:
        log.error("주가 또는 구성종목이 없습니다. 먼저 collect 를 실행하세요.")
        return 1
    prices = adjust.add_adjusted(prices)
    periods = universe.membership_periods(cons, today)
    rows = member_rows(prices, periods)

    daily = sector_index(rows)
    if not earn.empty:
        caps = company_caps(prices, storage.read(universe.PREF_PATH))
        rows_total = rows.drop(columns="mktcap").merge(
            caps[["date", "ticker", "mktcap_total"]].rename(columns={"mktcap_total": "mktcap"}),
            on=["date", "ticker"], how="left")
        daily = daily.merge(sector_per(rows_total, ttm_net_income(earn)), on=["sector", "date"], how="left")
    else:
        log.warning("실적 파일이 없어 PER·분기 실적·시차 분석을 건너뜁니다")
        daily = daily.assign(per=np.nan, per_coverage=0.0)
    daily.to_parquet(OUT["daily"], index=False)
    log.info("업종지수: %d업종, %s~%s", daily["sector"].nunique(), daily["date"].min().date(), daily["date"].max().date())

    flow = fund_flow(daily, rows, prices)
    flow.to_parquet(OUT["flow"], index=False)

    if not earn.empty:
        profit_of = {n: s.get("profit", "op_income") for n, s in cfg["kr"]["sectors"].items()}
        qearn = sector_quarterly(earn, cons, profit_of)
        qret = quarterly_returns(daily, today)
        qearn = qearn.merge(qret, on=["sector", "quarter"], how="left")
        qearn.to_parquet(OUT["quarterly"], index=False)
        lag = lag_correlation(qret, qearn)
        lag.to_parquet(OUT["lag"], index=False)
        log.info("분기 실적 %d행, 시차 분석 %d행", len(qearn), len(lag))
    return 0


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description="업종 지표 계산").parse_args(argv)
    return run_kr(load_config())


if __name__ == "__main__":
    sys.exit(main())
