"""업종 구성종목(분기 재구성) 계산.

- classification 업종: 분기말 WICS 구성종목에서 유동시총 상위 top_n (+include, -exclude)
- list 업종: 설정 파일의 종목 그대로
WICS 원본은 data/wics_kr.parquet 에 분기별로 쌓고(이미 받은 분기는 다시 받지 않음),
편입 종목은 실행할 때마다 설정 파일 기준으로 data/constituents_kr.parquet 에 다시 계산한다.
각 분기말 구성은 다음 날(effective_from)부터 다음 분기말까지 적용한다.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta

import pandas as pd

from . import storage
from .settings import DATA_DIR
from .sources import wics

PATH = DATA_DIR / "constituents_kr.parquet"
RAW_PATH = DATA_DIR / "wics_kr.parquet"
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
