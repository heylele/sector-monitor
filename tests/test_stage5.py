"""실적 프리뷰(README 결정 29): WiseReport 응답 읽기, IR·잠정실적 공시, 발표 예정일, 서프라이즈, 화면."""
import math
from datetime import datetime

import pandas as pd
import pytest

from sector_monitor import daily, dashboard, preview
from sector_monitor.disclosures import is_earnings_ir, parse_ir
from sector_monitor.settings import KST
from sector_monitor.sources import wisereport
from test_stage3 import CFG, _write_data

EOK = 1e8


# ---------------------------------------------------------------- WiseReport 응답 읽기

def test_parse_quarters_keeps_estimates_only():
    js = {"JsonData": [
        {"YYMM": "2026.09(A)", "SALES": "1,952,532.1", "OP": "1,074,404.8", "NP": "752,081.3", "EPS": "11,312"},
        {"YYMM": "2026.12(E)", "SALES": "2,197,374.5", "OP": "1,287,938.6", "NP": "1,011,577.1", "EPS": "15,215"},
        {"YYMM": "2027.03(E)", "SALES": "", "OP": "14,574.4", "NP": "9,878.5", "EPS": ""},   # 은행: 매출 없음
        {"YYMM": "2027.06(E)", "SALES": "", "OP": "", "NP": "", "EPS": ""},                   # 추정치 없음 → 뺀다
    ]}
    q = wisereport.parse_quarters(js)
    assert [x["quarter"] for x in q] == ["2026Q4", "2027Q1"]
    assert q[0]["yymm"] == "202612"
    assert q[0]["op_e"] == pytest.approx(1_287_938.6 * EOK)
    assert math.isnan(q[1]["rev_e"]) and q[1]["ni_e"] == pytest.approx(9_878.5 * EOK)


def test_parse_trend_zero_is_missing():
    js = {"JsonData": [
        {"ACC_CD": "121500", "VAL1": 840.0, "VAL2": 840.0, "VAL3": 850.0, "VAL4": 946.0, "VAL5": 0.0},
        {"ACC_CD": "122710", "VAL1": 674.0, "VAL2": None, "VAL3": 674.0, "VAL4": 781.0, "VAL5": 0.0},
        {"ACC_CD": "312000", "VAL1": 709.9},   # EPS 는 쓰지 않음
    ]}
    t = wisereport.parse_trend(js)
    assert t["op_1m"] == pytest.approx(850 * EOK) and t["op_3m"] == pytest.approx(946 * EOK)
    assert math.isnan(t["op_1y"]) and math.isnan(t["ni_1w"])
    assert t["ni_now"] == pytest.approx(674 * EOK)
    assert not any(k.startswith("eps") for k in t)


SURPRISE_JS = {"tableData": {
    "tableData": [
        {"QTR": "분기실적(A)", "FY_2": "1,246.9", "FY_2_S": "2026/05/13", "FY_1": "956.9", "FY_1_S": "2026/08/12",
         "FY0": "465.3", "FY0_S": "2026/11/09", "FY1": ""},
        {"QTR": "발표직전(E)", "FY_2": "1,029.0", "FY_1": "", "FY0": "840.0", "FY1": "674.0"},
        {"QTR": "1개월전(E)", "FY_2": "1,215.0", "FY_1": "1,222.0", "FY0": "897.0", "FY1": "674.0"},
        {"QTR": "3개월전(E)", "FY_2": "", "FY_1": "1,222.0", "FY0": "", "FY1": ""},
    ],
    "tableHeaderData": [{"CNS_FY_2": "2026/03", "CNS_FY_1": "2026/06", "CNS_FY0": "2026/09", "CNS_FY1": "2026/12"}]}}


def test_parse_surprise():
    s = wisereport.parse_surprise(SURPRISE_JS, "op")
    assert [x["quarter"] for x in s] == ["2026Q1", "2026Q2", "2026Q3"]   # 아직 발표 전인 2026Q4(FY1)는 없음
    q3 = s[2]
    assert q3["announced"] == "2026-11-09" and q3["actual"] == pytest.approx(465.3 * EOK)
    assert q3["est_pre"] == pytest.approx(840 * EOK) and math.isnan(q3["est_3m"])
    assert math.isnan(s[1]["est_pre"])   # 발표 직전 컨센서스가 비어 있는 분기
    assert preview.surprise_pct(q3["actual"], q3["est_pre"]) == pytest.approx(465.3 / 840 - 1)


