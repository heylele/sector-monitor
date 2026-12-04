"""주요 공시 수집: python -m sector_monitor.disclosures

지금 업종 구성종목의 최근 공시를 OpenDART에서 받아, 투자 판단에 쓰일 만한 공시(수주·실적·자사주·증자·배당·투자·
합병/분할 등)만 골라 data/disclosures_kr.parquet 에 쌓는다. 임원 지분 변동처럼 자주 나오는 일상 공시는 뺀다.

- 수주(단일판매ㆍ공급계약체결)는 원문에서 계약 내용(구분·금액·매출액 대비·상대방·지역·기간)을 뽑아 둔다.
- 다른 주요 공시는 원문 앞부분(최대 SUMMARY_CHARS 글자)을 요약용으로 저장한다.
- 증분: 매번 최근 LOOKBACK_DAYS 일 목록을 받고, 원문은 처음 보는 공시만 받는다. KEEP_DAYS 일보다 오래된 공시는 지운다.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import timedelta

import pandas as pd
import requests

from . import storage, universe
from .settings import DATA_DIR, load_config, now_kst, setup_logging, today_kst
from .sources import dart

PATH = DATA_DIR / "disclosures_kr.parquet"
STATUS = DATA_DIR / "status_disclosures_kr.json"
CORP_PATH = DATA_DIR / "dart_corp_kr.parquet"
LOOKBACK_DAYS = 90
KEEP_DAYS = 180
SUMMARY_CHARS = 700

# (분류, 공시 제목에 들어 있는 말). 위에서부터 먼저 맞는 것.
CATEGORIES = [
    ("수주", ["단일판매ㆍ공급계약", "단일판매·공급계약"]),
    ("실적", ["영업(잠정)실적", "매출액또는손익구조"]),
    ("자사주", ["자기주식취득", "자기주식처분", "자기주식소각", "주식소각결정", "자기주식취득신탁계약", "자기주식처분신탁계약"]),
    ("증자·채권", ["유상증자", "무상증자", "전환사채권발행", "신주인수권부사채권발행", "교환사채권발행", "감자결정"]),
    ("배당", ["현금ㆍ현물배당", "배당결정"]),
    ("투자", ["신규시설투자", "타법인주식및출자증권취득", "타법인주식및출자증권처분", "유형자산양수", "유형자산양도"]),
    ("합병·분할", ["합병", "분할", "영업양수", "영업양도", "주식교환", "최대주주변경", "공개매수"]),
    ("기타 주요", ["기술이전", "투자판단관련주요경영사항", "투자판단 관련 주요경영사항", "소송등의제기", "조회공시요구",
                 "풍문또는보도에대한해명", "기타경영사항(자율공시)", "기업가치제고계획", "품목허가", "임상시험"]),
    ("IR", ["기업설명회"]),   # 실적 발표 예정일 확인용(README 결정 29)
]
COLUMNS = ["rcept_no", "ticker", "rcept_dt", "report_nm", "category", "correction", "flr_nm",
           "contract_type", "contract_desc", "contract_amt", "recent_sales", "sales_ratio", "counterparty",
           "region", "contract_start", "contract_end", "contract_date", "orig_filed", "summary", "fetched_at",
           "ir_date", "ir_purpose", "ir_earnings"]
# IR 목적이 실적 발표인지: '2026년 3분기 경영실적 발표', '실적발표', '결산 실적' 등. '최근 경영실적 등 관심사항 설명'(NDR)은 아님
EARNINGS_IR = re.compile(r"실적\s*(?:발표|설명회|공시|및\s*주요)|(?:분기|반기|연간|결산|잠정\))\s*\(?(?:잠정\)?)?\s*(?:경영|영업)?\s*실적"
                         r"|\d\s*분기\s*기업설명회|earnings|컨퍼런스\s*콜", re.I)
# 실적 발표 뒤에 따로 도는 투자자 미팅(NDR·Corporate Day)은 발표일이 아니다
NOT_EARNINGS_IR = re.compile(r"NDR|Non-?Deal|Corporate\s*Day|로드쇼", re.I)


def classify(report_nm: str) -> str | None:
    name = re.sub(r"\s+", "", report_nm)
    for cat, words in CATEGORIES:
        if any(w.replace(" ", "") in name for w in words):
            return cat
    return None


def _num(s: str | None) -> float:
    if not s:
        return float("nan")
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return float("nan")


def _find(pat: str, text: str) -> str | None:
    m = re.search(pat, text)
    return m.group(1).strip() if m else None


def parse_contract(text: str) -> dict:
    """단일판매ㆍ공급계약체결 원문에서 계약 내용. 양식이 조금씩 달라 못 찾은 칸은 비워 둔다.
    정정 공시는 앞에 '정정 전/후' 표가 있으므로, 본문(마지막 '1. 판매ㆍ공급계약' 이후)만 읽는다."""
    i = max(text.rfind("1. 판매ㆍ공급계약"), text.rfind("1. 판매·공급계약"))
    body = text[i:] if i >= 0 else text
    start_end = re.search(r"시작일\s*(\d{4}-\d{2}-\d{2})\s*종료일\s*(\d{4}-\d{2}-\d{2})", body)
    amt = _find(r"계약금액\s*총액\s*\(원\)\s*([\d,]{4,})", body) or _find(r"계약금액[^\d]{0,20}?([\d,]{4,})", body)
    party = _find(r"3\.\s*계약상대(?:방)?\s*(.+?)\s*-\s*(?:최근\s*매출액|회사와의|주요사업|관계)", body)
    return {
        "contract_type": _find(r"계약\s*구분\s*(.+?)\s*-\s*(?:세부내용|체결계약명)", body),
        "contract_desc": _find(r"(?:세부내용|체결계약명|판매ㆍ공급계약\s*내용|판매·공급계약\s*내용)\s*(.+?)\s*2\.\s*계약내역", body),
        "contract_amt": _num(amt),
        "recent_sales": _num(_find(r"최근\s*매출액[^\d]{0,10}?([\d,]{4,})", body)),
        "sales_ratio": _num(_find(r"매출액\s*대비\s*\(%\)\s*([\d.]+)", body)),
        "counterparty": party,
        "region": _find(r"4\.\s*판매[ㆍ·]공급지역\s*(.+?)\s*5\.\s*계약기간", body),
        "contract_start": start_end.group(1) if start_end else None,
        "contract_end": start_end.group(2) if start_end else None,
        "contract_date": _find(r"계약\(수주\)일(?:자)?\s*(\d{4}-\d{2}-\d{2})", body),
    }


def is_earnings_ir(purpose) -> bool:
    return isinstance(purpose, str) and bool(EARNINGS_IR.search(purpose)) and not NOT_EARNINGS_IR.search(purpose)


def parse_ir(text: str) -> dict:
    """기업설명회(IR) 개최 공시: 행사 첫날, 목적, 실적 발표 목적인지. 양식이 '개최목적'·'실시목적' 두 가지다."""
    i = text.find("1. 일시")
    body = text[i:] if i >= 0 else text
    day = _find(r"일시.{0,80}?(\d{4}-\d{2}-\d{2})", body)
    purpose = _find(r"(?:개최|실시)\s*목적\s*(.+?)\s*\d+\.\s*(?:개최|실시)\s*방법", body)
    return {"ir_date": day, "ir_purpose": purpose, "ir_earnings": is_earnings_ir(purpose)}


def summarize(text: str) -> str:
    """원문 앞부분. 서식(CSS)·머리말을 떼고 '1.' 항목부터."""
    if "}" in text[:4000] and ".xforms" in text[:4000]:
        text = text[text[:4000].rfind("}") + 1:]
    i = text.find("1. ")
    body = (text[i:] if 0 <= i < 1500 else text).strip()
    return body[:SUMMARY_CHARS] + ("…" if len(body) > SUMMARY_CHARS else "")


def original_filed(text: str) -> str | None:
    """정정 공시 원문의 '정정관련 공시서류 제출일'(= 고치기 전 공시가 나온 날)."""
    return _find(r"정정관련\s*공시서류\s*제출일\s*(\d{4}-\d{2}-\d{2})", text)


def dedupe_corrections(df: pd.DataFrame) -> pd.DataFrame:
    """정정 공시가 있으면 고치기 전 공시를 지운다. 같은 종목·같은 분류·같은 계약상대이고,
    정정 공시에 적힌 '원래 제출일'에 나온 더 앞선 공시를 원본으로 본다(정정이 여러 번이면 가장 최근 것만 남음)."""
    if df.empty or "orig_filed" not in df:
        return df
    drop = set()
    fixes = df[df["correction"].fillna(False) & df["orig_filed"].notna()]
    for _, c in fixes.iterrows():
        cand = df[(df["ticker"] == c["ticker"]) & (df["category"] == c["category"]) & (df["rcept_no"] < c["rcept_no"])
                  & (df["rcept_dt"] == pd.Timestamp(c["orig_filed"]))]
        if c["category"] == "수주" and isinstance(c.get("counterparty"), str):
            cand = cand[cand["counterparty"] == c["counterparty"]]
        drop |= set(cand["rcept_no"])
    return df[~df["rcept_no"].isin(drop)].sort_values("rcept_no", ascending=False).reset_index(drop=True)


def run() -> int:
    log = setup_logging("disclosures_kr")
    status = {"market": "kr", "started_at": now_kst().isoformat(timespec="seconds"), "success": False,
              "problems": [], "ticker_warnings": []}
    try:
        cons = storage.read(universe.PATH)
        corp = storage.read(CORP_PATH)
        if cons.empty or corp.empty:
            raise RuntimeError("구성종목 또는 DART 고유번호 파일이 없습니다. 먼저 collect·earnings 를 실행하세요.")
        latest = cons[cons["rebalance_date"] == cons["rebalance_date"].max()]
        tickers = sorted(set(latest["ticker"]))
        corp_of = corp.set_index("ticker")["corp_code"].to_dict()
        today = today_kst()
        bgn, end = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d"), today.strftime("%Y%m%d")
        old = storage.read(PATH)
        have = set(old["rcept_no"]) if not old.empty else set()
        session = requests.Session()
        new_rows, failed = [], []
        for t in tickers:
            if t not in corp_of:
                status["ticker_warnings"].append(f"{t} DART 고유번호 없음")
                continue
            try:
                items = dart.list_disclosures(corp_of[t], bgn, end, session)
            except dart.LimitReached:
                raise
            except Exception as e:
                failed.append(t)
                status["ticker_warnings"].append(f"{t} 공시 목록 실패: {dart.redact(e)}")
                continue
            for it in items:
                cat = classify(it.get("report_nm", ""))
                if not cat or it["rcept_no"] in have:
                    continue
                row = {"rcept_no": it["rcept_no"], "ticker": t, "rcept_dt": pd.Timestamp(it["rcept_dt"]),
                       "report_nm": re.sub(r"\s+", " ", it["report_nm"]).strip(), "category": cat,
                       "correction": "정정" in it["report_nm"], "flr_nm": it.get("flr_nm", ""),
                       "fetched_at": pd.Timestamp(now_kst().replace(tzinfo=None))}
                try:
                    text = dart.document_text(it["rcept_no"], session)
                    if cat == "수주":
                        row.update(parse_contract(text))
                    elif cat == "IR":
                        row.update(parse_ir(text))
                    if row["correction"]:
                        row["orig_filed"] = original_filed(text)
                    row["summary"] = summarize(text)
                except dart.LimitReached:
                    raise
                except Exception as e:  # 원문을 못 받아도 목록은 남긴다(제목·날짜·링크는 보이게)
                    status["ticker_warnings"].append(f"{t} {it['rcept_no']} 원문 실패: {dart.redact(e)}")
                new_rows.append(row)
        if tickers and len(failed) == len(tickers):
            raise RuntimeError("모든 종목 공시 목록 실패 — DART 접속 또는 인증키 확인 필요")
        new = pd.DataFrame(new_rows, columns=COLUMNS)
        merged = pd.concat([old, new], ignore_index=True) if not old.empty else new
        merged = merged[merged["rcept_dt"] >= pd.Timestamp(today - timedelta(days=KEEP_DAYS))]
        merged = merged.drop_duplicates("rcept_no", keep="last").sort_values("rcept_no", ascending=False)
        PATH.parent.mkdir(exist_ok=True)
        merged.reset_index(drop=True).to_parquet(PATH, index=False)
        log.info("공시: %d종목, 새 주요 공시 %d건(수주 %d건), 저장 %d건", len(tickers), len(new),
                 int((new["category"] == "수주").sum()), len(merged))
        status.update(tickers_planned=len(tickers), tickers_failed=failed, new=len(new), success=True)
    except Exception as e:
        status["problems"].append(dart.redact(f"{type(e).__name__}: {e}"))
        log.exception("공시 수집 중단")
    finally:
        status["finished_at"] = now_kst().isoformat(timespec="seconds")
        STATUS.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if status["success"] else 1


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description="주요 공시 수집").parse_args(argv)
    load_config()
    return run()


if __name__ == "__main__":
    sys.exit(main())
