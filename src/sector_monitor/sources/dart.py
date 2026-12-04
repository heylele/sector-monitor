"""OpenDART 어댑터: 한국 상장사 재무제표(단일회사 전체 재무제표, fnlttSinglAcntAll).

- 연결(CFS) 우선, 없으면 별도(OFS).
- 보고서 코드: 11013 1분기, 11012 반기, 11014 3분기, 11011 사업보고서.
- 손익계산서 값은 '누적'(1분기 3개월, 반기 6개월, 3분기 9개월, 사업보고서 12개월)과
  '해당 3개월'을 함께 저장한다. 분기 단독 값 계산은 earnings.py에서 한다.
- 접수번호(rcept_no) 앞 8자리가 공시일이다 → 그 날부터 시장이 알 수 있었던 값으로 본다.
- 하루 호출 한도(약 2만 회)를 넘으면 status 020 → LimitReached 로 멈추고, 다음 실행에서 이어 받는다.
"""
from __future__ import annotations

import io
import logging
import os
import re
import time
import zipfile
from xml.etree import ElementTree

import pandas as pd
import requests

BASE = "https://opendart.fss.or.kr/api"
log = logging.getLogger(__name__)

REPORTS = {"11013": "Q1", "11012": "H1", "11014": "9M", "11011": "FY"}  # 보고서 코드 → 누적 기간
MIN_YEAR = 2015  # fnlttSinglAcntAll 이 제공하는 첫 사업연도

# 표준 계정 ID(접두어 ifrs-full_/ifrs_/dart_ 제거 후)와, ID가 없을 때 쓸 계정명
REVENUE_IDS = ["Revenue", "RevenueFromContractsWithCustomers"]
REVENUE_NAMES = ["매출액", "수익(매출액)", "영업수익", "매출", "수익", "영업수익(매출액)", "매출및지분법손익"]
OP_IDS = ["OperatingIncomeLoss"]
OP_NAMES = ["영업이익", "영업이익(손실)", "영업손익", "영업손실", "영업이익(영업손실)"]
NI_OWNER_IDS = ["ProfitLossAttributableToOwnersOfParent"]
# 표준 ID 없이 이름만 있는 경우. 같은 이름이 포괄이익 귀속분에도 다시 나오므로 보고서 순서상 첫 번째(당기순이익 귀속분)를 쓴다
NI_OWNER_NAMES = ["지배기업의소유주지분", "지배기업소유주지분", "지배기업의소유지분", "지배기업소유지분",
                  "지배기업의소유주에게귀속되는당기순이익", "지배기업소유주에게귀속되는당기순이익",
                  "지배기업의소유주에게귀속되는분기순이익", "지배기업의소유주에게귀속되는반기순이익", "지배주주지분"]
NI_NAMES = ["당기순이익", "당기순이익(손실)", "분기순이익", "분기순이익(손실)", "반기순이익", "반기순이익(손실)",
            "당기순손익", "분기순손익", "반기순손익"]
NI_IDS = ["ProfitLoss"]


class DartError(Exception):
    def __init__(self, status: str, msg: str):
        super().__init__(f"DART {status}: {msg}")
        self.status = status


class LimitReached(DartError):
    """하루 호출 한도 초과(020). 오늘은 더 받을 수 없다."""


class _Throttle:
    def __init__(self, per_sec: float):
        self.gap, self.last = 1.0 / per_sec, 0.0

    def wait(self):
        dt = time.monotonic() - self.last
        if dt < self.gap:
            time.sleep(self.gap - dt)
        self.last = time.monotonic()


_throttle = _Throttle(5)  # 공식 초당 한도는 없지만, 과도한 호출 시 IP 차단 사례가 있어 보수적으로


def api_key() -> str:
    k = os.getenv("DART_API_KEY", "").strip()
    if not k:
        raise DartError("키없음", ".env 의 DART_API_KEY 가 비어 있습니다")
    return k


