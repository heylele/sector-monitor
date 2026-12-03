"""한국 주가·시총·거래대금 어댑터.

1순위 pykrx
  - 네이버 수정주가(adj_close_naver)·거래량: 로그인 없이 받음. 분할·병합은 반영되지만 종가에
    시간외 거래가 섞여 공식 종가와 하루 1~2% 어긋날 수 있음 → 수익률은 adjust.py에서 공식 종가 기준으로 계산
  - 원래 종가(close)·시가총액·거래대금·상장주식수: KRX 로그인(KRX_ID/KRX_PW) 필요
2순위 FinanceDataReader
  - 수정주가·거래량만 제공. 시총은 비워 두고 거래대금은 종가×거래량 근사(source='fdr')

pykrx는 오류가 나도 예외 대신 빈 표를 돌려주는 경우가 많아, 실행 초기에 점검(health_check)으로
'접속 차단 / 로그인 실패 / 형식 변경'을 먼저 가려내고, 종목 단위 빈 응답은 '데이터 없음'으로 본다.
"""
from __future__ import annotations

import contextlib
import io
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, timedelta

import pandas as pd
import requests

from ..settings import has_krx_login

log = logging.getLogger(__name__)
COLUMNS = ["date", "ticker", "close", "adj_close_naver", "mktcap", "volume", "value_traded", "shares", "source"]
PROBE_TICKER = "005930"  # 점검용(삼성전자)


class FetchError(Exception):
    """kind: 로그인 / 차단 / 형식변경 / 데이터없음 / 기타"""

    def __init__(self, kind: str, msg: str):
        super().__init__(f"[{kind}] {msg}")
        self.kind = kind


def classify(exc: BaseException) -> str:
    if isinstance(exc, FetchError):
        return exc.kind
    if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (401, 403, 429):
        return "차단"
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return "차단"
    if isinstance(exc, (KeyError, ValueError)):  # JSON 해석 실패·열 이름 변경 등
        return "형식변경"
    return "기타"


