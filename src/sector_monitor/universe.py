"""업종 구성종목(분기 재구성) 계산.

- classification 업종: 분기말 WICS 구성종목에서 유동시총 상위 top_n (+include, -exclude)
- list 업종: 설정 파일의 종목 그대로
WICS 원본은 data/wics_kr.parquet 에 분기별로 쌓고(이미 받은 분기는 다시 받지 않음),
편입 종목은 실행할 때마다 설정 파일 기준으로 data/constituents_kr.parquet 에 다시 계산한다.
각 분기말 구성은 다음 날(effective_from)부터 다음 분기말까지 적용한다.
"""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta

import pandas as pd

from . import storage
from .settings import DATA_DIR
from .sources import wics

PATH = DATA_DIR / "constituents_kr.parquet"
RAW_PATH = DATA_DIR / "wics_kr.parquet"
PREF_PATH = DATA_DIR / "preferred_kr.parquet"
PREF_SUFFIX = re.compile(r"^\d?우[A-Z]?(\(전환\))?$")  # 우, 우B, 2우B, 3우B, 우(전환)
KEYS = ["rebalance_date", "sector", "ticker"]
log = logging.getLogger(__name__)


def quarter_ends(start: date, today: date) -> list[date]:
    """start 직전 분기말부터 today 이전의 마지막 분기말까지."""
    def qend(y: int, q: int) -> date:
        return (date(y + (q == 4), (3 * q) % 12 + 1, 1)) - timedelta(days=1)

    y, q = start.year, (start.month - 1) // 3  # 직전 분기
    if q == 0:
        y, q = y - 1, 4
    out = []
    while True:
        d = qend(y, q)
        if d >= today:
            break
        out.append(d)
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)
    return out


def select_members(sec: dict, components: pd.DataFrame, default_top_n: int) -> pd.DataFrame:
    """분류 구성종목에서 편입 종목을 고른다. 열: ticker, name, float_mktcap, rank."""
    exclude = set(sec.get("exclude") or {})
    top_n = sec.get("top_n", default_top_n)
    c = components[~components["ticker"].isin(exclude)]
    c = c.drop_duplicates("ticker").sort_values("float_mktcap", ascending=False).head(top_n).copy()
    c["rank"] = range(1, len(c) + 1)
    extra = [(t, n) for t, n in (sec.get("include") or {}).items() if t not in set(c["ticker"])]
    if extra:
        c = pd.concat([c, pd.DataFrame({"ticker": [t for t, _ in extra], "name": [n for _, n in extra],
                                        "float_mktcap": float("nan"), "rank": pd.NA})],
                      ignore_index=True)
    return c[["ticker", "name", "float_mktcap", "rank"]]


def update_wics_raw(cfg: dict, today: date) -> pd.DataFrame:
    """분기말 WICS 원본 구성종목을 받아 data/wics_kr.parquet 에 쌓는다(이미 받은 분기는 건너뜀)."""
    start = today.replace(year=today.year - cfg["settings"]["backfill_years"])
    codes = sorted({c for s in cfg["kr"]["sectors"].values() for c in (s.get("wics") or [])})
    raw = storage.read(RAW_PATH)
    have = set(zip(raw["rebalance_date"].dt.date, raw["code"])) if not raw.empty else set()
    rows = []
    for qd in quarter_ends(start, today):
        for code in codes:
            if (qd, code) in have:
                continue
            try:
                d, df = wics.fetch_on_or_before(code, qd)
            except Exception as e:  # 한 분기 실패가 전체를 멈추지 않게, 다음 실행 때 재시도
                log.error("WICS %s %s 수집 실패: %s: %s", code, qd, type(e).__name__, e)
                continue
            if d is None:
                continue
            df = df.assign(rebalance_date=pd.Timestamp(qd), code=code, source_date=pd.Timestamp(d))
            rows.append(df)
            log.info("WICS %s %s: %d종목 (기준일 %s)", code, qd, len(df), d)
    new = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()
    return storage.upsert(RAW_PATH, new, ["rebalance_date", "code", "ticker"]) if rows else raw


