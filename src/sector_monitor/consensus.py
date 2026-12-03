"""컨센서스(증권사 추정치) 수집: python -m sector_monitor.consensus

지금 업종 구성종목의 올해 예상 EPS·순이익, 다음 분기 예상 순이익을 네이버 증권에서 받아
data/consensus_kr.parquet 에 '받은 날(asof)'별로 쌓는다(추정치가 어떻게 바뀌는지 나중에 볼 수 있게).
같은 날 다시 실행하면 그날 값을 덮어쓴다. 일부 종목 실패는 경고로만 남긴다.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import pandas as pd

from . import storage, universe
from .settings import DATA_DIR, load_config, now_kst, setup_logging, today_kst
from .sources import naver_consensus

PATH = DATA_DIR / "consensus_kr.parquet"
STATUS = DATA_DIR / "status_consensus_kr.json"
SLEEP = 0.3  # 요청 간격(사이트 부담 줄이기)


def current_tickers(cons: pd.DataFrame) -> list[str]:
    latest = cons[cons["rebalance_date"] == cons["rebalance_date"].max()]
    return sorted(set(latest["ticker"]))


def latest(path=PATH) -> pd.DataFrame:
    """종목별 가장 최근에 받은 컨센서스 한 행."""
    df = storage.read(path)
    if df.empty:
        return df
    return df.sort_values("asof").drop_duplicates("ticker", keep="last").reset_index(drop=True)


def run() -> int:
    log = setup_logging("consensus_kr")
    status = {"market": "kr", "started_at": now_kst().isoformat(timespec="seconds"), "success": False,
              "problems": [], "ticker_warnings": []}
    try:
        cons = storage.read(universe.PATH)
        if cons.empty:
            raise RuntimeError("구성종목 파일이 없습니다. 먼저 collect 를 실행하세요.")
        tickers = current_tickers(cons)
        asof = pd.Timestamp(today_kst())
        rows, failed = [], []
        for t in tickers:
            try:
                r = naver_consensus.fetch(t)
                rows.append({"asof": asof, "ticker": t, **r, "source": "naver"})
            except Exception as e:
                failed.append(t)
                status["ticker_warnings"].append(f"{t} 컨센서스 실패: {type(e).__name__}: {e}")
                log.warning("%s 컨센서스 실패: %s", t, e)
            time.sleep(SLEEP)
        if tickers and len(failed) == len(tickers):
            raise RuntimeError("모든 종목 컨센서스 수집 실패 — 접속 차단 또는 사이트 변경 의심")
        if rows:
            df = pd.DataFrame(rows)
            for c in ("fy", "prev_fy", "nq"):
                df[c] = df[c].astype("string")
            storage.upsert(PATH, df, ["asof", "ticker"])
        n_est = sum(1 for r in rows if pd.notna(r["eps_e"]))
        log.info("컨센서스: %d종목 중 %d종목 받음, 추정치 있는 종목 %d", len(tickers), len(rows), n_est)
        status.update(tickers_planned=len(tickers), tickers_failed=failed, with_estimates=n_est, success=True)
    except Exception as e:
        status["problems"].append(f"{type(e).__name__}: {e}")
        log.exception("컨센서스 수집 중단")
    finally:
        status["finished_at"] = now_kst().isoformat(timespec="seconds")
        STATUS.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if status["success"] else 1


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description="컨센서스(추정치) 수집").parse_args(argv)
    load_config()
    return run()


if __name__ == "__main__":
    sys.exit(main())