def redact(text: str) -> str:
    """오류 메시지 속 URL에 들어간 인증키를 가린다(로그·상태 파일은 저장소에 올라가므로)."""
    key = os.getenv("DART_API_KEY", "").strip()
    text = re.sub(r"crtfc_key=[^&\s'\"]+", "crtfc_key=***", str(text))
    return text.replace(key, "***") if key else text


def _get(path: str, params: dict, session: requests.Session | None = None) -> requests.Response:
    s = session or requests
    _throttle.wait()
    for attempt in range(3):
        try:
            r = s.get(f"{BASE}/{path}", params={"crtfc_key": api_key(), **params}, timeout=60)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            safe = type(e)(redact(e))  # 예외 메시지에서 키를 지운 새 예외(원래 예외 연결도 끊음)
            if attempt == 2 or not isinstance(e, (requests.ConnectionError, requests.Timeout)):
                raise safe from None
            log.warning("DART 연결 오류, 재시도 %d: %s", attempt + 1, safe)
            time.sleep(5 * (attempt + 1))
    raise AssertionError


def _check(js: dict) -> list:
    st = js.get("status")
    if st == "000":
        return js.get("list") or []
    if st == "013":
        return []
    if st == "020":
        raise LimitReached(st, js.get("message", ""))
    raise DartError(st, js.get("message", ""))


def corp_codes(session: requests.Session | None = None) -> pd.DataFrame:
    """전체 회사 고유번호 목록. 열: corp_code, corp_name, stock_code(상장사만 값 있음)."""
    r = _get("corpCode.xml", {}, session)
    if r.content[:2] != b"PK":  # 오류일 때는 zip 대신 JSON/XML 메시지가 온다
        raise DartError("응답", r.text[:200])
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        root = ElementTree.fromstring(z.read(z.namelist()[0]))
    rows = [{"corp_code": e.findtext("corp_code"), "corp_name": e.findtext("corp_name"),
             "stock_code": (e.findtext("stock_code") or "").strip(), "modify_date": e.findtext("modify_date")}
            for e in root.iter("list")]
    return pd.DataFrame(rows)


def company(corp_code: str, session: requests.Session | None = None) -> dict:
    """기업개황. acc_mt = 결산월('12' 등)."""
    js = _get("company.json", {"corp_code": corp_code}, session).json()
    if js.get("status") != "000":
        _check(js)
        return {}
    return js


def _num(v) -> float:
    if v is None:
        return float("nan")
    s = str(v).replace(",", "").strip()
    if s in ("", "-"):
        return float("nan")
    try:
        return float(s)
    except ValueError:
        return float("nan")


def _short_id(account_id: str) -> str:
    for p in ("ifrs-full_", "ifrs_", "dart_"):
        if account_id.startswith(p):
            return account_id[len(p):]
    return account_id


def _pick(rows: list[dict], ids: list[str], names: list[str]) -> dict | None:
    """손익계산서(IS) 먼저, 없으면 포괄손익계산서(CIS)에서 계정을 찾는다. ID 우선, 그다음 계정명."""
    def order(x):
        try:
            return int(x.get("ord") or 0)
        except ValueError:
            return 0

    for sj in ("IS", "CIS"):
        part = sorted((x for x in rows if x.get("sj_div") == sj), key=order)
        for i in ids:
            for x in part:
                if _short_id(x.get("account_id", "")) == i:
                    return x
        for n in names:
            for x in part:
                if (x.get("account_nm") or "").replace(" ", "") == n:
                    return x
    return None


