"""3단계 테스트: 대시보드 생성 (인터넷 없이, 작은 가짜 데이터로)."""
import json
import re
from datetime import datetime
from urllib.parse import unquote

import numpy as np
import pandas as pd
import pytest

from sector_monitor import dashboard
from sector_monitor.settings import KST

CFG = {
    "settings": {"default_top_n": 15},
    "kr": {"sectors": {
        "반도체": {"method": "classification", "wics": ["WI620"]},
        "은행지주": {"method": "list", "tickers": {"105560": "KB금융"}, "profit": "net_income",
                   "note": "은행 실적은 2023년 3분기부터입니다."},
    }},
}


def _write_data(d):
    days = pd.bdate_range("2025-01-02", "2026-12-02")
    rng = np.random.default_rng(0)
    tickers = {"005930": ("삼성전자", "반도체"), "000660": ("SK하이닉스", "반도체"), "105560": ("KB금융", "은행지주")}
    prices = []
    for t, (_, _) in tickers.items():
        close = 1000 * np.cumprod(1 + rng.normal(0, 0.01, len(days)))
        prices.append(pd.DataFrame({"date": days, "ticker": t, "close": close, "adj_close_naver": close,
                                    "shares": 1e6, "mktcap": close * 1e6, "value_traded": 1e9}))
    pd.concat(prices).to_parquet(d / "prices_kr.parquet")
    cons = pd.DataFrame([{"ticker": t, "name": n, "sector": s, "rebalance_date": pd.Timestamp("2026-09-30"),
                          "effective_from": pd.Timestamp("2026-10-01")} for t, (n, s) in tickers.items()])
    cons.to_parquet(d / "constituents_kr.parquet")
    daily = pd.concat([pd.DataFrame({"sector": s, "date": days, "index_cw": np.linspace(100, 130, len(days)),
                                     "index_ew": np.linspace(100, 90, len(days)),
                                     "per": np.where(np.arange(len(days)) < 50, np.nan, 12.0),
                                     "per_coverage": 1.0}) for s in ("반도체", "은행지주")])
    daily.to_parquet(d / "sector_daily_kr.parquet")
    pd.DataFrame({"sector": ["반도체", "은행지주"], "date": days[-1], "ret_1w": [0.05, -0.02], "ret_1m": [0.1, np.nan],
                  "ret_3m": [-0.1, 0.01], "ret_1w_ew": [0.04, -0.01], "ret_1m_ew": [0.08, 0.0], "ret_3m_ew": [-0.05, 0.02],
                  "value_traded_5d_vs_20d": [1.6, 0.9], "value_traded_1d_vs_20d": [2.0, 0.8],
                  "surge": [True, False]}).to_parquet(d / "sector_flow_kr.parquet")
    q = pd.DataFrame({"sector": "반도체", "quarter": ["2025Q1", "2025Q2", "2026Q3"], "revenue": 1e13, "profit": 2e12,
                      "profit_metric": "op_income", "net_income": 1e12, "complete": [True, True, False],
                      "revenue_yoy": 0.1, "profit_yoy": [0.2, np.nan, -0.1], "index_return": 0.05})
    q.to_parquet(d / "sector_quarterly_kr.parquet")
    pd.DataFrame({"sector": "반도체", "lag": range(-4, 5), "corr": np.linspace(-0.5, 0.5, 9), "n": 12,
                  "warning": "표본 12개"}).to_parquet(d / "sector_lag_kr.parquet")
    (d / "status_kr.json").write_text(json.dumps({"success": False, "problems": ["[차단] 테스트"],
                                                  "finished_at": "2026-12-03T07:40:00+00:00"}), encoding="utf-8")


