"""경로, 비밀값(.env), 업종 설정(config/sectors.yaml) 읽기."""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"
LOG_DIR = ROOT / "logs"
CONFIG_PATH = ROOT / "config" / "sectors.yaml"
KST = ZoneInfo("Asia/Seoul")

# pykrx는 KRX_ID/KRX_PW를 환경변수에서 읽으므로, pykrx보다 먼저 .env를 불러온다.
# GitHub Actions에서는 .env가 없고 Secrets가 환경변수로 들어온다.
load_dotenv(ROOT / ".env", override=False)


def today_kst() -> date:
    return datetime.now(KST).date()


def now_kst() -> datetime:
    return datetime.now(KST)


KR_CLOSE_CUTOFF_HOUR = 16  # 장 마감(15:30) 후 확정 데이터가 나오는 시각. 이전에 실행하면 어제까지만 받는다


def kr_last_closed_day(now: datetime | None = None) -> date:
    """확정된 데이터가 있는 마지막 날. 오후 4시 전이면 어제(장중 가격이 종가로 저장되는 것 방지)."""
    now = now or now_kst()
    return now.date() if now.hour >= KR_CLOSE_CUTOFF_HOUR else now.date() - timedelta(days=1)


def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    validate_config(cfg)
    return cfg


def validate_config(cfg: dict) -> None:
    """설정 오류를 실행 초기에 알기 쉬운 한국어 메시지로 알려준다."""
    for market in ("kr",):
        for name, sec in (cfg.get(market, {}).get("sectors") or {}).items():
            method = sec.get("method")
            if method not in ("classification", "list"):
                raise ValueError(f"[{market}/{name}] method는 classification 또는 list 여야 합니다: {method}")
            if method == "classification" and not sec.get("wics"):
                raise ValueError(f"[{market}/{name}] classification 업종에는 wics 코드가 필요합니다")
            if method == "list" and not sec.get("tickers"):
                raise ValueError(f"[{market}/{name}] list 업종에는 tickers 가 필요합니다")
            if market == "kr":
                for key in ("tickers", "include", "exclude", "reference"):
                    for code in (sec.get(key) or {}):
                        if not (isinstance(code, str) and len(code) == 6):
                            raise ValueError(
                                f"[kr/{name}] {key}의 종목코드 {code!r}는 따옴표로 감싼 6자리여야 합니다"
                            )


def setup_logging(name: str) -> logging.Logger:
    LOG_DIR.mkdir(exist_ok=True)
    logfile = LOG_DIR / f"{name}_{today_kst():%Y%m%d}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(logfile, encoding="utf-8"), logging.StreamHandler()],
        force=True,
    )
    return logging.getLogger(name)


def has_krx_login() -> bool:
    return bool(os.getenv("KRX_ID") and os.getenv("KRX_PW"))