ANALYST_HTML = """
<th scope="col" class="line">PER<span class="span-sub">(배)</span></th> <th class="noline-right" scope="col">추정기관수</th> </tr>
<tr> <td class="cUp"> <b>4.00</b> </td> <td>458,182</td> <td>45,487</td> <td>4.42</td> <td>22</td> </tr>
<table class="gHead01 all-width" id="cTB24"><thead><tr><th>제공처</th></tr></thead><tbody>
<tr> <td scope="row">미래에셋</td> <td>26/12/02</td> <td>400,000</td> <td>380,000</td> <td><span>5.26</span></td>
 <td title="매수">매수</td> <td title="매수">매수</td> </tr>
<tr> <td scope="row">다올투자</td> <td>26/11/24</td> <td>300,000</td> <td>585,000</td> <td><span>-48.72</span></td>
 <td title="BUY">Trading Buy</td> <td title="BUY">BUY</td> </tr>
<tr> <td scope="row">유안타</td> <td>26/09/01</td> <td>690,000</td> <td>600,000</td> <td><span>15.0</span></td>
 <td>Hold</td> <td>Buy</td> </tr>
</tbody></table>"""


def test_parse_analyst_and_summary():
    summ, brokers = wisereport.parse_analyst(ANALYST_HTML)
    assert summ == {"opinion_mean": 4.0, "target_mean": 458182.0, "n_inst": 22.0}
    assert [b["broker"] for b in brokers] == ["미래에셋", "다올투자", "유안타"]
    assert brokers[0]["date"] == "2026-12-02" and brokers[1]["prev_target"] == 585000
    a = preview.analyst_summary(summ, brokers, "2026-12-04")
    assert (a["n_buy"], a["n_hold"], a["n_sell"]) == (2, 1, 0)
    assert (a["n_raise"], a["n_cut"]) == (1, 1)   # 유안타 상향은 30일보다 오래됨


def test_parse_analyst_empty_page():
    summ, brokers = wisereport.parse_analyst("<html>최근3개월이내에제시된의견이없습니다</html>")
    assert brokers == [] and math.isnan(summ["target_mean"])


@pytest.mark.parametrize("op,group", [("매수", "매수"), ("Trading Buy", "매수"), ("STRONG BUY", "매수"), ("Outperform", "매수"),
                                      ("중립", "중립"), ("HOLD", "중립"), ("MarketPerform", "중립"), ("Underperform", "매도"),
                                      ("Reduce", "매도"), ("Not Rated", "기타"), (None, "기타")])
def test_opinion_group(op, group):
    assert wisereport.opinion_group(op) == group


# ---------------------------------------------------------------- 공시: IR·잠정실적

def test_parse_ir_two_layouts():
    a = parse_ir("1. 일시 및 장소 일시 2026-10-29 14:00 장소 x 2. 참가 대상자 y 3. 개최목적 2026년 3분기 경영실적 발표 4. 개최방법 컨퍼런스콜")
    assert a == {"ir_date": "2026-10-29", "ir_purpose": "2026년 3분기 경영실적 발표", "ir_earnings": True}
    b = parse_ir("1. 일시 행사일 시간(현지시간) 시작일 종료일 2026-11-26 2026-11-26 10:00 2. 장소 서울 3. 대상자 x "
                 "4. 실시목적 국내 NDR : 당사 이해 증진 5. 실시방법 1:1")
    assert b["ir_date"] == "2026-11-26" and b["ir_earnings"] is False


@pytest.mark.parametrize("purpose,yes", [
    ("2026년 3분기 경영실적 발표", True), ("2026년 3분기 실적설명회", True), ("'26.3분기 실적 발표", True),
    ("2026년 3분기 (잠정)경영실적 발표", True), ("2026년 3분기 기업설명회", True),
    ("2026년 3분기 경영실적 NDR", False), ("최근 경영실적 등 주요 관심사항 설명", False),
    ("해외지역 방문 IR (Non-Deal Roadshow) 실시", False), (None, False)])
