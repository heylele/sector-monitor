"""2단계 실적 수집(한국, OpenDART): python -m sector_monitor.earnings

  - 보고서 단위 원본을 data/earnings_raw_kr.parquet 에 쌓는다(이미 받은 보고서는 다시 받지 않음).
    없다고 확인된 보고서도 기록해 두고, 공시 기한 안쪽(분기말 후 150일 이내)인 것만 다음 실행 때 다시 확인한다.
  - 분기 단독 값으로 바꿔 data/earnings_kr.parquet 에 저장한다.
    1분기 = 1분기 보고서, 2·3분기 = 반기·3분기 보고서의 3개월 값(없으면 누적 차이),
    4분기 = 사업보고서 연간 − 3분기 누적.

결산월이 12월이 아닌 기업은 분기 종료일에 가장 가까운 달력 분기(quarter 열)에 배정한다.
확인용 표: python -m sector_monitor.earnings --show 005930 000660
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta

import pandas as pd

from . import storage
from .settings import DATA_DIR, load_config, now_kst, setup_logging, today_kst
from .sources import dart

RAW_KR = DATA_DIR / "earnings_raw_kr.parquet"
CORP_KR = DATA_DIR / "dart_corp_kr.parquet"
EARN = {"kr": DATA_DIR / "earnings_kr.parquet"}
STATUS = {"kr": DATA_DIR / "status_earnings_kr.json"}
RAW_KEYS = ["ticker", "bsns_year", "reprt_code"]
EARN_KEYS = ["ticker", "period_end"]
METRICS = ["revenue", "op_income", "net_income"]

FILING_WAIT_DAYS = 20     # 분기말 후 이 기간이 지나야 보고서를 찾기 시작
FILED_LOOKBACK_DAYS = 7    # 공시 후 재무 데이터가 API에 늦게 올라오는 경우를 대비해 지난 실행 7일 전부터 정기공시를 본다
FILING_WINDOW_DAYS = 150  # 분기말 후 이 기간 안에 '없음'이면 다음 실행 때 다시 확인(그 뒤는 영구히 없음으로 봄)
STOP_AFTER_FAILS = 5      # 연속으로 오류가 나면(데이터 없음 제외) 접속 문제로 보고 멈춘다
FUND_YEARS = 6            # 스크리닝용 재무상태표·현금흐름: 최근 이 기간의 사업보고서 + 작년·올해 분기 보고서(README 결정 30)
FUND_PATH = DATA_DIR / "fundamentals_kr.parquet"


# ---------------------------------------------------------------- 공통

def nearest_quarter(d: pd.Timestamp) -> str:
    """분기 종료일에 가장 가까운 달력 분기말의 분기 이름(예: 2026-01-25 종료 분기 → '2025Q4')."""
    d = pd.Timestamp(d)
    p = d.to_period("Q")
    cur_end = p.end_time.normalize()
    prev_end = (p - 1).end_time.normalize()
    return str(p if (cur_end - d) <= (d - prev_end) else p - 1)


def months_end(year: int, month: int) -> pd.Timestamp:
    return pd.Timestamp(year=year, month=month, day=1) + pd.offsets.MonthEnd(0)


def fiscal_period_end(bsns_year: int, reprt_code: str, acc_mt: int = 12) -> pd.Timestamp:
    """사업연도(bsns_year)와 보고서 종류로 기간 종료일. 결산월 acc_mt 기준(사업연도 = 결산일이 속한 해로 가정)."""
    fy_end = months_end(bsns_year, acc_mt)
    back = {"Q1": 9, "H1": 6, "9M": 3, "FY": 0}[dart.REPORTS[reprt_code]]
    return (fy_end - pd.DateOffset(months=back)) + pd.offsets.MonthEnd(0)


def earnings_start_year(cfg: dict, today: date) -> int:
    """실적 수집 첫해. 10년치 + 전년 대비 계산용 1년(OpenDART 제공 첫해 2015 이후)."""
    years = cfg["settings"].get("earnings_years", 10)
    return max(dart.MIN_YEAR, today.year - years - 1)


def write_status(market: str, status: dict) -> None:
    status["finished_at"] = now_kst().isoformat(timespec="seconds")
    text = json.dumps(status, ensure_ascii=False, indent=2, default=str)
    STATUS[market].write_text(dart.redact(text), encoding="utf-8")  # 상태 파일은 저장소에 올라가므로 키를 가림


class _RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = dart.redact(record.getMessage()), None
        if record.exc_info:
            record.exc_text = dart.redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def kr_corp_table(tickers: list[str], log) -> pd.DataFrame:
    """종목코드 → DART 고유번호·결산월. data/dart_corp_kr.parquet 에 캐시하고 새 종목만 조회."""
    have = storage.read(CORP_KR)
    missing = [t for t in tickers if have.empty or t not in set(have["ticker"])]
    if not missing:
        return have
    cc = dart.corp_codes()
    cc = cc[cc["stock_code"] != ""].drop_duplicates("stock_code", keep="last")
    rows = []
    for t in missing:
        hit = cc[cc["stock_code"] == t]
        if hit.empty:
            log.warning("%s: DART 고유번호를 찾지 못함", t)
            continue
        code = hit["corp_code"].iloc[0]
        info = dart.company(code)
        rows.append({"ticker": t, "corp_code": code, "corp_name": hit["corp_name"].iloc[0],
                     "acc_mt": int(info.get("acc_mt") or 12)})
    return storage.upsert(CORP_KR, pd.DataFrame(rows), ["ticker"]) if rows else have


def kr_needed_years(cons: pd.DataFrame, start_year: int, today: date) -> dict[str, tuple[int, int]]:
    """종목별 실적이 필요한 사업연도 범위.
    가장 오래된 구성에 있던 종목은 실적 첫해부터(그 이전 분기 업종 합산에 그 구성을 쓰므로),
    나중에 편입된 종목은 편입 전년부터(전년 대비 계산용). 편입이 끝난 종목은 끝난 해까지."""
    first_rb = cons["rebalance_date"].min()
    out = {}
    for t, g in cons.groupby("ticker"):
        s = start_year if (g["rebalance_date"] == first_rb).any() else max(start_year, g["effective_from"].min().year - 1)
        last_rb = g["rebalance_date"].max()
        e = today.year if last_rb == cons["rebalance_date"].max() else (last_rb + pd.DateOffset(months=3)).year
        out[t] = (s, e)
    return out


def kr_plan(needed: dict[str, tuple[int, int]], corp: pd.DataFrame, raw: pd.DataFrame,
            today: date, filed: set[str] | None = None, fund_tickers: set[str] | None = None) -> list[tuple[str, int, str]]:
    """받아야 할 (종목, 사업연도, 보고서코드) 목록.
    filed: 최근 정기공시를 낸 회사 고유번호. 주어지면, 전에 '아직 없음'이었던 보고서는 그 회사만 다시 확인한다
    (SPEC 4단계: 신규 공시가 있는 종목만 갱신). 처음 받는 보고서는 filed 와 상관없이 받는다.
    fund_tickers: 재무상태표 항목 없이 받아 둔 보고서를 다시 받을 종목(지금 구성종목). None 이면 다시 받지 않는다."""
    code_of = dict(zip(corp["ticker"], corp["corp_code"])) if "corp_code" in corp else {}
    acc = dict(zip(corp["ticker"], corp["acc_mt"]))
    done = {}
    if not raw.empty:
        fund = raw["fund_ok"] if "fund_ok" in raw else pd.Series(False, index=raw.index)
        done = {(r.ticker, int(r.bsns_year), r.reprt_code): (r.status, r.checked_at, f is True)
                for r, f in zip(raw.itertuples(), fund)}
    today_ts = pd.Timestamp(today)
    plan = []
    for t, (s, e) in sorted(needed.items()):
        if t not in acc:
            continue
        for y in range(s, e + 1):
            for code in dart.REPORTS:
                pe = fiscal_period_end(y, code, acc[t])
                if pe + pd.Timedelta(FILING_WAIT_DAYS, "D") > today_ts:
                    continue
                prev = done.get((t, y, code))
                if prev:
                    st, checked, has_fund = prev
                    if st == "ok":
                        if (not has_fund and fund_tickers is not None and t in fund_tickers
                                and needs_fundamentals(y, code, today)):
                            plan.append((t, y, code))   # 재무상태표 항목이 생기기 전에 받은 보고서: 한 번만 다시 받음
                        continue
                    recent = pe + pd.Timedelta(FILING_WINDOW_DAYS, "D") > today_ts
                    if not recent or pd.Timestamp(checked).normalize() >= today_ts:
                        continue
                    if filed is not None and code_of.get(t) not in filed:
                        continue  # 그동안 새 정기공시를 내지 않았으면 다시 확인할 필요 없음
                plan.append((t, y, code))
    return plan


def needs_fundamentals(year: int, reprt_code: str, today: date) -> bool:
    """스크리닝에 쓰는 보고서인지: 최근 FUND_YEARS 년 사업보고서, 작년·올해 분기·반기 보고서."""
    return year >= today.year - FUND_YEARS if reprt_code == "11011" else year >= today.year - 1


def kr_fundamentals(raw: pd.DataFrame, corp: pd.DataFrame) -> pd.DataFrame:
    """보고서 원본 → 재무상태표·현금흐름 표(실적 파일과 겹치는 매출·이익은 넣지 않음)."""
    if raw.empty or "fund_ok" not in raw:
        return pd.DataFrame()
    ok = raw[(raw["status"] == "ok") & (raw["fund_ok"] == True)].copy()  # noqa: E712
    if ok.empty:
        return pd.DataFrame()
    acc = dict(zip(corp["ticker"], corp["acc_mt"]))
    ok["period"] = ok["reprt_code"].map(dart.REPORTS)
    ok["period_end"] = [fiscal_period_end(int(y), c, acc.get(t, 12)) for t, y, c in
                        zip(ok["ticker"], ok["bsns_year"], ok["reprt_code"])]
    cols = ["ticker", "bsns_year", "reprt_code", "period", "period_end", "filed", "fs_div", *dart.FUND_COLS]
    return ok[cols].sort_values(["ticker", "period_end"]).reset_index(drop=True)


def kr_quarterly(raw: pd.DataFrame, corp: pd.DataFrame) -> pd.DataFrame:
    """보고서 원본 → 분기 단독 값."""
    ok = raw[raw["status"] == "ok"]
    if ok.empty:
        return pd.DataFrame()
    acc = dict(zip(corp["ticker"], corp["acc_mt"]))
    rows = []
    for (t, y), g in ok.groupby(["ticker", "bsns_year"]):
        rep = {dart.REPORTS[r["reprt_code"]]: r for _, r in g.iterrows()}
        for qn, period in enumerate(["Q1", "H1", "9M", "FY"], 1):
            cur = rep.get(period)
            if cur is None:
                continue
            prev = rep.get({"H1": "Q1", "9M": "H1", "FY": "9M"}.get(period, ""), None)
            row = {"ticker": t, "period_end": fiscal_period_end(int(y), cur["reprt_code"], acc.get(t, 12)),
                   "fiscal_year": int(y), "fiscal_q": qn, "filed": cur["filed"], "fs_div": cur["fs_div"],
                   "currency": cur["currency"], "op_proxy": False, "source": "DART"}
            for m in METRICS:
                if period == "Q1":
                    v = cur[f"cum_{m}"]
                elif period in ("H1", "9M"):
                    v = cur[f"q3m_{m}"]
                    if pd.isna(v) and prev is not None and prev["fs_div"] == cur["fs_div"]:
                        v = cur[f"cum_{m}"] - prev[f"cum_{m}"]
                else:  # 4분기 = 연간 − 3분기 누적 (연결/별도가 같을 때만)
                    v = (cur[f"cum_{m}"] - prev[f"cum_{m}"]
                         if prev is not None and prev["fs_div"] == cur["fs_div"] else float("nan"))
                row[m] = v
            rows.append(row)
    out = pd.DataFrame(rows)
    out["quarter"] = out["period_end"].map(nearest_quarter)
    return out.sort_values(EARN_KEYS).reset_index(drop=True)


def recent_filers(today: date, log) -> set[str] | None:
    """지난 성공 실행 7일 전부터 오늘까지 정기공시를 낸 회사들. 기록이 없거나 조회가 실패하면 None(→ 전부 확인)."""
    path = DATA_DIR / "status_earnings_kr.json"
    try:
        st = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not st.get("success") or not st.get("started_at"):
            return None
        since = datetime.fromisoformat(st["started_at"]).date() - timedelta(days=FILED_LOOKBACK_DAYS)
        since = max(since, today - timedelta(days=85))  # 회사 지정 없는 조회는 3개월 이내만 가능
        filed = dart.periodic_filers(since.strftime("%Y%m%d"), today.strftime("%Y%m%d"))
        log.info("%s 이후 정기공시 낸 회사 %d곳만 '아직 없음' 보고서를 다시 확인", since, len(filed))
        return filed
    except dart.LimitReached:
        raise
    except Exception as e:  # 목록 조회가 안 되면 예전 방식(전부 확인)으로
        log.warning("정기공시 목록 조회 실패, 전체 확인으로 진행: %s", dart.redact(e))
        return None


def run_kr(cfg: dict, tickers: list[str] | None = None) -> int:
    log = setup_logging("earnings_kr")
    for h in logging.getLogger().handlers:
        h.addFilter(_RedactFilter())
    today = today_kst()
    status = {"market": "kr", "started_at": now_kst().isoformat(timespec="seconds"),
              "success": False, "problems": [], "ticker_warnings": []}
    try:
        dart.api_key()
        cons = storage.read(DATA_DIR / "constituents_kr.parquet")
        if cons.empty:
            raise RuntimeError("업종 구성종목이 없습니다. 먼저 python -m sector_monitor.collect --market kr 을 실행하세요.")
        start_year = earnings_start_year(cfg, today)
        needed = kr_needed_years(cons, start_year, today)
        if tickers:
            needed = {t: needed.get(t, (start_year, today.year)) for t in tickers}
        corp = kr_corp_table(sorted(needed), log)
        odd = corp[corp["acc_mt"] != 12]
        for r in odd.itertuples():
            status["ticker_warnings"].append(f"{r.ticker} {r.corp_name}: 결산월 {r.acc_mt}월(분기 배정 확인 필요)")
        raw = storage.read(RAW_KR)
        filed = recent_filers(today, log)
        current = set(cons[cons["rebalance_date"] == cons["rebalance_date"].max()]["ticker"])
        plan = kr_plan(needed, corp, raw, today, filed, fund_tickers=current)
        codes = dict(zip(corp["ticker"], corp["corp_code"]))
        log.info("실적 대상 %d종목, 받을 보고서 %d건 (%d년~)", len(needed), len(plan), start_year)

        batch, fails, got, now = [], 0, 0, now_kst().replace(tzinfo=None)
        for i, (t, y, code) in enumerate(plan, 1):
            try:
                rep = dart.fetch_report(codes[t], y, code)
                fails = 0
            except dart.LimitReached:
                status["problems"].append("OpenDART 하루 호출 한도 초과 — 받은 만큼 저장했고, 내일 실행하면 이어서 받습니다")
                log.error(status["problems"][-1])
                break
            except Exception as e:
                fails += 1
                msg = dart.redact(f"{t} {y} {dart.REPORTS[code]} 실패: {type(e).__name__}: {e}")
                status["ticker_warnings"].append(msg)
                log.error(msg)
                if isinstance(e, dart.DartError) and e.status in ("010", "011", "012", "키없음"):
                    raise  # 인증키·IP 문제는 전체 실패
                if fails >= STOP_AFTER_FAILS:
                    raise ConnectionError(f"{fails}건 연속 실패 — 접속 문제로 보고 멈춤(다음 실행 때 이어 받음)")
                continue
            row = {"ticker": t, "bsns_year": y, "reprt_code": code, "checked_at": now,
                   "status": "ok" if rep else "nodata"}
            if rep:
                row.update(rep)
                got += 1
            batch.append(row)
            if len(batch) >= 40 or i == len(plan):
                storage.upsert(RAW_KR, pd.DataFrame(batch), RAW_KEYS)
                batch = []
            if i % 200 == 0:
                log.info("진행 %d/%d (받음 %d)", i, len(plan), got)
        if batch:
            storage.upsert(RAW_KR, pd.DataFrame(batch), RAW_KEYS)

        raw = storage.read(RAW_KR)
        q = kr_quarterly(raw, storage.read(CORP_KR))
        if not q.empty:
            q.to_parquet(EARN["kr"], index=False)
        f = kr_fundamentals(raw, storage.read(CORP_KR))
        if not f.empty:
            f.to_parquet(FUND_PATH, index=False)
        status["reports_planned"], status["reports_received"] = len(plan), got
        no_data = sorted(set(needed) - set(q["ticker"] if not q.empty else []))
        if no_data:
            status["ticker_warnings"].append(f"실적이 하나도 없는 종목: {', '.join(no_data)}")
        status["success"] = not status["problems"]
    except Exception as e:
        status["problems"].append(f"{type(e).__name__}: {e}")
        log.exception("실적 수집 중단")
    finally:
        write_status("kr", status)
    log.info("완료: 성공=%s", status["success"])
    return 0 if status["success"] else 1


# ---------------------------------------------------------------- 확인용 표

def show(tickers: list[str], n: int = 8) -> str:
    parts = []
    for t in tickers:
        df = storage.read(EARN["kr"])
        g = df[df["ticker"] == t].sort_values("period_end").tail(n) if not df.empty else df
        if g.empty:
            parts.append(f"{t}: 저장된 실적 없음")
            continue
        unit, div = "억원", 1e8
        tbl = pd.DataFrame({
            "분기": g["quarter"], "기간종료": g["period_end"].dt.date,
            "회계": [f"FY{y} Q{q}" for y, q in zip(g["fiscal_year"], g["fiscal_q"])],
            f"매출({unit})": (g["revenue"] / div).round(0),
            f"영업이익({unit})": (g["op_income"] / div).round(0),
            "공시일": g["filed"].dt.date,
            "구분": g["fs_div"],
        })
        parts.append(f"[{t}]\n{tbl.to_string(index=False)}")
    return "\n\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="업종 모니터 실적 수집")
    ap.add_argument("--tickers", nargs="+", help="이 종목만 수집(확인용)")
    ap.add_argument("--show", nargs="+", metavar="TICKER", help="저장된 최근 8개 분기 표 출력")
    args = ap.parse_args(argv)
    if args.show:
        print(show(args.show))
        return 0
    return run_kr(load_config(), args.tickers)


if __name__ == "__main__":
    sys.exit(main())