def parse_statement(rows: list[dict], fs_div: str, period: str) -> dict:
    """한 보고서의 행 목록에서 매출·영업이익·지배주주 순이익(누적, 3개월)을 뽑는다."""
    out = {}
    pickers = {
        "revenue": (REVENUE_IDS, REVENUE_NAMES),
        "op_income": (OP_IDS, OP_NAMES),
    }
    if fs_div == "CFS":
        pickers["net_income"] = (NI_OWNER_IDS, NI_OWNER_NAMES)
    else:
        pickers["net_income"] = (NI_IDS, NI_NAMES)
    for key, (ids, names) in pickers.items():
        x = _pick(rows, ids, names)
        if x is None and key == "net_income" and fs_div == "CFS":
            x = _pick(rows, NI_IDS, NI_NAMES)  # 지배/비지배 구분이 없는 연결 재무제표
        amt = _num(x.get("thstrm_amount")) if x else float("nan")
        add = _num(x.get("thstrm_add_amount")) if x else float("nan")
        # 1분기·사업보고서는 당기 금액 = 누적. 반기·3분기는 thstrm_add_amount 가 누적, thstrm_amount 는 3개월.
        if period in ("Q1", "FY"):
            out[f"cum_{key}"], out[f"q3m_{key}"] = amt, (amt if period == "Q1" else float("nan"))
        else:
            out[f"cum_{key}"] = add if pd.notna(add) else float("nan")
            out[f"q3m_{key}"] = amt
    return out


# ---------------------------------------------------------------- 재무상태표·현금흐름(스크리닝용, README 결정 30)
# 재무상태표 값은 보고서 기간 말 잔액. 영업현금흐름·매출총이익·매출원가는 사업보고서(FY)에서만 연간 값으로 쓴다.
FUND_ITEMS = {
    # 열 이름: (재무제표 구분, 표준 ID, 계정명)
    "bs_assets": (("BS",), ["Assets"], ["자산총계"]),
    "bs_cur_assets": (("BS",), ["CurrentAssets"], ["유동자산"]),
    "bs_liab": (("BS",), ["Liabilities"], ["부채총계"]),
    "bs_cur_liab": (("BS",), ["CurrentLiabilities"], ["유동부채"]),
    "bs_noncur_liab": (("BS",), ["NoncurrentLiabilities"], ["비유동부채"]),
    "bs_equity_owner": (("BS",), ["EquityAttributableToOwnersOfParent"],
                        ["지배기업의소유주에게귀속되는자본", "지배기업소유주지분", "지배기업의소유주지분", "지배기업주주지분",
                         "지배주주지분", "지배기업소유지분"]),
    "bs_equity": (("BS",), ["Equity"], ["자본총계"]),
    "bs_cash": (("BS",), ["CashAndCashEquivalents"], ["현금및현금성자산"]),
    "bs_ppe": (("BS",), ["PropertyPlantAndEquipment"], ["유형자산"]),
    "cf_cfo": (("CF",), ["CashFlowsFromUsedInOperatingActivities"],
               ["영업활동현금흐름", "영업활동으로인한현금흐름", "영업활동으로부터의현금흐름", "영업활동순현금흐름"]),
    "is_gross_profit": (("IS", "CIS"), ["GrossProfit"], ["매출총이익", "매출총이익(손실)"]),
    "is_cost_of_sales": (("IS", "CIS"), ["CostOfSales"], ["매출원가"]),
}
FUND_COLS = [*FUND_ITEMS, "bs_debt"]
# 이자부 부채(근사): 이름이 차입금·사채·리스부채로 끝나는 재무상태표 계정의 합. 회사마다 계정 이름이 달라 근사값이다
DEBT_NAME = re.compile(r"(차입금|사채|리스부채)$")


def _pick_sj(rows: list[dict], sjs: tuple, ids: list[str], names: list[str]) -> dict | None:
    for sj in sjs:
        part = [x for x in rows if x.get("sj_div") == sj]
        for i in ids:
            for x in part:
                if _short_id(x.get("account_id", "")) == i:
                    return x
        for n in names:
            for x in part:
                if (x.get("account_nm") or "").replace(" ", "") == n:
                    return x
    return None


