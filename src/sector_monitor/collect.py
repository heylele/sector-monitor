"""1단계 수집 실행: python -m sector_monitor.collect

순서: 업종 구성종목 갱신 → 데이터 출처 점검 → 종목별 증분 수집 → 저장 → 상태 파일 기록
종료 코드: 0 = 성공(일부 종목 경고 포함), 1 = 시장 전체 수준 실패(자동 실행이 실패로 끝나 알림 메일이 가도록)
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta

import pandas as pd

from . import storage, universe
from .settings import DATA_DIR, kr_last_closed_day, load_config, now_kst, setup_logging, today_kst
from .sources import kr_prices

PRICES_KR = DATA_DIR / "prices_kr.parquet"
STATUS_KR = DATA_DIR / "status_kr.json"
STOP_AFTER_FAILS = 3  # 연속 실패가 이만큼이면 인터넷 연결을 확인하고, 끊겼으면 멈춘다


def plan_ranges(needed_until: dict[str, date], prices: pd.DataFrame, backfill_start: date, end: date,
                refill_mktcap: bool) -> dict[str, date]:
    """종목별 수집 시작일. 저장된 마지막 날 다음 날부터, 처음 보는 종목은 백필 시작일부터.
    needed_until: 종목별로 데이터가 필요한 마지막 날(과거 분기에만 편입된 종목은 편입 종료일).
    refill_mktcap=True면 시총을 못 받아 근사값으로 받은 날부터 다시 받는다."""
    last = storage.last_dates(prices)
    first_missing_cap = {}
    if refill_mktcap and not prices.empty:
        na = prices[prices["source"].str.endswith("(근사)")]
        first_missing_cap = na.groupby("ticker")["date"].min().to_dict()
    plan = {}
    for t, until in needed_until.items():
        s = (last[t].date() + timedelta(days=1)) if t in last else backfill_start
        if t in last and s > until:
            s = end + timedelta(days=1)  # 편입 기간 데이터는 이미 다 있음
        if t in first_missing_cap:
            s = min(s, first_missing_cap[t].date())
        if s <= end:
            plan[t] = s
    return plan


def drop_unclosed(prices: pd.DataFrame, end: date, log) -> pd.DataFrame:
    """마감 전에 저장된 장중 데이터(end 이후 날짜)를 지운다. 다음 실행 때 확정값으로 다시 받는다."""
    if prices.empty or not (prices["date"] > pd.Timestamp(end)).any():
        return prices
    bad = prices["date"] > pd.Timestamp(end)
    log.warning("마감 전 저장된 장중 데이터 %d행(%s 이후)을 지웁니다", int(bad.sum()), end)
    kept = prices[~bad].reset_index(drop=True)
    kept.to_parquet(PRICES_KR, index=False)
    return kept


def run_kr(cfg: dict) -> int:
    log = setup_logging("collect_kr")
    today = today_kst()
    backfill_start = today.replace(year=today.year - cfg["settings"]["backfill_years"])
    status = {"market": "kr", "started_at": now_kst().isoformat(timespec="seconds"),
              "success": False, "problems": [], "ticker_warnings": []}
    try:
        if not kr_prices.internet_ok():
            raise ConnectionError("인터넷에 연결되어 있지 않습니다. 연결 후 다시 실행하면 이어서 받습니다.")
        cons = universe.build_kr(cfg, today)
        periods = universe.membership_periods(cons, today)
        needed_until = {t: d.date() for t, d in periods.groupby("ticker")["end"].max().items()}
        log.info("구성종목: 업종 %d개, 고유 종목 %d개", cons["sector"].nunique(), len(needed_until))
        # 우선주: PER·시총을 회사 전체 기준으로 계산하려고 함께 받는다(README 결정 20). 지수 계산에는 안 씀
        names = cons.sort_values("rebalance_date").drop_duplicates("ticker", keep="last").set_index("ticker")["name"]
        prefs = universe.update_preferred(names.to_dict(), kr_prices.listing)
        for _, r in prefs.iterrows():
            if r["ticker"] in needed_until:
                needed_until[r["pref"]] = needed_until[r["ticker"]]
        log.info("우선주 %d종목 함께 수집", len(prefs))

        health = kr_prices.health_check(today)
        status["problems"] += health.problems
        for p in health.problems:
            log.warning("점검: %s", p)
        if health.price_source is None:
            raise RuntimeError("pykrx·FDR 모두 주가를 받지 못함 — 접속 차단 또는 사이트 변경 의심")

        end = kr_last_closed_day()
        prices = drop_unclosed(storage.read(PRICES_KR), end, log)
        plan = plan_ranges(needed_until, prices, backfill_start, end, refill_mktcap=health.cap_ok)
        log.info("수집 대상 %d종목 (주가 소스 %s, 시총 %s)", len(plan), health.price_source,
                 "가능" if health.cap_ok else "불가")

        have_data = set(storage.last_dates(prices))
        failed, streak = [], 0
        for i, (t, s) in enumerate(plan.items(), 1):
            ok = True
            try:
                df, warns = kr_prices.fetch_ticker(t, s, end, health)
                # 한 종목 받을 때마다 저장: 도중에 끊겨도 받은 만큼은 남고, 다음 실행이 이어서 받는다
                storage.upsert(PRICES_KR, df, ["date", "ticker"])
                status["ticker_warnings"] += warns
                for w in warns:
                    log.warning(w)
                ok = not any("시총 실패" in w for w in warns)
            except Exception as e:
                if t in have_data and kr_prices.classify(e) == "데이터없음":
                    # 이미 데이터가 있는 종목이 빈 응답 → 새 거래일이 아직 없음(장 시작 전·휴장일). 실패 아님
                    log.info("%s 새 데이터 없음 (%s 이후)", t, s)
                    continue
                ok = False
                failed.append(t)
                msg = f"{t} 수집 실패({kr_prices.classify(e)}): {e}"
                status["ticker_warnings"].append(msg)
                log.error(msg)
            streak = 0 if ok else streak + 1
            if streak >= STOP_AFTER_FAILS and not kr_prices.internet_ok():
                raise ConnectionError(
                    f"인터넷 연결이 끊겨 {i}/{len(plan)}번째 종목에서 멈춤. "
                    "연결 후 다시 실행하면 이어서 받습니다.")
            if i % 20 == 0:
                log.info("진행 %d/%d", i, len(plan))

        status["tickers_planned"], status["tickers_failed"] = len(plan), failed
        if plan and len(failed) == len(plan):
            raise RuntimeError("모든 종목 수집 실패")
        status["success"] = health.cap_ok  # 시총을 못 받은 실행은 실패로 본다(README 결정 8)
        if not health.cap_ok:
            log.error("시가총액을 받지 못했습니다. 주가는 저장했지만 실행은 실패로 처리합니다.")
    except Exception as e:
        status["problems"].append(f"{type(e).__name__}: {e}")
        log.exception("수집 중단")
    finally:
        status["finished_at"] = now_kst().isoformat(timespec="seconds")
        all_prices = storage.read(PRICES_KR)
        if not all_prices.empty:
            status["data_last_date"] = str(all_prices["date"].max().date())
        STATUS_KR.parent.mkdir(exist_ok=True)
        STATUS_KR.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("완료: 성공=%s, 실패 종목=%s", status["success"], status.get("tickers_failed"))
    return 0 if status["success"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="업종 모니터 주가 수집")
    ap.add_argument("--market", choices=["kr"], default="kr")  # 국내 전용(2026-12-03 결정), 기존 명령 호환용
    args = ap.parse_args(argv)
    cfg = load_config()
    if not cfg.get(args.market, {}).get("enabled"):
        print(f"{args.market} 시장은 config/sectors.yaml 에서 꺼져 있습니다(enabled: false).")
        return 0
    return run_kr(cfg)


if __name__ == "__main__":
    sys.exit(main())
