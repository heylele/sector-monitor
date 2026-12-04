"""WiseReport(네이버 증권 '종목분석' 화면에 들어가는 FnGuide 데이터) 어댑터. README 결정 29.

공식 API가 아니라 웹 화면이 내부에서 부르는 주소라 예고 없이 바뀔 수 있다. 그래서 응답을 읽는 부분(parse_*)과
받는 부분(fetch_*)을 나눠 두고, 형식이 바뀌면 parse_* 만 고치면 되게 했다. 금액 단위는 억원 → 원으로 바꿔 돌려준다.

  c1050001_data.aspx flag=2 : 분기 실적·컨센서스 표(최근 실적 4개 + 앞으로 3개 분기 추정치)
  c1050001_data.aspx flag=4 : 한 분기 컨센서스의 추이(현재·1주 전·1개월 전·3개월 전·1년 전)
  c1050001_data.aspx flag=5 : 어닝 서프라이즈(최근 3개 분기 실적(잠정치)·발표일·발표 직전/1~3개월 전 컨센서스)
  c1010001.aspx (HTML)      : 투자의견 평균·평균 목표주가·추정기관수, 증권사별 목표가·투자의견(최근 3개월)
"""
from __future__ import annotations

import math
import re
from datetime import date

import requests

from .naver_consensus import EOK, num

BASE = "https://navercomp.wisereport.co.kr"
DATA = BASE + "/company/ajax/c1050001_data.aspx"
PAGE_CNS = BASE + "/v2/company/c1050001.aspx?cmp_cd={t}"
PAGE_MAIN = BASE + "/v2/company/c1010001.aspx?cmp_cd={t}"
TIMEOUT = 20

# 계정 코드(WiseReport) → 우리 이름
ACC = {"121000": "rev", "121500": "op", "122700": "ni"}
TREND_ACC = {"121000": "rev", "121500": "op", "122710": "ni"}   # 추이 표는 순이익 코드가 다르다(122710)


def session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0"
    return s


def yymm_quarter(yymm: str) -> str:
    """'2026.12(E)' / '2026/12' / '202612' → 달력 분기 '2026Q4'."""
    d = re.sub(r"\D", "", yymm)[:6]
    return f"{d[:4]}Q{(int(d[4:6]) - 1) // 3 + 1}"


def _eok(v) -> float:
    x = num(v)
    return x * EOK if not math.isnan(x) else x