def parse_fundamentals(rows: list[dict], fs_div: str) -> dict:
    """재무상태표·현금흐름·매출총이익. 별도(OFS) 재무제표는 지배주주 자본이 따로 없어 자본총계를 쓴다."""
    out = {}
    for col, (sjs, ids, names) in FUND_ITEMS.items():
        x = _pick_sj(rows, sjs, ids, names)
        out[col] = _num(x.get("thstrm_amount")) if x else float("nan")
    if pd.isna(out["bs_equity_owner"]) and fs_div == "OFS":
        out["bs_equity_owner"] = out["bs_equity"]
    seen, debt = set(), 0.0
    for x in rows:
        nm = (x.get("account_nm") or "").replace(" ", "")
        if x.get("sj_div") != "BS" or not DEBT_NAME.search(nm) or nm in seen:
            continue
        seen.add(nm)
        v = _num(x.get("thstrm_amount"))
        debt += v if pd.notna(v) else 0.0
    out["bs_debt"] = debt if seen else float("nan")
    out["fund_ok"] = True
    return out


def fetch_report(corp_code: str, year: int, reprt_code: str,
                 session: requests.Session | None = None) -> dict | None:
    """한 보고서를 받는다(연결 우선, 없으면 별도). 데이터가 없으면 None."""
    for fs_div in ("CFS", "OFS"):
        js = _get("fnlttSinglAcntAll.json", {"corp_code": corp_code, "bsns_year": str(year),
                                             "reprt_code": reprt_code, "fs_div": fs_div}, session).json()
        rows = _check(js)
        if not rows:
            continue
        rcept = rows[0].get("rcept_no", "")
        out = parse_statement(rows, fs_div, REPORTS[reprt_code])
        out.update(parse_fundamentals(rows, fs_div))   # 같은 응답에서 읽으므로 호출이 늘지 않는다
        out.update(fs_div=fs_div, rcept_no=rcept, currency=rows[0].get("currency", ""),
                   filed=pd.Timestamp(rcept[:8]) if len(rcept) >= 8 else pd.NaT)
        return out
    return None


# ---------------------------------------------------------------- 공시 목록·원문

def list_disclosures(corp_code: str, bgn_de: str, end_de: str, session: requests.Session | None = None,
                     pblntf_ty: str | None = None) -> list[dict]:
    """기간 내 공시 목록(list.json). 날짜는 YYYYMMDD. 여러 페이지면 모두 받는다. pblntf_ty='I' 는 거래소공시만."""
    out, page = [], 1
    while True:
        params = {"corp_code": corp_code, "bgn_de": bgn_de, "end_de": end_de, "page_no": page, "page_count": 100}
        if pblntf_ty:
            params["pblntf_ty"] = pblntf_ty
        js = _get("list.json", params, session).json()
        rows = _check(js)
        out += rows
        if not rows or page >= int(js.get("total_page") or 1):
            return out
        page += 1


def document_text(rcept_no: str, session: requests.Session | None = None) -> str:
    """공시 원문(document.xml, zip 속 XML)을 글자만 남긴 한 줄 텍스트로."""
    r = _get("document.xml", {"rcept_no": rcept_no}, session)
    if not r.content.startswith(b"PK"):  # 오류면 zip 대신 JSON/XML 상태 메시지가 온다
        try:
            _check(r.json())
        except ValueError:
            pass
        raise DartError("원문없음", f"{rcept_no} 원문을 받지 못함")
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        raw = z.read(z.namelist()[0])
    for enc in ("utf-8", "cp949"):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        txt = raw.decode("utf-8", "replace")
    txt = re.sub(r"(?is)<style.*?</style>", " ", txt)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = txt.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"\s+", " ", txt).strip()


def periodic_filers(bgn_de: str, end_de: str, session: requests.Session | None = None) -> set[str]:
    """기간 안에 정기공시(사업·반기·분기보고서)를 낸 회사들의 고유번호. 회사를 지정하지 않는 조회라
    DART 규칙상 기간은 3개월 이내여야 한다. 실적 수집이 '새 보고서를 낸 종목만' 확인하는 데 쓴다."""
    out, page = set(), 1
    while True:
        js = _get("list.json", {"bgn_de": bgn_de, "end_de": end_de, "pblntf_ty": "A",
                                "page_no": page, "page_count": 100}, session).json()
        rows = _check(js)
        out |= {r["corp_code"] for r in rows}
        if not rows or page >= int(js.get("total_page") or 1):
            return out
        page += 1