def build_kr(cfg: dict, today: date) -> pd.DataFrame:
    """설정 파일 기준으로 전 분기 구성종목을 다시 계산해 저장한다.
    (설정을 고치면 과거 분기에도 바로 반영되도록 매번 새로 계산; WICS 원본만 쌓아 둔다)"""
    settings = cfg["settings"]
    start = today.replace(year=today.year - settings["backfill_years"])
    raw = update_wics_raw(cfg, today)
    rows = []
    for qd in quarter_ends(start, today):
        ts = pd.Timestamp(qd)
        for name, sec in cfg["kr"]["sectors"].items():
            if sec["method"] == "list":
                m = pd.DataFrame({"ticker": list(sec["tickers"]), "name": list(sec["tickers"].values()),
                                  "float_mktcap": float("nan"), "rank": pd.NA})
                src_date = ts
            else:
                part = raw[(raw["rebalance_date"] == ts) & raw["code"].isin(sec["wics"])] if not raw.empty else raw
                if part.empty:
                    log.warning("%s %s: WICS 원본이 없어 이 분기 구성을 건너뜀", name, qd)
                    continue
                m = select_members(sec, part, settings["default_top_n"])
                src_date = part["source_date"].max()
            m = m.assign(rebalance_date=ts, source_date=src_date,
                         effective_from=ts + pd.Timedelta(1, "D"), sector=name, method=sec["method"])
            rows.append(m)
    out = pd.concat(rows, ignore_index=True)
    out["rank"] = out["rank"].astype("Int64")
    out = out.sort_values(KEYS).reset_index(drop=True)
    PATH.parent.mkdir(parents=True, exist_ok=True)
    out.to_parquet(PATH, index=False)
    return out


def membership_periods(constituents: pd.DataFrame, today: date) -> pd.DataFrame:
    """업종·종목별 편입 기간(effective_from ~ effective_to). 열: sector, ticker, start, end."""
    c = constituents.sort_values("rebalance_date")
    dates = sorted(pd.DatetimeIndex(c["effective_from"].unique()))
    nxt = {d: (dates[i + 1] - pd.Timedelta(1, "D")) if i + 1 < len(dates) else pd.Timestamp(today)
           for i, d in enumerate(dates)}
    c = c.assign(start=c["effective_from"], end=c["effective_from"].map(nxt))
    return c[["sector", "ticker", "name", "start", "end"]]


# ---------------------------------------------------------------- 우선주

def find_preferred(commons: dict[str, str], listing: pd.DataFrame) -> pd.DataFrame:
    """보통주(코드→이름)마다 같은 회사의 우선주를 찾는다.
    규칙: 코드 앞 5자리가 같고, 이름이 '보통주 이름 + 우/우B/2우B…' 인 종목. 열: ticker(보통주), pref, pref_name."""
    rows = []
    by_prefix = listing.groupby(listing["ticker"].str[:5])
    for t, name in commons.items():
        if t[:5] not in by_prefix.groups:
            continue
        for _, r in by_prefix.get_group(t[:5]).iterrows():
            if r["ticker"] == t or not r["name"].startswith(name):
                continue
            if PREF_SUFFIX.match(r["name"][len(name):]):
                rows.append({"ticker": t, "pref": r["ticker"], "pref_name": r["name"]})
    return pd.DataFrame(rows, columns=["ticker", "pref", "pref_name"])


def update_preferred(commons: dict[str, str], listing_fn) -> pd.DataFrame:
    """우선주 목록을 갱신해 저장한다. 실패하면 저장된 목록을 그대로 쓴다(전체 실행은 계속)."""
    old = storage.read(PREF_PATH)
    try:
        found = find_preferred(commons, listing_fn())
    except Exception as e:
        log.warning("우선주 목록 갱신 실패, 저장된 목록 사용: %s", e)
        return old
    # 예전에 찾은 우선주는 상장폐지돼도 남겨 둔다(과거 시총 계산용)
    merged = pd.concat([old, found], ignore_index=True).drop_duplicates("pref", keep="last") if not old.empty else found
    merged = merged[merged["ticker"].isin(commons) | merged["pref"].isin(old.get("pref", []))]
    merged = merged.sort_values(["ticker", "pref"]).reset_index(drop=True)
    merged.to_parquet(PREF_PATH, index=False)
    return merged