def test_is_earnings_ir(purpose, yes):
    assert is_earnings_ir(purpose) is yes


def test_prelim_prefers_consolidated():
    items = [{"rcept_dt": "20260105", "report_nm": "영업(잠정)실적(공정공시)"},          # 월별 판매 실적
             {"rcept_dt": "20260129", "report_nm": "연결재무제표기준영업(잠정)실적(공정공시)"},
             {"rcept_dt": "20260128", "report_nm": "[기재정정]연결재무제표기준영업(잠정)실적(공정공시)"},
             {"rcept_dt": "20260110", "report_nm": "영업실적등에대한전망(공정공시)"}]
    assert preview.first_prelim(items) == "20260129"
    assert preview.first_prelim(items[:1]) == "20260105"   # 별도만 내는 회사
    assert preview.first_prelim([]) is None


def test_dates_from_sources():
    surp = pd.DataFrame({"ticker": ["A", "A"], "quarter": ["2026Q3", "2026Q3"], "account": ["op", "ni"],
                         "announced": pd.to_datetime(["2026-10-28", "2026-10-28"])})
    disc = pd.DataFrame({"ticker": ["A", "A", "B"], "category": "실적",
                         "rcept_dt": pd.to_datetime(["2026-11-03", "2026-10-28", "2026-11-10"]),
                         "report_nm": ["영업(잠정)실적(공정공시)", "연결재무제표기준영업(잠정)실적(공정공시)",
                                       "영업(잠정)실적(공정공시)"]})
    d = preview.dates_from_sources(surp, disc)
    a = d[d["ticker"] == "A"]
    assert len(a[a["source"] == "FnGuide"]) == 1
    assert list(a[a["source"] == "DART 잠정"]["announced"]) == [pd.Timestamp("2026-10-28")]   # 11-03 별도(월별) 제외
    assert d[d["ticker"] == "B"]["quarter"].tolist() == ["2026Q3"]


# ---------------------------------------------------------------- 예정일

def _earn(rows):
    return pd.DataFrame(rows, columns=["ticker", "quarter", "filed"]).assign(filed=lambda x: pd.to_datetime(x["filed"]))


def test_calendar_estimate_from_last_year_same_weekday():
    dates = pd.DataFrame({"ticker": ["A", "A"], "quarter": ["2025Q4", "2026Q3"], "source": ["DART 잠정", "FnGuide"],
                          "announced": pd.to_datetime(["2026-01-08", "2026-10-08"])})
    earn = _earn([("A", "2025Q4", "2026-03-10")])   # 사업보고서보다 잠정실적 날짜가 우선
    c = preview.build_calendar(["A"], dates, earn, pd.DataFrame(), "2026-12-04").iloc[0]
    assert c["quarter"] == "2026Q4" and c["kind"] == "추정"
    assert c["date"] == pd.Timestamp("2027-01-07") and c["date"].weekday() == pd.Timestamp("2026-01-08").weekday()


def test_calendar_fnguide_beats_other_sources_and_deadline_cap():
    dates = pd.DataFrame({"ticker": ["A", "A", "A", "B"], "quarter": ["2025Q4", "2025Q4", "2026Q3", "2026Q3"],
                          "source": ["DART 잠정", "FnGuide", "FnGuide", "FnGuide"],
                          "announced": pd.to_datetime(["2026-01-05", "2026-01-29", "2026-10-29", "2026-11-10"])})
    earn = _earn([("B", "2025Q4", "2026-06-02")])   # 정정 보고서처럼 기한보다 늦은 날짜
    cal = preview.build_calendar(["A", "B", "C"], dates, earn, pd.DataFrame(), "2026-12-04").set_index("ticker")
    assert cal.loc["A", "date"] == pd.Timestamp("2027-01-28")
    assert cal.loc["B", "date"] == pd.Timestamp("2027-03-31") and "제출기한" in cal.loc["B", "basis"]
    assert cal.loc["C", "quarter"] == "2026Q3"   # 기록이 하나도 없으면 지난 분기
    assert cal.loc["C", "date"] == pd.Timestamp("2026-11-14")


