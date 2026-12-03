"""네이버 증권 컨센서스(증권사 추정치 평균, FnGuide 제공) 어댑터.

m.stock.naver.com 의 공개 JSON 세 가지를 쓴다.
  integration     : 추정 EPS·추정 PER(올해 연간 컨센서스), 목표주가 평균
  finance/annual  : 연간 실적 3년 + 컨센서스 1년(매출·영업이익·당기순이익·EPS)
  finance/quarter : 분기 실적 + 다음 분기 컨센서스
금액 단위는 억원(→ 원으로 바꿔 저장), EPS는 원. 추정치가 없는 종목은 빈 값.
한계: 컨센서스는 '아직 실적이 안 나온 첫 회계연도' 1년치만 있다. 12월에는 올해 추정치가 거의 실적과 같고,
올해 사업보고서가 나온 뒤(보통 3월)에야 내년 추정치로 넘어간다.
"""
from __future__ import annotations

import math
import re

import requests

BASE = "https://m.stock.naver.com/api/stock/{ticker}/{path}"
HEADERS = {"User-Agent": "Mozilla/5.0"}
TIMEOUT = 20
EOK = 1e8  # 억원


def num(s) -> float:
    """'3,067,352' / '45,487원' / '4.43배' / '-' / 'N/A' → float(NaN)."""
    if s is None:
        return math.nan
    t = re.sub(r"[^0-9.\-]", "", str(s).replace(",", ""))
    if t in ("", "-", ".", "-."):
        return math.nan
    try:
        return float(t)
    except ValueError:
        return math.nan


def _get(ticker: str, path: str) -> dict:
    r = requests.get(BASE.format(ticker=ticker, path=path), headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def _table(fin: dict) -> tuple[list[dict], dict[str, dict[str, float]]]:
    """(열 목록 [{key, title, cns}], {행 이름: {열 key: 값}})."""
    info = (fin or {}).get("financeInfo") or {}
    cols = [{"key": c["key"], "title": c.get("title", ""), "cns": c.get("isConsensus") == "Y"}
            for c in info.get("trTitleList") or []]
    rows = {r["title"]: {k: num(v.get("value")) for k, v in (r.get("columns") or {}).items()}
            for r in info.get("rowList") or []}
    return cols, rows


def parse(integ: dict, annual: dict, quarter: dict) -> dict:
    """세 응답을 한 행으로. 키 설명은 모듈 docstring 참고."""
    infos = {i.get("code"): i.get("value") for i in (integ or {}).get("totalInfos") or []}
    out = {
        "eps_e": num(infos.get("cnsEps")), "per_e_naver": num(infos.get("cnsPer")),
        "target_price": num(((integ or {}).get("consensusInfo") or {}).get("priceTargetMean")),
        "fy": None, "rev_e": math.nan, "op_e": math.nan, "ni_e": math.nan,
        "prev_fy": None, "ni_prev": math.nan,
        "nq": None, "nq_ni_e": math.nan, "nq_eps_e": math.nan,
    }
    cols, rows = _table(annual)
    cns = [c for c in cols if c["cns"]]
    act = [c for c in cols if not c["cns"]]
    if cns:
        k = cns[0]["key"]
        out["fy"] = k[:4]
        out["rev_e"] = rows.get("매출액", {}).get(k, math.nan) * EOK
        out["op_e"] = rows.get("영업이익", {}).get(k, math.nan) * EOK
        out["ni_e"] = rows.get("당기순이익", {}).get(k, math.nan) * EOK
        if math.isnan(out["eps_e"]):
            out["eps_e"] = rows.get("EPS", {}).get(k, math.nan)
        prev = [c for c in act if c["key"] < k]
        if prev:
            pk = prev[-1]["key"]
            out["prev_fy"] = pk[:4]
            out["ni_prev"] = rows.get("당기순이익", {}).get(pk, math.nan) * EOK
    qcols, qrows = _table(quarter)
    qcns = [c for c in qcols if c["cns"]]
    if qcns:
        k = qcns[0]["key"]  # 예: 202612 → 2026년 4분기(12월 결산 기준)
        out["nq"] = f"{k[:4]}Q{(int(k[4:6]) - 1) // 3 + 1}"
        out["nq_ni_e"] = qrows.get("당기순이익", {}).get(k, math.nan) * EOK
        out["nq_eps_e"] = qrows.get("EPS", {}).get(k, math.nan)
    return out


def fetch(ticker: str) -> dict:
    return parse(_get(ticker, "integration"), _get(ticker, "finance/annual"), _get(ticker, "finance/quarter"))