@contextlib.contextmanager
def _quiet():
    """pykrx가 화면에 찍는 메시지를 로그 파일로 돌린다."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        yield
    text = buf.getvalue().strip()
    if text:
        log.debug("pykrx 출력: %s", text.replace("\n", " | "))


CALL_TIMEOUT_SEC = 120  # pykrx·FDR은 응답 대기 제한이 없어 서버가 응답하지 않으면 무한정 멈춘다


def _call(fn, *args, timeout: float = CALL_TIMEOUT_SEC):
    """fn(*args)를 별도 스레드에서 실행하고 timeout 초가 지나면 포기한다.
    (멈춘 스레드는 daemon이라 프로그램 종료를 막지 않는다)"""
    box: dict = {}

    def run():
        try:
            box["value"] = fn(*args)
        except BaseException as e:  # noqa: BLE001 - 호출한 쪽으로 그대로 전달
            box["error"] = e

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        raise FetchError("차단", f"{getattr(fn, '__name__', fn)} {timeout:.0f}초 동안 응답 없음")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _ymd(d: date) -> str:
    return d.strftime("%Y%m%d")


# ---------- 개별 소스 ----------

def pykrx_adjusted(ticker: str, start: date, end: date) -> pd.DataFrame:
    from pykrx import stock
    with _quiet():
        df = stock.get_market_ohlcv_by_date(_ymd(start), _ymd(end), ticker, adjusted=True)
    if df is None or df.empty:
        raise FetchError("데이터없음", f"pykrx 수정주가 빈 응답 {ticker}")
    try:
        out = pd.DataFrame({"adj_close_naver": df["종가"].astype(float), "volume": df["거래량"].astype(float)})
    except KeyError as e:
        raise FetchError("형식변경", f"pykrx 수정주가 열 이름 변경: {list(df.columns)}") from e
    out.index = pd.to_datetime(out.index)
    return out


def pykrx_cap(ticker: str, start: date, end: date) -> pd.DataFrame:
    """원래 종가·시총·거래대금·상장주식수 (KRX 로그인 필요)."""
    from pykrx import stock
    with _quiet():
        df = stock.get_market_cap_by_date(_ymd(start), _ymd(end), ticker)
    if df is None or df.empty:
        raise FetchError("데이터없음", f"pykrx 시총 빈 응답 {ticker}")
    try:
        out = pd.DataFrame({
            "mktcap": df["시가총액"].astype(float),
            "value_traded": df["거래대금"].astype(float),
            "shares": df["상장주식수"].astype(float),
        })
    except KeyError as e:
        raise FetchError("형식변경", f"pykrx 시총 열 이름 변경: {list(df.columns)}") from e
    out["close"] = df["종가"].astype(float) if "종가" in df else out["mktcap"] / out["shares"]
    out.index = pd.to_datetime(out.index)
    return out


def fdr_adjusted(ticker: str, start: date, end: date) -> pd.DataFrame:
    import FinanceDataReader as fdr
    df = fdr.DataReader(ticker, start.isoformat(), end.isoformat())
    if df is None or df.empty:
        raise FetchError("데이터없음", f"FDR 빈 응답 {ticker}")
    out = pd.DataFrame({"adj_close_naver": df["Close"].astype(float), "volume": df["Volume"].astype(float)})
    out.index = pd.to_datetime(out.index)
    return out


def listing() -> pd.DataFrame:
    """지금 상장된 전 종목 코드·이름(우선주 포함). 1순위 FDR, 2순위 pykrx. 열: ticker, name."""
    errors = []
    try:
        import FinanceDataReader as fdr
        df = _call(fdr.StockListing, "KRX")
        return pd.DataFrame({"ticker": df["Code"].astype(str), "name": df["Name"].astype(str)})
    except Exception as e:
        errors.append(f"FDR({classify(e)}): {e}")
    try:
        from pykrx import stock
        with _quiet():
            codes = _call(stock.get_market_ticker_list, None, "ALL")
            names = [stock.get_market_ticker_name(c) for c in codes]
        return pd.DataFrame({"ticker": codes, "name": names})
    except Exception as e:
        errors.append(f"pykrx({classify(e)}): {e}")
    raise FetchError("차단", "상장 종목 목록 실패: " + "; ".join(errors))


# ---------- 점검 ----------

def internet_ok() -> bool:
    """데이터 사이트 중 하나라도 응답하면 연결된 것으로 본다."""
    for url in ("https://data.krx.co.kr/", "https://finance.naver.com/"):
        try:
            requests.head(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            return True
        except requests.RequestException:
            continue
    return False


@dataclass
class Health:
    price_source: str | None = None     # 'pykrx' / 'fdr' / None(둘 다 실패)
    cap_ok: bool = False                # KRX 로그인으로 시총을 받을 수 있는지
    problems: list[str] = field(default_factory=list)


def health_check(today: date) -> Health:
    h = Health()
    start = today - timedelta(days=14)
    for name, fn in (("pykrx", pykrx_adjusted), ("fdr", fdr_adjusted)):
        try:
            _call(fn, PROBE_TICKER, start, today)
            h.price_source = name
            break
        except Exception as e:
            h.problems.append(f"{name} 주가 점검 실패({classify(e)}): {e}")

    if not has_krx_login():
        h.problems.append("KRX 로그인 정보(KRX_ID/KRX_PW)가 없어 시가총액·거래대금을 받을 수 없음 [로그인]")
        return h
    try:
        r = requests.get("https://data.krx.co.kr/", timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code in (401, 403, 429):
            h.problems.append(f"KRX 사이트 접속 거부 HTTP {r.status_code} [차단]")
            return h
    except Exception as e:
        h.problems.append(f"KRX 사이트 접속 실패 [차단]: {e}")
        return h
    try:
        from pykrx.website.comm.auth import get_auth_session
        with _quiet():
            session = _call(get_auth_session)
        if session is None:
            h.problems.append("KRX 로그인 실패: 아이디/비밀번호를 확인하세요 [로그인]")
            return h
        _call(pykrx_cap, PROBE_TICKER, start, today)
        h.cap_ok = True
    except Exception as e:
        h.problems.append(f"KRX 시총 점검 실패({classify(e)}): {e}")
    return h


# ---------- 종목 단위 수집 ----------

def fetch_ticker(ticker: str, start: date, end: date, health: Health) -> tuple[pd.DataFrame, list[str]]:
    """한 종목의 [start, end] 일별 데이터와 경고 목록."""
    warnings: list[str] = []
    prices, source = None, None
    order = ("pykrx", "fdr") if health.price_source == "pykrx" else ("fdr", "pykrx")
    for name in order:
        fn = pykrx_adjusted if name == "pykrx" else fdr_adjusted
        try:
            prices, source = _call(fn, ticker, start, end), name
            break
        except Exception as e:
            warnings.append(f"{ticker} {name} 주가 실패({classify(e)}): {e}")
        finally:
            time.sleep(0.2)
    if prices is None:
        raise FetchError("데이터없음", "; ".join(warnings))

    cap = None
    if health.cap_ok:
        try:
            cap = _call(pykrx_cap, ticker, start, end)
        except Exception as e:
            warnings.append(f"{ticker} 시총 실패({classify(e)}): {e}")
        time.sleep(0.2)

    df = prices.join(cap, how="left") if cap is not None else prices.assign(
        mktcap=float("nan"), value_traded=float("nan"), shares=float("nan"), close=float("nan"))
    if cap is None:
        # 시총을 못 받으면 거래대금은 수정종가×거래량으로 근사
        df["value_traded"] = df["adj_close_naver"] * df["volume"]
        source = f"{source}(근사)"
    df = df.reset_index(names="date").assign(ticker=ticker, source=source)
    return df[COLUMNS], warnings