def test_calendar_confirmed_by_earnings_ir():
    dates = pd.DataFrame({"ticker": ["A", "A"], "quarter": ["2025Q4", "2026Q3"], "source": "FnGuide",
                          "announced": pd.to_datetime(["2026-01-28", "2026-10-28"])})
    disc = pd.DataFrame({"ticker": "A", "category": "IR",
                         "rcept_dt": pd.to_datetime(["2026-10-20", "2027-01-12", "2027-01-13"]),
                         "ir_date": ["2026-10-28", "2027-01-27", "2027-01-20"],
                         "ir_purpose": ["2026년 3분기 경영실적 발표", "2026년 4분기 경영실적 발표", "해외 NDR"]})
    c = preview.build_calendar(["A"], dates, _earn([]), disc, "2027-01-14").iloc[0]
    assert (c["kind"], c["date"]) == ("확정", pd.Timestamp("2027-01-27"))   # 3분기 IR·NDR 은 무시
    after = preview.build_calendar(["A"], dates, _earn([]), disc, "2027-01-28").iloc[0]
    assert after["kind"] == "추정"   # 행사일이 지나면 확정 표시를 쓰지 않는다


# ---------------------------------------------------------------- 서프라이즈·변화

@pytest.mark.parametrize("actual,est,cls", [(105, 100, "beat"), (104.9, 100, "inline"), (95, 100, "miss"),
                                            (-50, -100, "beat"), (10, 0, None), (10, math.nan, None)])
def test_surprise_class(actual, est, cls):
    assert preview.surprise_class(preview.surprise_pct(actual, est)) == cls


def test_direction():
    assert [preview.direction(preview.change(n, p)) for n, p in ((103, 100), (100.5, 100), (90, 100), (1, math.nan))] == \
        ["up", "flat", "down", None]


def _view():
    asof = pd.Timestamp("2026-12-03")
    cns = pd.DataFrame([
        {"asof": asof, "ticker": "005930", "quarter": "2026Q4", "rev_e": 2e14, "op_e": 1.1e14, "ni_e": 9e13,
         "op_1m": 1e14, "op_3m": 1.2e14, "ni_1m": 9e13, "ni_3m": 9e13},
        {"asof": asof, "ticker": "005930", "quarter": "2027Q1", "rev_e": 2.1e14, "op_e": 1.2e14, "ni_e": 1e14},
        {"asof": asof, "ticker": "105560", "quarter": "2026Q4", "rev_e": math.nan, "op_e": 1.4e12, "ni_e": 1e12,
         "op_1m": 1.4e12, "op_3m": 1.4e12, "ni_1m": 1e12, "ni_3m": 1.1e12}])
    surp = pd.DataFrame([
        {"ticker": "005930", "quarter": "2026Q3", "account": "op", "actual": 1.07e14, "est_pre": 1e14,
         "announced": pd.Timestamp("2026-11-25")},
        {"ticker": "005930", "quarter": "2026Q2", "account": "op", "actual": 8e13, "est_pre": 1e14,
         "announced": pd.Timestamp("2026-07-07")},
        {"ticker": "105560", "quarter": "2026Q3", "account": "op", "actual": 2e12, "est_pre": 1e12,
         "announced": pd.Timestamp("2026-11-28")},
        {"ticker": "105560", "quarter": "2026Q3", "account": "ni", "actual": 1.01e12, "est_pre": 1e12,
         "announced": pd.Timestamp("2026-11-28")}])
    ana = pd.DataFrame([{"asof": asof, "ticker": "005930", "opinion_mean": 4.0, "target_mean": 2400.0, "n_inst": 22,
                         "n_brokers": 3, "n_buy": 2, "n_hold": 1, "n_sell": 0, "n_other": 0, "n_raise": 1, "n_cut": 0}])
    cal = pd.DataFrame({"ticker": ["005930", "105560", "000660"], "quarter": "2026Q4",
                        "date": pd.to_datetime(["2026-12-10", "2027-02-04", "2026-12-01"]),
                        "kind": ["확정", "추정", "추정"], "basis": ["IR 공시(12-01)", "작년", "작년"]})
    dates = pd.DataFrame({"ticker": ["000660"], "quarter": ["2026Q3"], "source": ["DART 잠정"],
                          "announced": pd.to_datetime(["2026-12-02"])})
    return {"cns": cns, "surp": surp, "analyst": ana, "cal": cal, "dates": dates}