@pytest.fixture
def site(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _write_data(data)
    out = tmp_path / "site"
    files = dashboard.build(out, data, CFG, now=datetime(2026, 12, 3, 17, 0, tzinfo=KST))
    return out, files


def _payload(html: str) -> dict:
    m = re.search(r"window\.DATA=(\{.*?\});SM\.", html, re.S)
    return json.loads(m.group(1).replace("<\\/", "</"))


def test_files_and_links(site):
    out, files = site
    assert (out / "index.html") in files and len(files) == 3
    assert (out / "assets" / "plotly.min.js").stat().st_size > 1_000_000
    html = (out / "index.html").read_text(encoding="utf-8")
    for href in re.findall(r'href="(sector/[^"]+)"', html):
        assert (out / unquote(href.split("#")[0])).exists()   # #sc-종목 은 그 페이지 안의 체크리스트 카드 위치


def test_status_header_shows_kst_and_failure(site):
    html = (site[0] / "index.html").read_text(encoding="utf-8")
    assert "2026-12-02 장 마감 종가" in html
    assert "2026-12-03 16:40" in html        # UTC 07:40 → KST 16:40
    assert "⚠ 실패" in html and "[차단] 테스트" in html
    assert "실적 수집 기록 없음" in html


def test_payload_is_valid_json_without_nan(site):
    html = (site[0] / "index.html").read_text(encoding="utf-8")
    d = _payload(html)
    assert [s["name"] for s in d["sectors"]] == ["반도체", "은행지주"]
    assert d["flow"][1]["cw"]["1M"] is None   # NaN → null
    assert "NaN" not in html.split("window.DATA=")[1]


def test_surge_badge_and_survivorship_note(site):
    html = (site[0] / "index.html").read_text(encoding="utf-8")
    assert "급증 업종: <b>1개</b>" in html
    assert "생존편향" in html and "은행지주" in html


def test_sector_page(site):
    html = (site[0] / "sector" / "반도체.html").read_text(encoding="utf-8")
    d = _payload(html)
    assert [s["name"] for s in d["top5"]] and len(d["top5"]) == 2
    assert abs(sum(r["share"] for r in d["share"]) - 1) < 1e-9
    assert len(d["lag"]) == 9 and d["lag"][-1]["lag"] == 4
    assert [b["complete"] for b in d["combo"]["q"]] == [True, True, False]
    assert d["combo"]["metric_label"] == "분기 영업이익"
    bank = (site[0] / "sector" / "은행지주.html").read_text(encoding="utf-8")
    assert "은행 실적은 2023년 3분기부터입니다." in bank
    assert "생존편향" in bank


def test_page_name_is_file_safe():
    assert dashboard.page_name("A/B:C") == "A_B_C.html"
    assert dashboard.sector_href("반도체") == "sector/%EB%B0%98%EB%8F%84%EC%B2%B4.html"


def test_company_stats_per_eps_and_returns():
    days = pd.bdate_range("2025-01-01", periods=300)
    adj = pd.DataFrame({"date": days, "ticker": "A", "close": 100.0, "adj_close": np.linspace(50, 100, 300),
                        "mktcap": 1e12, "shares": 1e7})
    adj = pd.concat([adj, adj.assign(ticker="B"), adj.assign(ticker="C")])
    mem = pd.DataFrame({"ticker": ["A", "B", "C"], "name": ["가", "나", "다"]})
    ttm = pd.DataFrame({"ticker": ["A", "B"], "ttm_ni": [1e11, -5e10], "ttm_end": days[-1]})
    s = dashboard.company_stats(mem, adj, ttm, days[-1]).set_index("ticker")
    assert s.loc["A", "per"] == pytest.approx(10.0)
    assert s.loc["A", "eps"] == pytest.approx(1e4)
    assert np.isnan(s.loc["B", "per"]) and s.loc["B", "eps"] < 0    # 적자: PER 없음, EPS 음수
    assert np.isnan(s.loc["C", "ttm_ni"])                            # 실적 없음
    assert s.loc["A", "ret_1y"] == pytest.approx(100 / adj["adj_close"].iloc[-253] - 1)
    mean, median, n = dashboard.avg_per(s)
    assert (mean, median, n) == (pytest.approx(10.0), pytest.approx(10.0), 1)
    assert "적자" in dashboard.valuation_table(s.reset_index())
    assert "<svg" in dashboard.price_table(s.reset_index())


def test_latest_ttm_respects_filing_date():
    q = ["2025Q1", "2025Q2", "2025Q3", "2025Q4", "2026Q1"]
    earn = pd.DataFrame({"ticker": "A", "quarter": q, "net_income": [1.0, 2.0, 3.0, 4.0, 5.0],
                         "period_end": pd.PeriodIndex(q, freq="Q").end_time.normalize(),
                         "filed": pd.to_datetime(["2025-05-15", "2025-08-14", "2025-11-14", "2026-03-10", "2026-05-15"])})
    assert dashboard.latest_ttm(earn, pd.Timestamp("2026-05-01"))["ttm_ni"].item() == 10.0   # 1분기 실적 공시 전
    assert dashboard.latest_ttm(earn, pd.Timestamp("2026-05-20"))["ttm_ni"].item() == 14.0


def test_overview_cards_show_per(site):
    html = (site[0] / "index.html").read_text(encoding="utf-8")
    assert "PER 12.0배" in html and "기업 평균" in html


# ---------------------------------------------------------------- 우선주·추정치

def test_find_preferred():
    from sector_monitor import universe
    listing = pd.DataFrame({"ticker": ["005930", "005935", "005380", "005385", "005387", "005389", "00088K", "000880", "005931"],
                            "name": ["삼성전자", "삼성전자우", "현대차", "현대차우", "현대차2우B", "현대차3우B", "한화3우B", "한화", "삼성전자스팩"]})
    got = universe.find_preferred({"005930": "삼성전자", "005380": "현대차", "000880": "한화"}, listing)
    assert dict(zip(got["pref"], got["ticker"])) == {"005935": "005930", "005385": "005380", "005387": "005380",
                                                     "005389": "005380", "00088K": "000880"}


def test_company_caps_adds_preferred():
    from sector_monitor import metrics
    d = pd.Timestamp("2026-12-02")
    prices = pd.DataFrame({"date": d, "ticker": ["005930", "005935", "000660"],
                           "mktcap": [100.0, 10.0, 50.0], "shares": [5.0, 1.0, 2.0]})
    prefs = pd.DataFrame({"ticker": ["005930"], "pref": ["005935"], "pref_name": ["삼성전자우"]})
    c = metrics.company_caps(prices, prefs).set_index("ticker")
    assert "005935" not in c.index
    assert c.loc["005930", "mktcap_total"] == 110 and c.loc["005930", "shares_total"] == 6
    assert c.loc["000660", "mktcap_total"] == 50


def test_naver_consensus_parse():
    from sector_monitor.sources import naver_consensus as nc
    integ = {"totalInfos": [{"code": "cnsEps", "value": "45,487원"}, {"code": "cnsPer", "value": "4.43배"}],
             "consensusInfo": {"priceTargetMean": "458,182"}}
    col = lambda k, cns: {"key": k, "title": k, "isConsensus": "Y" if cns else "N"}
    annual = {"financeInfo": {"trTitleList": [col("202412", 0), col("202512", 0), col("202612", 1)],
              "rowList": [{"title": "당기순이익", "columns": {"202412": {"value": "344,514"}, "202512": {"value": "452,068"},
                                                          "202612": {"value": "3,067,352"}}},
                          {"title": "지배주주순이익", "columns": {"202612": {"value": "-"}}}]}}
    quarter = {"financeInfo": {"trTitleList": [col("202609", 0), col("202612", 1)],
               "rowList": [{"title": "당기순이익", "columns": {"202612": {"value": "1,003,778"}}}]}}
    r = nc.parse(integ, annual, quarter)
    assert r["eps_e"] == 45487 and r["per_e_naver"] == 4.43 and r["target_price"] == 458182
    assert r["fy"] == "2026" and r["prev_fy"] == "2025"
    assert r["ni_e"] == 3_067_352 * 1e8 and r["ni_prev"] == 452_068 * 1e8
    assert r["nq"] == "2026Q4" and r["nq_ni_e"] == 1_003_778 * 1e8
    empty = nc.parse({"totalInfos": [{"code": "cnsEps", "value": "N/A"}]}, {}, {})
    assert np.isnan(empty["eps_e"]) and empty["fy"] is None


def test_forward_fields_and_stale_next_quarter():
    days = pd.bdate_range("2026-01-01", periods=30)
    adj = pd.DataFrame({"date": days, "ticker": "A", "close": 100.0, "adj_close": 100.0, "mktcap": 1000.0, "shares": 10.0})
    adj = pd.concat([adj, adj.assign(ticker="B")])
    mem = pd.DataFrame({"ticker": ["A", "B"], "name": ["가", "나"]})
    caps = pd.DataFrame({"ticker": ["A", "B"], "mktcap_total": [1200.0, 1000.0], "shares_total": [12.0, 10.0]})
    cns = pd.DataFrame({"ticker": ["A", "B"], "fy": ["2026", "2026"], "eps_e": [20.0, -5.0], "ni_e": [240.0, -50.0],
                        "ni_prev": [120.0, 10.0], "nq": ["2026Q4", "2026Q3"], "nq_ni_e": [60.0, 1.0]})
    ttm = pd.DataFrame({"ticker": ["A"], "ttm_ni": [120.0], "ttm_end": days[-1]})
    s = dashboard.company_stats(mem, adj, ttm, days[-1], caps, cns, {"A": "2026Q3", "B": "2026Q3"}).set_index("ticker")
    assert s.loc["A", "per"] == pytest.approx(10.0)      # 1200 / 120 (우선주 포함 시총)
    assert s.loc["A", "eps"] == pytest.approx(10.0)      # 120 / 12주
    assert s.loc["A", "per_e"] == pytest.approx(5.0)     # 100원 / 예상 EPS 20원
    assert s.loc["A", "ni_e_growth"] == pytest.approx(1.0)
    assert s.loc["A", "nq"] == "2026Q4" and s.loc["A", "nq_ni_e"] == 60
    assert s.loc["B", "nq"] is None                      # 이미 실적이 나온 분기의 추정치는 버림
    assert np.isnan(s.loc["B", "per_e"])                 # 적자 예상
    fwd, cov = dashboard.sector_forward_per(s.reset_index())
    # 업종 합산은 적자 예상 기업도 포함(최근 4분기 업종 PER과 같은 규칙)
    assert fwd == pytest.approx(2200 / (240 - 50)) and cov == pytest.approx(1.0)


# ---------------------------------------------------------------- 강조(하이라이트)

@pytest.mark.parametrize("per,per_e,ni,eps_e,kind", [
    (10.0, 6.0, 1.0, 1.0, "up"),            # 예상 PER 40% 낮음 → 이익 증가 기대
    (10.0, 13.5, 1.0, 1.0, "down"),         # 35% 높음 → 이익 감소 우려
    (10.0, 8.0, 1.0, 1.0, None),            # 20% 차이 → 강조 안 함
    (np.nan, 12.0, -1.0, 1.0, "turn_up"),   # 적자 → 흑자 예상
    (10.0, np.nan, 1.0, -1.0, "turn_down"), # 흑자 → 적자 예상
    (np.nan, np.nan, np.nan, np.nan, None), # 실적·추정치 없음
])
def test_per_gap(per, per_e, ni, eps_e, kind):
    k, _ = dashboard.per_gap({"per": per, "per_e": per_e, "ttm_ni": ni, "eps_e": eps_e})
    assert k == kind



def test_per_gap_shows_earnings_growth():
    # 지금 PER 10 → 예상 5: 이익이 두 배 → +100%, 예상 20: 이익 반토막 → −50%
    assert dashboard.per_gap({"per": 10.0, "per_e": 5.0, "ttm_ni": 1.0, "eps_e": 1.0})[1] == pytest.approx(1.0)
    assert dashboard.per_gap({"per": 10.0, "per_e": 20.0, "ttm_ni": 1.0, "eps_e": 1.0})[1] == pytest.approx(-0.5)


def test_gap_lists_order_and_low_base():
    def row(t, per, per_e):
        return {"ticker": t, "name": t, "per": per, "per_e": per_e, "ttm_ni": 1.0, "eps_e": 1.0}
    rows = [row("A", 10.0, 6.0), row("B", 150.0, 30.0), row("C", 10.0, 20.0), row("D", 10.0, 14.0)]
    out = dashboard.gap_lists([(r, *dashboard.per_gap(r), None) for r in rows])
    assert out.index(">B<") < out.index(">A<")       # 증가율 큰 순(+400% → +67%)
    assert out.index(">C<") < out.index(">D<")       # 감소율 큰 순(−50% → −29%)
    assert "+400%" in out and "-50%" in out
    assert out.count("저이익 기저") == 1 and out.index(">B<") < out.index("저이익 기저") < out.index(">A<")

def test_dedupe_merges_sectors():
    r = {"ticker": "036930", "name": "주성엔지니어링"}
    out = dashboard._dedupe([(r, "up", -0.48, "반도체"), (r, "up", -0.48, "반도체소부장")])
    assert len(out) == 1 and out[0][3] == ["반도체", "반도체소부장"]


def test_highlight_sections_rendered(site):
    ov = (site[0] / "index.html").read_text(encoding="utf-8")
    assert "이익 전망 변화와 수주 (전체 업종)" in ov
    sec = (site[0] / "sector" / "반도체.html").read_text(encoding="utf-8")
    assert "이익 전망 변화" in sec
    # 업종 대비 저평가·고평가 목록과 열은 스크리닝 결과로 바뀌었다(README 결정 30)
    for html in (ov, sec):
        assert "저평가" not in html and "고평가" not in html and 'id="rel-lists"' not in html


# ---------------------------------------------------------------- 공시·코멘트

CONTRACT = ("HD현대중공업/단일판매ㆍ공급계약 체결(자율공시)/(2026.11.16) 1. 판매ㆍ공급계약 구분 공사수주 - 세부내용 LPGC 4척 "
            "2. 계약내역 계약금액(원) 272,100,000,000 최근매출액(원) 17,580,600,000,000 매출액대비(%) 1.55 대규모법인여부 해당 "
            "3. 계약상대 오세아니아 소재 선사 - 회사와의 관계 - 4. 판매ㆍ공급지역 오세아니아 5. 계약기간 시작일 2026-11-13 "
            "종료일 2029-09-30 6. 주요 계약조건 7. 계약(수주)일 2026-11-13 8. 기타")
CORRECTION = ("1. 정정관련 공시서류 단일판매 공급계약 체결 2. 정정관련 공시서류제출일 2026-12-03 3. 정정사유 단순기재 오류 "
              "4. 정정사항 정정항목 정정전 정정후 7. 계약(수주)일자 2025-12-02 2026-12-02 - 단일판매ㆍ공급계약 체결 "
              "1. 판매ㆍ공급계약 구분 공사수주 - 체결계약명 태양광발전사업 설계·조달·시공 2. 계약내역 계약금액(원) 150,000,000,000 "
              "최근매출액(원) 3,664,150,568,020 매출액대비(%) 4.09 3. 계약상대 해남희망에너지(주) - 회사와의 관계 - "
              "4. 판매ㆍ공급지역 대한민국 5. 계약기간 시작일 2026-12-02 종료일 2028-12-30 7. 계약(수주)일자 2026-12-02 8. 공시유보")
SSD = ("1. 판매ㆍ공급계약 내용 기업용 SSD 컨트롤러 공급 2. 계약내역 조건부 계약여부 미해당 확정 계약금액 46,504,552,000 "
       "계약금액 총액(원) 46,504,552,000 최근 매출액(원) 92,419,333,233 매출액 대비(%) 50.32 3. 계약상대방 해외 Nand Flash "
       "Memory 제조사 - 최근 매출액(원) - - 주요사업 - 4. 판매ㆍ공급지역 해외 5. 계약기간 시작일 2026-05-28 종료일 2027-01-28")


def test_parse_contract_variants():
    from sector_monitor import disclosures as ds
    a = ds.parse_contract(CONTRACT)
    assert a["contract_amt"] == 272_100_000_000 and a["sales_ratio"] == 1.55
    assert a["contract_desc"] == "LPGC 4척" and a["counterparty"] == "오세아니아 소재 선사"
    assert a["region"] == "오세아니아" and a["contract_date"] == "2026-11-13" and a["contract_end"] == "2029-09-30"
    b = ds.parse_contract(CORRECTION)          # 정정 전/후 표의 '정정 전' 날짜(2025-12-02)를 읽으면 안 됨
    assert b["contract_date"] == "2026-12-02" and b["contract_desc"].startswith("태양광") and b["sales_ratio"] == 4.09
    assert ds.original_filed(CORRECTION) == "2026-12-03"
    c = ds.parse_contract(SSD)
    assert c["contract_desc"] == "기업용 SSD 컨트롤러 공급" and c["counterparty"] == "해외 Nand Flash Memory 제조사"
    assert c["contract_amt"] == 46_504_552_000 and c["sales_ratio"] == 50.32


@pytest.mark.parametrize("name,cat", [
    ("단일판매ㆍ공급계약체결(자율공시)", "수주"), ("[기재정정]단일판매ㆍ공급계약체결", "수주"),
    ("연결재무제표기준영업(잠정)실적(공정공시)", "실적"), ("주요사항보고서(자기주식취득결정)", "자사주"),
    ("현금ㆍ현물배당결정", "배당"), ("임원ㆍ주요주주특정증권등소유상황보고서", None), ("분기보고서 (2026.09)", None),
])
def test_classify_disclosure(name, cat):
    from sector_monitor import disclosures as ds
    assert ds.classify(name) == cat


def test_dedupe_corrections_and_new_orders():
    from sector_monitor import disclosures as ds
    T_ = pd.Timestamp
    df = pd.DataFrame([
        {"rcept_no": "20261203800125", "ticker": "272210", "rcept_dt": T_("2026-12-03"), "category": "수주", "correction": False,
         "orig_filed": None, "counterparty": "해남", "report_nm": "단일판매ㆍ공급계약체결", "contract_date": "2025-12-02"},
        {"rcept_no": "20261203800147", "ticker": "272210", "rcept_dt": T_("2026-12-03"), "category": "수주", "correction": True,
         "orig_filed": "2026-12-03", "counterparty": "해남", "report_nm": "[기재정정]단일판매ㆍ공급계약체결", "contract_date": "2026-12-02"},
        {"rcept_no": "20261130800843", "ticker": "272210", "rcept_dt": T_("2026-11-30"), "category": "수주", "correction": True,
         "orig_filed": "2020-12-31", "counterparty": "국방과학연구소", "report_nm": "[기재정정]단일판매ㆍ공급계약체결", "contract_date": "2020-12-31"},
    ])
    out = ds.dedupe_corrections(df)
    assert list(out["rcept_no"]) == ["20261203800147", "20261130800843"]
    last = T_("2026-12-02")
    assert [dashboard.is_order(r, last) for _, r in out.iterrows()] == [True, False]   # 옛 계약 정정은 새 수주 아님
    badges = dashboard.disclosure_badges(out, last)
    assert "수주 1" in badges["272210"]


def test_commentary_rules():
    from sector_monitor import commentary as c
    assert "아직 조정 구간" in c.trend(0.10, -0.06, -0.35)
    assert "상승 흐름" in c.trend(0.01, 0.02, 0.15)
    assert "상위 10%" in c.volatility(0.9, 0.5, 0.90)
    assert "잠잠" in c.volatility(0.2, 0.3, 0.1)
    assert "급증" in c.volume(1.6) and c.volume(1.0) is None
    v = c.valuation(8.9, 34.6, 6.0)
    assert "3년 중간값(34.6배)보다 낮습니다" in v and "이익이 늘 것" in v
    assert "57% 낮은" in c.drawdown(-0.57, -0.49)
    flow = pd.DataFrame({"sector": ["A", "B"], "ret_1w": [0.1, -0.02], "ret_3m": [-0.2, -0.3],
                         "vol_20d": [0.9, 0.3], "vol_rank_1y": [0.95, 0.4], "value_traded_5d_vs_20d": [1.6, 1.0]})
    m = " ".join(c.market_comment(flow))
    assert "2개 업종 중 1개가 올랐" in m and "A(연 90%)" in m and "거래대금 급증 업종: A(1.6배)" in m


def test_volatility_rank():
    from sector_monitor import metrics
    rng = np.random.default_rng(1)
    calm = rng.normal(0, 0.005, 300)
    wild = rng.normal(0, 0.03, 20)
    vol, med, rank = metrics.volatility(pd.Series(np.r_[calm, wild]))
    assert vol > med and rank == 1.0
