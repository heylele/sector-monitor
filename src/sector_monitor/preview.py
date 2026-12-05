"""실적 프리뷰 수집: python -m sector_monitor.preview   (README 결정 29)

지금 업종 구성종목마다 WiseReport(FnGuide)에서 아래를 받아 data/ 에 쌓고, 실적 발표 예정일을 정한다.
  consensus_q_kr.parquet      분기 컨센서스(매출·영업이익·순이익·EPS), 다음 분기는 1주·1개월·3개월·1년 전 값도. 받은 날별
  surprise_kr.parquet         분기 실적(처음 발표된 잠정치)·발표일·발표 직전/1·3개월 전 컨센서스. 사이트는 최근 3개 분기만
                              보여 주므로, 받을 때마다 합쳐 두어 4~8개 분기 이력이 저절로 쌓이게 한다
  analyst_kr.parquet          투자의견 평균·분포, 평균 목표주가, 추정기관수, 최근 1개월 목표가 상향/하향 수. 받은 날별
  analyst_brokers_kr.parquet  증권사별 최근 목표가·투자의견(가장 최근 받은 것만)
  earnings_dates_kr.parquet   분기별 실적 발표일(FnGuide 발표일, DART 잠정실적 공시일). 예정일 추정의 근거
  earnings_calendar_kr.parquet 종목별 다음 발표 분기와 예정일(확정 = IR 공시, 추정 = 작년 같은 분기 발표일 + 52주 또는 제출기한)
일부 종목 실패는 경고로만 남긴다. 전부 실패하면(사이트 형식 변경·차단 의심) 실패로 끝난다.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time

import pandas as pd

from . import disclosures, storage, universe
from .settings import DATA_DIR, load_config, now_kst, setup_logging, today_kst
from .sources import dart, wisereport

PATH_CNS = DATA_DIR / "consensus_q_kr.parquet"
PATH_SURP = DATA_DIR / "surprise_kr.parquet"
PATH_ANALYST = DATA_DIR / "analyst_kr.parquet"
PATH_BROKERS = DATA_DIR / "analyst_brokers_kr.parquet"
PATH_DATES = DATA_DIR / "earnings_dates_kr.parquet"
PATH_CAL = DATA_DIR / "earnings_calendar_kr.parquet"
STATUS = DATA_DIR / "status_preview_kr.json"
CORP_PATH = DATA_DIR / "dart_corp_kr.parquet"
SLEEP = 0.3                 # 요청 간격(사이트 부담 줄이기)
SURPRISE_BAND = 0.05        # 컨센서스 대비 ±5% 이상이면 상회/하회, 그 사이는 부합(사용자 결정 2026-12-04)
FLAT_BAND = 0.01            # 추정치 변화가 ±1% 안이면 '변화 없음'
TARGET_DAYS = 30            # '최근 목표가 변화' 기간
YEAR_SHIFT = pd.Timedelta(days=364)   # 52주 뒤 = 같은 요일
DART_WINDOW_DAYS = 100      # 분기말부터 이 기간 안에 나온 잠정실적을 그 분기 것으로 본다


# ---------------------------------------------------------------- 분기·날짜 계산

def quarter_end(q: str) -> pd.Timestamp:
    return pd.Period(q, freq="Q").end_time.normalize()


def shift_q(q: str, n: int) -> str:
    return str(pd.Period(q, freq="Q") + n)


def filing_deadline(q: str) -> pd.Timestamp:
    """정기보고서 법정 제출기한: 분기·반기는 분기말 + 45일, 사업보고서(4분기)는 + 90일."""
    return quarter_end(q) + pd.Timedelta(days=90 if q.endswith("Q4") else 45)


def reported_quarter(day) -> str:
    """그날 발표된 실적이 어느 분기 것인지: 그날 전에 끝난 마지막 분기(잠정실적은 분기 끝나고 나온다)."""
    return str(pd.Period(pd.Timestamp(day), freq="Q") - 1)


def is_prelim(report_nm: str) -> bool:
    """잠정실적 공시 본문(정정·자회사 공시 제외)."""
    n = re.sub(r"\s+", "", report_nm or "")
    return "잠정)실적" in n and "정정" not in n and "자회사" not in n and "첨부" not in n


def is_consolidated(report_nm: str) -> bool:
    return "연결재무제표기준" in re.sub(r"\s+", "", report_nm or "")


def surprise_pct(actual: float, est: float) -> float:
    """(실적 − 컨센서스) ÷ |컨센서스|. 컨센서스가 0이거나 없으면 NaN."""
    if actual is None or est is None or pd.isna(actual) or pd.isna(est) or est == 0:
        return math.nan
    return (actual - est) / abs(est)


def surprise_class(p: float) -> str | None:
    if p is None or pd.isna(p):
        return None
    return "beat" if p >= SURPRISE_BAND else "miss" if p <= -SURPRISE_BAND else "inline"


SURPRISE_LABEL = {"beat": "상회", "miss": "하회", "inline": "부합"}


def change(now: float, past: float) -> float:
    if now is None or past is None or pd.isna(now) or pd.isna(past) or past == 0:
        return math.nan
    return (now - past) / abs(past)


def growth(est: float, base: float) -> tuple[float, str | None]:
    """예상 성장률(컨센서스 ÷ 비교 분기 실적 − 1)과 적자가 끼어 있을 때의 말. 비교할 수 없으면 (nan, None)."""
    if est is None or base is None or pd.isna(est) or pd.isna(base):
        return math.nan, None
    if base > 0 and est > 0:
        return est / base - 1, None
    if base <= 0 < est:
        return math.nan, "흑자 전환"
    if base > 0 >= est:
        return math.nan, "적자 전환"
    return math.nan, "적자 축소" if est > base else "적자 지속"


ACTUAL_COL = {"op": "op_income", "ni": "net_income"}


def actual_of(t: str, q: str, m: str, earn: pd.DataFrame, surp: pd.DataFrame) -> float:
    """분기 실적: FnGuide 처음 발표치(컨센서스와 같은 출처)가 있으면 그것, 없으면 DART 분기 실적."""
    if surp is not None and not surp.empty:
        s = surp[(surp["ticker"] == t) & (surp["quarter"] == q) & (surp["account"] == m)]["actual"].dropna()
        if not s.empty:
            return float(s.iloc[0])
    if earn is not None and not earn.empty:
        e = earn[(earn["ticker"] == t) & (earn["quarter"] == q)][ACTUAL_COL[m]].dropna()
        if not e.empty:
            return float(e.iloc[-1])
    return math.nan


def direction(c: float) -> str | None:
    if c is None or pd.isna(c):
        return None
    return "up" if c > FLAT_BAND else "down" if c < -FLAT_BAND else "flat"


# ---------------------------------------------------------------- 발표일·예정일

def dates_from_sources(surp: pd.DataFrame, disc: pd.DataFrame) -> pd.DataFrame:
    """FnGuide 발표일(서프라이즈 표)과 DART 잠정실적 공시일 → (ticker, quarter, announced, source)."""
    rows = []
    if not surp.empty:
        s = surp.dropna(subset=["announced"]).drop_duplicates(["ticker", "quarter"])
        rows += [{"ticker": r.ticker, "quarter": r.quarter, "announced": pd.Timestamp(r.announced), "source": "FnGuide"}
                 for r in s.itertuples()]
    if not disc.empty:
        d = disc[(disc["category"] == "실적") & disc["report_nm"].map(is_prelim)].copy()
        consol = set(d[d["report_nm"].map(is_consolidated)]["ticker"])
        # 연결 잠정실적을 내는 회사의 별도 '영업(잠정)실적'은 월별 판매·수주 실적인 경우가 많아 뺀다(현대차·HD한국조선해양)
        d = d[~d["ticker"].isin(consol) | d["report_nm"].map(is_consolidated)]
        d = d.sort_values("rcept_dt").drop_duplicates(["ticker", "rcept_dt"])
        for r in d.itertuples():
            rows.append({"ticker": r.ticker, "quarter": reported_quarter(r.rcept_dt),
                         "announced": pd.Timestamp(r.rcept_dt), "source": "DART 잠정"})
    out = pd.DataFrame(rows, columns=["ticker", "quarter", "announced", "source"])
    # 같은 분기에 잠정실적이 여러 번이면 첫 공시만
    return out.sort_values("announced").drop_duplicates(["ticker", "quarter", "source"])


def first_prelim(items: list[dict]) -> str | None:
    """DART 공시 목록에서 분기 실적 잠정 공시일. 연결 기준이 있으면 그중 첫 번째, 없으면 별도 기준 첫 번째."""
    pre = [it for it in items if is_prelim(it.get("report_nm", ""))]
    con = [it for it in pre if is_consolidated(it["report_nm"])]
    pick = con or pre
    return min(it["rcept_dt"] for it in pick) if pick else None


def known_dates(dates: pd.DataFrame, earn: pd.DataFrame) -> pd.Series:
    """(ticker, quarter) → 발표일. 믿을 만한 순서: FnGuide 발표일 > DART 잠정실적 공시일 > 정기보고서 제출일."""
    parts = []
    if not dates.empty:
        d = dates.dropna(subset=["announced"])[["ticker", "quarter", "announced", "source"]].copy()
        d["rank"] = d["source"].map({"FnGuide": 0, "DART 잠정": 1}).fillna(1)
        parts.append(d)
    if not earn.empty:
        e = earn.dropna(subset=["filed"]).rename(columns={"filed": "announced"})[["ticker", "quarter", "announced"]].copy()
        e["rank"] = 2
        parts.append(e)
    if not parts:
        return pd.Series(dtype="datetime64[ns]")
    a = pd.concat(parts, ignore_index=True)
    a["quarter"] = a["quarter"].astype(str)
    a = a.sort_values(["rank", "announced"]).drop_duplicates(["ticker", "quarter"])
    return a.set_index(["ticker", "quarter"])["announced"].sort_index()


def build_calendar(tickers: list[str], dates: pd.DataFrame, earn: pd.DataFrame, disc: pd.DataFrame,
                   today) -> pd.DataFrame:
    """종목별 다음 발표 분기와 예정일.
    - 다음 분기 = 이미 발표된 마지막 분기의 다음 분기(발표 기록이 없으면 지난 분기).
    - 확정: 그 분기가 끝난 뒤 낸 '실적 발표' 목적 IR 공시의 행사일(오늘 이후).
    - 추정: 작년 같은 분기 발표일 + 52주(같은 요일). 근거가 없거나 제출기한보다 늦으면 정기보고서 제출기한."""
    today = pd.Timestamp(today)
    known = known_dates(dates, earn)
    ir = pd.DataFrame()   # 저장된 ir_earnings 대신 목적 문구로 매번 다시 판단(규칙을 고치면 바로 반영)
    if not disc.empty and "ir_purpose" in disc:
        ir = disc[(disc["category"] == "IR") & disc["ir_purpose"].map(disclosures.is_earnings_ir) & disc["ir_date"].notna()]
    rows = []
    for t in tickers:
        k = known[known.index.get_level_values(0) == t] if len(known) else known
        done = [q for (_, q), d in k.items() if d <= today]
        nq = shift_q(max(done), 1) if done else reported_quarter(today)
        row = {"ticker": t, "quarter": nq, "date": pd.NaT, "kind": None, "basis": None}
        if not ir.empty:
            c = ir[(ir["ticker"] == t) & (ir["rcept_dt"] > quarter_end(nq))]
            c = c[pd.to_datetime(c["ir_date"]) >= today]
            if not c.empty:
                d = pd.to_datetime(c["ir_date"]).min()
                row.update(date=d, kind="확정", basis=f"IR 공시({c['rcept_dt'].min():%m-%d})")
        if row["kind"] is None:
            ya = shift_q(nq, -4)
            prev = k.get((t, ya)) if len(k) else None
            limit = filing_deadline(nq)
            if prev is not None and pd.notna(prev) and prev + YEAR_SHIFT <= limit:
                row.update(date=prev + YEAR_SHIFT, kind="추정", basis=f"작년 같은 분기 발표일 {prev:%Y-%m-%d} 기준")
            else:   # 작년 기록이 없거나, 정정 보고서 날짜처럼 제출기한보다 늦은 날이면 기한을 쓴다
                row.update(date=limit, kind="추정", basis="정기보고서 제출기한 기준")
        rows.append(row)
    return pd.DataFrame(rows, columns=["ticker", "quarter", "date", "kind", "basis"])


def dart_year_ago(tickers_q: list[tuple[str, str]], corp_of: dict, checked: set, log, warnings: list) -> list[dict]:
    """예정일 추정에 쓸 '작년 같은 분기' 잠정실적 공시일을 DART에서 찾는다(분기마다 종목당 한 번만 — 못 찾은 것도 기록)."""
    out = []
    for t, q in tickers_q:
        if (t, q) in checked or t not in corp_of:
            continue
        bgn = quarter_end(q) + pd.Timedelta(days=1)
        end = min(quarter_end(q) + pd.Timedelta(days=DART_WINDOW_DAYS), pd.Timestamp(today_kst()))
        try:
            items = dart.list_disclosures(corp_of[t], f"{bgn:%Y%m%d}", f"{end:%Y%m%d}", pblntf_ty="I")
        except dart.LimitReached:
            raise
        except Exception as e:
            warnings.append(f"{t} DART 발표일 조회 실패: {dart.redact(e)}")
            continue
        hit = first_prelim(items)
        out.append({"ticker": t, "quarter": q, "announced": pd.Timestamp(hit) if hit else pd.NaT,
                    "source": "DART 잠정" if hit else "DART 없음"})
    log.info("DART 작년 발표일: %d건 조회, %d건 찾음", len(out), sum(pd.notna(o["announced"]) for o in out))
    return out


# ---------------------------------------------------------------- 애널리스트

def analyst_summary(summ: dict, brokers: list[dict], asof) -> dict:
    """투자의견 분포(매수·중립·매도·기타)와 최근 1개월 목표가 상향/하향 증권사 수."""
    asof = pd.Timestamp(asof)
    groups = [wisereport.opinion_group(b["opinion"]) for b in brokers]
    recent = [b for b in brokers if pd.Timestamp(b["date"]) >= asof - pd.Timedelta(days=TARGET_DAYS)]
    up = sum(1 for b in recent if pd.notna(b["target"]) and pd.notna(b["prev_target"]) and b["target"] > b["prev_target"])
    down = sum(1 for b in recent if pd.notna(b["target"]) and pd.notna(b["prev_target"]) and b["target"] < b["prev_target"])
    return {**summ, "n_brokers": len(brokers), "n_buy": groups.count("매수"), "n_hold": groups.count("중립"),
            "n_sell": groups.count("매도"), "n_other": groups.count("기타"), "n_raise": up, "n_cut": down}


# ---------------------------------------------------------------- 화면용 묶기

def _latest(df: pd.DataFrame) -> pd.DataFrame:
    """종목마다 가장 최근에 받은 날(asof)의 행들."""
    if df.empty:
        return df
    last = df.groupby("ticker")["asof"].transform("max")
    return df[df["asof"] == last]


def load_view(data_dir) -> dict:
    """대시보드가 읽는 실적 프리뷰 입력. 파일이 없으면 빈 표."""
    rd = lambda p: storage.read(data_dir / p.name)   # noqa: E731
    return {"cns": _latest(rd(PATH_CNS)), "surp": rd(PATH_SURP), "analyst": _latest(rd(PATH_ANALYST)),
            "cal": rd(PATH_CAL), "dates": rd(PATH_DATES)}


def company_preview(tickers: list[str], view: dict, metric_of: dict[str, str], close_of: dict[str, float],
                    earn: pd.DataFrame | None = None) -> pd.DataFrame:
    """기업별 프리뷰 한 줄: 다음 발표(분기·날짜·확정/추정), 그 분기 컨센서스와 1·3개월 변화,
    컨센서스의 전분기·전년 같은 분기 실적 대비 예상 성장률(g_qoq, g_yoy; 적자가 끼면 말로 g_qoq_txt 등), 최근 4개 분기 서프라이즈,
    투자의견 분포·평균 목표주가·상승여력·최근 1개월 목표가 상향/하향, 커버 증권사 수. metric_of: 종목 → 'op' 또는 'ni'(은행)."""
    if all(view[k].empty for k in ("cal", "cns", "surp", "analyst")):   # 아직 한 번도 수집하지 않음
        return pd.DataFrame()
    cal = view["cal"].set_index("ticker") if not view["cal"].empty else pd.DataFrame()
    cns, surp, ana = view["cns"], view["surp"], view["analyst"]
    ana = ana.set_index("ticker") if not ana.empty else pd.DataFrame()
    rows = []
    for t in tickers:
        m = metric_of.get(t, "op")
        r = {"ticker": t, "metric": m, "next_q": None, "date": pd.NaT, "kind": None, "basis": None,
             "est": math.nan, "est_rev": math.nan, "est_q": None, "chg_1m": math.nan, "chg_3m": math.nan, "surprises": [],
             "g_qoq": math.nan, "g_qoq_txt": None, "g_yoy": math.nan, "g_yoy_txt": None}
        if t in cal.index:
            c = cal.loc[t]
            r.update(next_q=c["quarter"], date=c["date"], kind=c["kind"], basis=c["basis"])
        q = cns[cns["ticker"] == t].sort_values("quarter") if not cns.empty else cns
        if not q.empty:
            pick = q[q["quarter"] == r["next_q"]]
            row = (pick if not pick.empty else q).iloc[0]
            r.update(est=row.get(f"{m}_e", math.nan), est_rev=row.get("rev_e", math.nan), est_q=row["quarter"])
            if row["quarter"] == q.iloc[0]["quarter"]:   # 추이는 가장 가까운 추정 분기만 받는다
                r["chg_1m"] = change(r["est"], row.get(f"{m}_1m", math.nan))
                r["chg_3m"] = change(r["est"], row.get(f"{m}_3m", math.nan))
            for key, n in (("g_qoq", 1), ("g_yoy", 4)):
                r[key], r[key + "_txt"] = growth(r["est"], actual_of(t, shift_q(row["quarter"], -n), m, earn, surp))
        if not surp.empty:
            sp = surp[(surp["ticker"] == t) & (surp["account"] == m)].sort_values("quarter", ascending=False).head(4)
            for x in sp.itertuples():
                p = surprise_pct(x.actual, x.est_pre)
                r["surprises"].append({"q": x.quarter, "pct": p, "cls": surprise_class(p), "actual": x.actual,
                                       "est": x.est_pre, "announced": x.announced})
        if t in ana.index:
            a = ana.loc[t]
            close = close_of.get(t, math.nan)
            r.update({k: a.get(k) for k in ("opinion_mean", "target_mean", "n_inst", "n_buy", "n_hold", "n_sell", "n_other",
                                            "n_raise", "n_cut", "n_brokers")})
            r["upside"] = change(a.get("target_mean"), close) if close and pd.notna(close) else math.nan
        rows.append(r)
    return pd.DataFrame(rows)


def upcoming(prev: pd.DataFrame, today, days: int = 14) -> pd.DataFrame:
    """예정일이 오늘부터 days 일 안인 기업, 날짜순."""
    today = pd.Timestamp(today)
    if prev.empty:
        return prev
    d = prev[(prev["date"] >= today) & (prev["date"] <= today + pd.Timedelta(days=days))]
    return d.sort_values(["date", "ticker"])


def next_upcoming(prev: pd.DataFrame, today, n: int = 8) -> pd.DataFrame:
    today = pd.Timestamp(today)
    if prev.empty:
        return prev
    return prev[prev["date"] >= today].sort_values(["date", "ticker"]).head(n)


def recent_results(view: dict, metric_of: dict[str, str], tickers: list[str], today, days: int = 14) -> pd.DataFrame:
    """최근 days 일 안에 발표한 실적과 서프라이즈. FnGuide에 아직 안 들어온 건 DART 잠정 공시일만(서프라이즈 '집계 전')."""
    today = pd.Timestamp(today)
    lo = today - pd.Timedelta(days=days)
    surp, dates = view["surp"], view["dates"]
    rows, seen = [], set()
    if not surp.empty:
        s = surp[surp["ticker"].isin(tickers) & surp["announced"].between(lo, today)]
        for x in s.itertuples():
            if x.account != metric_of.get(x.ticker, "op"):
                continue
            p = surprise_pct(x.actual, x.est_pre)
            rows.append({"ticker": x.ticker, "quarter": x.quarter, "announced": x.announced, "actual": x.actual,
                         "est": x.est_pre, "pct": p, "cls": surprise_class(p), "metric": x.account})
            seen.add((x.ticker, x.quarter))
    if not dates.empty:
        d = dates[dates["ticker"].isin(tickers) & (dates["source"] == "DART 잠정") & dates["announced"].between(lo, today)]
        for x in d.itertuples():
            if (x.ticker, x.quarter) not in seen:
                rows.append({"ticker": x.ticker, "quarter": x.quarter, "announced": x.announced, "actual": math.nan,
                             "est": math.nan, "pct": math.nan, "cls": None, "metric": metric_of.get(x.ticker, "op")})
                seen.add((x.ticker, x.quarter))
    out = pd.DataFrame(rows, columns=["ticker", "quarter", "announced", "actual", "est", "pct", "cls", "metric"])
    return out.sort_values(["announced", "ticker"], ascending=[False, True])


# ---------------------------------------------------------------- 수집 실행

def current_tickers() -> list[str]:
    cons = storage.read(universe.PATH)
    if cons.empty:
        raise RuntimeError("구성종목 파일이 없습니다. 먼저 collect 를 실행하세요.")
    return sorted(set(cons[cons["rebalance_date"] == cons["rebalance_date"].max()]["ticker"]))


def fetch_one(s, t: str, asof: pd.Timestamp) -> tuple[list[dict], list[dict], dict, list[dict]]:
    qs = wisereport.fetch_quarters(s, t)
    trend = wisereport.fetch_trend(s, t, qs[0]["yymm"]) if qs else {}
    trend = {k: v for k, v in trend.items() if not k.endswith("_now")}
    cns = [{"asof": asof, "ticker": t, **{k: v for k, v in q.items() if k != "yymm"}, **(trend if i == 0 else {})}
           for i, q in enumerate(qs)]
    surp = []
    for acc in ("op", "ni"):
        surp += [{"ticker": t, **r, "asof": asof} for r in wisereport.fetch_surprise(s, t, acc)]
    summ, brokers = wisereport.fetch_analyst(s, t)
    ana = {"asof": asof, "ticker": t, **analyst_summary(summ, brokers, asof)}
    brk = [{"ticker": t, **b, "asof": asof} for b in brokers]
    return cns, surp, ana, brk


def run() -> int:
    log = setup_logging("preview_kr")
    status = {"market": "kr", "started_at": now_kst().isoformat(timespec="seconds"), "success": False,
              "problems": [], "ticker_warnings": []}
    try:
        tickers = current_tickers()
        asof = pd.Timestamp(today_kst())
        s = wisereport.session()
        cns, surp, ana, brk, failed = [], [], [], [], []
        for t in tickers:
            try:
                c, sp, a, b = fetch_one(s, t, asof)
                cns += c
                surp += sp
                ana.append(a)
                brk += b
            except Exception as e:
                failed.append(t)
                status["ticker_warnings"].append(f"{t} 실적 프리뷰 실패: {type(e).__name__}: {e}")
                log.warning("%s 실적 프리뷰 실패: %s", t, e)
            time.sleep(SLEEP)
        if tickers and len(failed) == len(tickers):
            raise RuntimeError("모든 종목 실적 프리뷰 수집 실패 — WiseReport 형식 변경 또는 접속 차단 의심")
        if cns:
            storage.upsert(PATH_CNS, pd.DataFrame(cns), ["asof", "ticker", "quarter"])
        if surp:
            sdf = pd.DataFrame(surp)
            sdf["announced"] = pd.to_datetime(sdf["announced"])
            storage.upsert(PATH_SURP, sdf, ["ticker", "quarter", "account"])
        if ana:
            storage.upsert(PATH_ANALYST, pd.DataFrame(ana), ["asof", "ticker"])
        if brk or ana:
            old = storage.read(PATH_BROKERS)
            got = {a["ticker"] for a in ana}
            keep = old[~old["ticker"].isin(got)] if not old.empty else old
            new = pd.DataFrame(brk, columns=["ticker", "broker", "date", "target", "prev_target", "opinion",
                                             "prev_opinion", "asof"])
            merged = pd.concat([keep, new], ignore_index=True) if not keep.empty else new
            PATH_BROKERS.parent.mkdir(exist_ok=True)
            merged.to_parquet(PATH_BROKERS, index=False)

        # 발표일: FnGuide·DART 잠정실적 → 작년 같은 분기가 비어 있으면 DART 에서 찾아 채움 → 예정일
        disc = storage.read(disclosures.PATH)
        earn = storage.read(DATA_DIR / "earnings_kr.parquet")
        dates = dates_from_sources(storage.read(PATH_SURP), disc)
        old_dates = storage.read(PATH_DATES)
        all_dates = pd.concat([old_dates, dates], ignore_index=True) if not old_dates.empty else dates
        cal = build_calendar(tickers, all_dates, earn, disc, asof)
        checked = set(zip(all_dates["ticker"], all_dates["quarter"])) if not all_dates.empty else set()
        # 정기보고서 제출일만 있는 경우도 찾는다(잠정실적이 보통 몇 주 빠르다. 예: 삼성전자 4분기 1월 초 vs 사업보고서 3월)
        need = [(r.ticker, shift_q(r.quarter, -4)) for r in cal.itertuples()
                if r.kind != "확정" and (r.ticker, shift_q(r.quarter, -4)) not in checked]
        corp = storage.read(CORP_PATH)
        if need and not corp.empty:
            try:
                extra = dart_year_ago(need, corp.set_index("ticker")["corp_code"].to_dict(), checked, log,
                                      status["ticker_warnings"])
                dates = pd.concat([dates, pd.DataFrame(extra)], ignore_index=True) if extra else dates
            except dart.DartError as e:   # 인증키 없음·한도 초과: 예정일만 덜 채워지고 나머지는 정상
                status["ticker_warnings"].append(f"DART 발표일 조회 중단: {dart.redact(e)}")
        if not dates.empty:
            all_dates = storage.upsert(PATH_DATES, dates, ["ticker", "quarter", "source"])
        cal = build_calendar(tickers, all_dates, earn, disc, asof)
        cal.to_parquet(PATH_CAL, index=False)

        n_cns = len({c["ticker"] for c in cns})
        log.info("실적 프리뷰: %d종목 중 컨센서스 %d종목, 서프라이즈 %d행, 예정일 확정 %d·추정 %d", len(tickers), n_cns, len(surp),
                 int((cal["kind"] == "확정").sum()), int((cal["kind"] == "추정").sum()))
        status.update(tickers_planned=len(tickers), tickers_failed=failed, with_consensus=n_cns,
                      dates_confirmed=int((cal["kind"] == "확정").sum()), dates_estimated=int((cal["kind"] == "추정").sum()),
                      success=True)
    except Exception as e:
        status["problems"].append(dart.redact(f"{type(e).__name__}: {e}"))
        log.exception("실적 프리뷰 수집 중단")
    finally:
        status["finished_at"] = now_kst().isoformat(timespec="seconds")
        STATUS.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if status["success"] else 1


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description="실적 프리뷰(분기 컨센서스·서프라이즈·애널리스트·발표 예정일) 수집").parse_args(argv)
    load_config()
    return run()


if __name__ == "__main__":
    sys.exit(main())