def test_company_preview_and_lists():
    v = _view()
    metric_of = {"105560": "ni"}
    p = preview.company_preview(["005930", "105560", "000660"], v, metric_of, {"005930": 2000.0}).set_index("ticker")
    s = p.loc["005930"]
    assert s["est"] == 1.1e14 and s["chg_1m"] == pytest.approx(0.1) and s["chg_3m"] == pytest.approx(1.1 / 1.2 - 1)
    assert [x["cls"] for x in s["surprises"]] == ["beat", "miss"]
    assert s["upside"] == pytest.approx(0.2) and s["n_buy"] == 2
    b = p.loc["105560"]
    assert b["metric"] == "ni" and b["est"] == 1e12 and b["chg_3m"] == pytest.approx(1 / 1.1 - 1)
    assert [x["cls"] for x in b["surprises"]] == ["inline"]   # 은행은 순이익 기준(영업이익은 +100%지만 무시)
    assert math.isnan(p.loc["000660", "est"])

    up = preview.upcoming(p.reset_index(), "2026-12-03")
    assert up["ticker"].tolist() == ["005930"]
    rec = preview.recent_results(v, metric_of, ["005930", "105560", "000660"], "2026-12-03")
    assert rec["ticker"].tolist() == ["000660", "105560", "005930"]   # 최근 발표일 순
    assert rec.set_index("ticker").loc["000660", "cls"] is None       # FnGuide 집계 전
    assert rec.set_index("ticker").loc["105560", "metric"] == "ni"


# ---------------------------------------------------------------- 화면·자동 실행

@pytest.fixture
def site_with_preview(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _write_data(data)
    v = _view()
    v["cns"].to_parquet(data / preview.PATH_CNS.name)
    v["surp"].to_parquet(data / preview.PATH_SURP.name)
    v["analyst"].to_parquet(data / preview.PATH_ANALYST.name)
    v["cal"].to_parquet(data / preview.PATH_CAL.name)
    v["dates"].to_parquet(data / preview.PATH_DATES.name)
    out = tmp_path / "site"
    dashboard.build(out, data, CFG, now=datetime(2026, 12, 3, 17, 0, tzinfo=KST))
    return out


def test_overview_calendar(site_with_preview):
    html = (site_with_preview / "index.html").read_text(encoding="utf-8")
    assert "실적 발표 일정" in html and 'id="cal-up"' in html and 'id="cal-recent"' in html
    assert "12-10(목)" in html and 'class="tag conf"' in html
    assert 'class="tag beat"' in html and "상회 +7.0%" in html   # 삼성전자 3분기
    assert "집계 전" in html                                     # SK하이닉스: DART 잠정만 있음
    assert "실적 프리뷰 수집" in html


def test_sector_preview_table(site_with_preview):
    html = (site_with_preview / "sector" / "반도체.html").read_text(encoding="utf-8")
    assert 'id="companies"' in html and "26년 3분기 상회 +7.0%" in html and "26년 2분기 하회 -20.0%" in html
    assert "▲ +10.0%" in html and "+20.0%" in html and "매수 2" in html
    bank = (site_with_preview / "sector" / "은행지주.html").read_text(encoding="utf-8")
    assert "순이익" in bank and "부합 +1.0%" in bank


def test_dashboard_without_preview_files(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _write_data(data)
    dashboard.build(tmp_path / "site", data, CFG, now=datetime(2026, 12, 3, 17, 0, tzinfo=KST))
    html = (tmp_path / "site" / "sector" / "반도체.html").read_text(encoding="utf-8")
    assert "실적 프리뷰 데이터가 아직 없습니다" in html


def test_daily_runs_preview_after_disclosures():
    names = [n for n, _ in daily.STEPS]
    assert names.index("공시 수집") < names.index("실적 프리뷰 수집") < names.index("대시보드 생성")