def _get_json(s: requests.Session, ticker: str, **params) -> dict:
    p = {"cmp_cd": ticker, "finGubun": "MAIN", "sDT": date.today().strftime("%Y%m%d"), "chartType": "svg", **params}
    r = s.get(DATA, params=p, headers={"Referer": PAGE_CNS.format(t=ticker)}, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------- 응답 읽기(형식이 바뀌면 여기만)

def parse_quarters(js: dict) -> list[dict]:
    """flag=2 → 추정치 분기들 [{quarter, yymm, rev_e, op_e, ni_e, eps_e}]. 값이 하나도 없는 분기는 뺀다."""
    out = []
    for x in (js or {}).get("JsonData") or []:
        ym = str(x.get("YYMM", ""))
        if "(E)" not in ym:
            continue
        row = {"quarter": yymm_quarter(ym), "yymm": re.sub(r"\D", "", ym)[:6],
               "rev_e": _eok(x.get("SALES")), "op_e": _eok(x.get("OP")), "ni_e": _eok(x.get("NP")),
               "eps_e": num(x.get("EPS"))}
        if any(not math.isnan(row[k]) for k in ("rev_e", "op_e", "ni_e")):
            out.append(row)
    return out


def parse_trend(js: dict) -> dict:
    """flag=4 → {rev_now, rev_1w, rev_1m, rev_3m, rev_1y, op_..., ni_...}(원). 0은 '없음'으로 본다(사이트가 빈 값을 0으로 줌)."""
    out = {}
    for x in (js or {}).get("JsonData") or []:
        k = TREND_ACC.get(str(x.get("ACC_CD")))
        if not k:
            continue
        for col, suf in (("VAL1", "now"), ("VAL2", "1w"), ("VAL3", "1m"), ("VAL4", "3m"), ("VAL5", "1y")):
            v = x.get(col)
            out[f"{k}_{suf}"] = float(v) * EOK if v not in (None, "", 0, 0.0) else math.nan
    return out


def parse_surprise(js: dict, account: str) -> list[dict]:
    """flag=5 → 분기별 [{quarter, account, actual, announced, est_pre, est_1m, est_3m}].
    실적(A)은 처음 발표된 값(잠정치 또는 정기보고서), announced 는 그 발표일. 아직 발표 전 분기(FY1)는 뺀다."""
    td = ((js or {}).get("tableData") or {})
    rows = {r.get("QTR"): r for r in td.get("tableData") or []}
    head = (td.get("tableHeaderData") or [{}])[0]
    act = rows.get("분기실적(A)") or {}
    out = []
    for k in ("FY_2", "FY_1", "FY0"):
        ym = head.get(f"CNS_{k}")
        a = _eok(act.get(k))
        if not ym or math.isnan(a):
            continue
        ann = str(act.get(f"{k}_S") or "")
        out.append({
            "quarter": yymm_quarter(ym), "account": account, "actual": a,
            "announced": ann.replace("/", "-") if re.fullmatch(r"\d{4}/\d{2}/\d{2}", ann) else None,
            "est_pre": _eok((rows.get("발표직전(E)") or {}).get(k)),
            "est_1m": _eok((rows.get("1개월전(E)") or {}).get(k)),
            "est_3m": _eok((rows.get("3개월전(E)") or {}).get(k)),
        })
    return out


def _cells(tr: str) -> list[str]:
    return [re.sub(r"<[^>]+>|&nbsp;", " ", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]


def parse_analyst(html: str) -> tuple[dict, list[dict]]:
    """c1010001 → (요약 {opinion_mean, target_mean, n_inst}, 증권사별 [{broker, date, target, prev_target, opinion, prev_opinion}]).
    요약 표는 '추정기관수' 제목 줄 다음 줄, 증권사 표는 id="cTB24"."""
    summ = {"opinion_mean": math.nan, "target_mean": math.nan, "n_inst": math.nan}
    m = re.search(r"추정기관수</th>\s*</tr>\s*<tr>(.*?)</tr>", html, re.S)
    if m:
        c = _cells(m.group(1))
        if len(c) >= 5:
            summ = {"opinion_mean": num(c[0]), "target_mean": num(c[1]), "n_inst": num(c[4])}
    brokers = []
    t = re.search(r'id="cTB24".*?<tbody>(.*?)</tbody>', html, re.S)
    for tr in re.findall(r"<tr>(.*?)</tr>", t.group(1), re.S) if t else []:
        c = _cells(tr)
        if len(c) < 7 or not re.fullmatch(r"\d{2}/\d{2}/\d{2}", c[1]):
            continue
        brokers.append({"broker": c[0], "date": "20" + c[1].replace("/", "-"), "target": num(c[2]),
                        "prev_target": num(c[3]), "opinion": c[5], "prev_opinion": c[6]})
    return summ, brokers


BUY = re.compile(r"매수|buy|outperform|overweight|비중확대|accumulate|add", re.I)
SELL = re.compile(r"매도|sell|underperform|underweight|비중축소|reduce", re.I)
HOLD = re.compile(r"중립|hold|neutral|marketperform|market\s*perform|보유", re.I)


def opinion_group(op: str | None) -> str:
    """증권사마다 다른 투자의견 표기를 매수·중립·매도·기타로. 'Trading Buy'·'Strong Buy'도 매수."""
    s = op or ""
    if SELL.search(s):
        return "매도"
    if BUY.search(s):
        return "매수"
    if HOLD.search(s):
        return "중립"
    return "기타"


# ---------------------------------------------------------------- 받기

def fetch_quarters(s: requests.Session, ticker: str) -> list[dict]:
    return parse_quarters(_get_json(s, ticker, flag="2", frq="1"))


def fetch_trend(s: requests.Session, ticker: str, yymm: str) -> dict:
    # 한 번 부르면 모든 계정(매출·영업이익·순이익)이 같이 온다. acc_cd 는 비워 두면 응답하지 않아 매출 코드를 넣는다
    return parse_trend(_get_json(s, ticker, flag="4", frq="1", yymm=yymm, acc_cd="121000"))


def fetch_surprise(s: requests.Session, ticker: str, account: str) -> list[dict]:
    code = next(k for k, v in ACC.items() if v == account)
    return parse_surprise(_get_json(s, ticker, flag="5", frq="1", acc_cd=code), account)


def fetch_analyst(s: requests.Session, ticker: str) -> tuple[dict, list[dict]]:
    r = s.get(PAGE_MAIN.format(t=ticker), timeout=TIMEOUT)
    r.raise_for_status()
    return parse_analyst(r.text)
