"""스크리닝(투자 대가 체크리스트, README 결정 30): DART 재무상태표 읽기, 백필 계획, 기준별 판정, 화면."""
import copy
import math
from datetime import date, datetime

import pandas as pd
import pytest

from sector_monitor import dashboard, earnings, screening
from sector_monitor.screening import FAIL, LACK, NA, PASS
from sector_monitor.settings import KST
from sector_monitor.sources import dart
from test_stage3 import CFG, _write_data

SCFG = screening.load_config()


# ---------------------------------------------------------------- 설정

def test_config_validation():
    bad = copy.deepcopy(SCFG)
    bad["graham"]["per_max"] = "15배"
    with pytest.raises(ValueError, match="graham.per_max"):
        screening.validate_config(bad)
    bad = copy.deepcopy(SCFG)
    del bad["piotroski"]
    with pytest.raises(ValueError, match="piotroski"):
        screening.validate_config(bad)
    bad = copy.deepcopy(SCFG)
    bad["greenblatt"]["top_pct"] = 20
    with pytest.raises(ValueError, match="top_pct"):
        screening.validate_config(bad)


# ---------------------------------------------------------------- DART 재무상태표

def _row(sj, aid, nm, amt):
    return {"sj_div": sj, "account_id": aid, "account_nm": nm, "thstrm_amount": str(amt)}


def test_parse_fundamentals_and_debt():
    rows = [_row("BS", "ifrs-full_Assets", "자산총계", 1000), _row("BS", "ifrs-full_CurrentAssets", "유동자산", 400),
            _row("BS", "ifrs-full_Liabilities", "부채총계", 600), _row("BS", "ifrs-full_CurrentLiabilities", "유동부채", 200),
            _row("BS", "ifrs-full_Equity", "자본총계", 400), _row("BS", "-표준계정코드 미사용-", "단기차입금", 50),
            _row("BS", "-표준계정코드 미사용-", "유동성장기차입금", 20), _row("BS", "-표준계정코드 미사용-", "사채", 30),
            _row("BS", "-표준계정코드 미사용-", "사채할인발행차금", -2), _row("BS", "ifrs-full_LeaseLiabilities", "리스부채", 10),
            _row("CF", "ifrs-full_CashFlowsFromUsedInOperatingActivities", "영업활동현금흐름", 120),
            _row("CIS", "-표준계정코드 미사용-", "매출총이익", 300)]
    f = dart.parse_fundamentals(rows, "OFS")
    assert f["bs_assets"] == 1000 and f["bs_cur_liab"] == 200 and f["cf_cfo"] == 120 and f["is_gross_profit"] == 300
    assert f["bs_equity_owner"] == 400          # 별도 재무제표: 지배주주 자본 대신 자본총계
    assert f["bs_debt"] == 110                  # 차입금·사채·리스부채만(사채할인발행차금 제외)
    assert math.isnan(f["bs_cash"]) and f["fund_ok"] is True
    assert math.isnan(dart.parse_fundamentals([], "CFS")["bs_debt"])


def test_backfill_plan_only_current_and_recent():
    today = date(2026, 12, 4)
    assert earnings.needs_fundamentals(2020, "11011", today) and not earnings.needs_fundamentals(2019, "11011", today)
    assert earnings.needs_fundamentals(2025, "11014", today) and not earnings.needs_fundamentals(2024, "11014", today)
    corp = pd.DataFrame({"ticker": ["A", "OLD"], "corp_code": ["1", "2"], "acc_mt": [12, 12]})
    raw = pd.DataFrame([{"ticker": t, "bsns_year": 2025, "reprt_code": "11011", "status": "ok",
                         "checked_at": pd.Timestamp("2026-04-01"), "fund_ok": f} for t, f in (("A", None), ("OLD", None))]
                       + [{"ticker": "A", "bsns_year": 2024, "reprt_code": "11011", "status": "ok",
                           "checked_at": pd.Timestamp("2026-04-01"), "fund_ok": True}])
    needed = {"A": (2025, 2025), "OLD": (2025, 2025)}
    plan = earnings.kr_plan({**needed, "A": (2024, 2025)}, corp, raw, today, set(), fund_tickers={"A"})
    assert ("A", 2025, "11011") in plan                  # 재무상태표 없이 받은 보고서 → 다시 받음
    assert ("A", 2024, "11011") not in plan              # 이미 있음
    assert ("OLD", 2025, "11011") not in plan            # 지금 구성종목이 아니면 다시 받지 않음
    assert ("A", 2025, "11011") not in earnings.kr_plan(needed, corp, raw, today, set())   # fund_tickers 없으면 안 받음


# ---------------------------------------------------------------- 판정

ASOF = pd.Timestamp("2026-12-03")


def _fy(t, y, rev, op, ni, **bs):
    base = {"ticker": t, "bsns_year": y, "reprt_code": "11011", "status": "ok", "filed": pd.Timestamp(y + 1, 3, 15),
            "cum_revenue": rev, "cum_op_income": op, "cum_net_income": ni}
    return base, {"ticker": t, "bsns_year": y, "reprt_code": "11011", "period": "FY", "period_end": pd.Timestamp(y, 12, 31),
                  "filed": base["filed"], "fs_div": "CFS", **bs}


def _bs(assets, ca, liab, cl, ncl, eq, cash=50.0, ppe=300.0, debt=100.0, cfo=200.0, gp=400.0, cos=600.0):
    return {"bs_assets": assets, "bs_cur_assets": ca, "bs_liab": liab, "bs_cur_liab": cl, "bs_noncur_liab": ncl,
            "bs_equity_owner": eq, "bs_equity": eq, "bs_cash": cash, "bs_ppe": ppe, "bs_debt": debt, "cf_cfo": cfo,
            "is_gross_profit": gp, "is_cost_of_sales": cos}


def _data():
    raw, fund = [], []
    # A: 6년 흑자·꾸준한 성장, 재무 튼튼
    for i, y in enumerate(range(2019, 2026)):
        r, f = _fy("A", y, 1000 + 100 * i, 200 + 20 * i, 150 + 20 * i,
                   **_bs(1000 + 20 * i, 600 + 30 * i, 300, 200, 100 - 5 * i, 700 + 20 * i, gp=400 + 60 * i))
        raw.append(r)
        fund.append(f)
    # B: 2023년 적자, 이력 3년, 부채 많음
    for y, ni in ((2023, -50), (2024, 30), (2025, 40)):
        r, f = _fy("B", y, 500, 20, ni, **_bs(1000, 200, 800, 300, 500, 200, cfo=10, gp=50))
        raw.append(r)
        fund.append(f)
    # K: 은행 ROE 11~12%
    for y, ni, eq in ((2023, 110, 1000), (2024, 120, 1000), (2025, 125, 1050)):
        r, f = _fy("K", y, math.nan, math.nan, ni, **_bs(20000, math.nan, 19000, math.nan, math.nan, eq))
        raw.append(r)
        fund.append(f)
    raw = pd.DataFrame(raw)
    fund = pd.DataFrame(fund)
    earn = pd.DataFrame([{"ticker": t, "quarter": q, "period_end": pd.Period(q, "Q").end_time.normalize(),
                          "filed": pd.Timestamp("2026-11-14"), "op_income": op, "net_income": 1.0}
                         for t, op in (("A", 80.0), ("B", 5.0)) for q in ("2025Q4", "2026Q1", "2026Q2", "2026Q3")])
    prices = pd.DataFrame([{"date": pd.Timestamp(d), "ticker": t, "mktcap": 1.0, "shares": s}
                           for d in ("2024-12-30", "2025-12-30") for t, s in (("A", 100), ("B", 100 if d < "2025" else 120),
                                                                              ("K", 50))])
    stats = pd.DataFrame([
        {"ticker": "A", "name": "에이", "mktcap": 2000.0, "per": 2000 / 320, "ttm_ni": 320.0, "ni_e_growth": 0.12},
        {"ticker": "B", "name": "비", "mktcap": 900.0, "per": 900 / 40, "ttm_ni": 40.0, "ni_e_growth": math.nan},
        {"ticker": "K", "name": "은행", "mktcap": 600.0, "per": 600 / 125, "ttm_ni": 125.0, "ni_e_growth": 0.05}])
    return stats, raw, fund, earn, prices


def _screen(cfg=SCFG):
    stats, raw, fund, earn, prices = _data()
    return screening.screen(stats, {"A": "반도체", "B": "반도체", "K": "은행지주"}, raw, fund, earn, prices,
                            pd.DataFrame(), ASOF, cfg)


def _it(res, t, key):
    return next(i for i in res[t]["items"] + res[t]["fscore_items"] if i["key"] == key)


def test_good_company_passes_most():
    res = _screen()
    a = {i["key"]: i["status"] for i in res["A"]["items"]}
    assert a["per"] == PASS and a["pbr"] == FAIL            # PBR 2000/820 = 2.44
    assert a["current"] == PASS and a["no_loss"] == PASS and a["growth"] == PASS and a["margin_std"] == PASS
    assert a["debt"] == PASS                                  # 300 / 820
    assert a["roe"] == PASS and "25년" in _it(res, "A", "roe")["value"]
    assert a["peg"] == PASS and "증권사 예상" in _it(res, "A", "peg")["value"]   # 6.25 / 12 = 0.52
    assert a["magic"] == PASS and _it(res, "A", "magic")["value"].startswith("1위 / 2개")
    assert res["A"]["n_lack"] == 0 and res["A"]["n_pass"] + 1 == res["A"]["n_app"]   # PBR 하나만 미달


def test_weak_company_fail_and_lack():
    res = _screen()
    b = {i["key"]: i for i in res["B"]["items"]}
    assert b["no_loss"]["status"] == FAIL and "2023" in b["no_loss"]["value"]   # 적자가 있으면 기간이 짧아도 미달
    assert b["margin_std"]["status"] == LACK and "3년치" in b["margin_std"]["value"]
    assert b["growth"]["status"] == LACK                       # 2년 중 2년 증가, 기간 부족(5년 중 4년 필요)
    assert b["debt"]["status"] == FAIL and b["current"]["status"] == FAIL
    assert b["peg"]["status"] == LACK                          # 예상 증가율 없음, 3년 전 흑자 기록 없음
    assert b["magic"]["status"] == FAIL
    f = {i["key"]: i["status"] for i in res["B"]["fscore_items"]}
    assert f["f7"] == FAIL                                     # 주식수 100 → 120
    assert all(i["status"] != "" for i in res["B"]["items"])   # 빈칸 없음


def test_financial_only_per_pbr_roe():
    res = _screen()
    k = {i["key"]: i for i in res["K"]["items"]}
    assert res["K"]["financial"]
    assert k["per"]["status"] == PASS and k["pbr"]["status"] == PASS
    assert k["roe"]["status"] == PASS and "≥ 10%" in k["roe"]["rule"]   # 은행 기준 10%
    for key in ("per_x_pbr", "current", "no_loss", "debt", "margin_std", "growth", "peg", "magic", "fscore"):
        assert k[key]["status"] == NA
    assert res["K"]["n_app"] == 3 and not res["K"]["fscore_items"]


def test_thresholds_come_from_config():
    cfg = copy.deepcopy(SCFG)
    cfg["graham"]["pbr_max"] = 3.0
    cfg["financial"]["roe_min"] = 0.15
    res = _screen(cfg)
    assert _it(res, "A", "pbr")["status"] == PASS and _it(res, "K", "roe")["status"] == FAIL


@pytest.mark.parametrize("ttm_ni,eq,key,status", [(math.nan, 100.0, "per", LACK), (-5.0, 100.0, "per", FAIL),
                                                   (10.0, math.nan, "pbr", LACK), (10.0, -1.0, "pbr", FAIL)])
def test_missing_and_deficit(ttm_ni, eq, key, status):
    stats, raw, fund, earn, prices = _data()
    stats.loc[stats["ticker"] == "A", "ttm_ni"] = ttm_ni
    stats.loc[stats["ticker"] == "A", "per"] = 2000 / ttm_ni if ttm_ni and ttm_ni > 0 else math.nan
    fund.loc[(fund["ticker"] == "A") & (fund["bsns_year"] == 2025), "bs_equity_owner"] = eq
    res = screening.screen(stats, {"A": "반도체"}, raw, fund, earn, prices, pd.DataFrame(), ASOF, SCFG)
    assert _it(res, "A", key)["status"] == status
    assert _it(res, "A", "per_x_pbr")["status"] in (FAIL, LACK)


def test_piotroski_lack_vs_fail():
    lack = [{"status": PASS}] * 5 + [{"status": LACK}] * 2 + [{"status": FAIL}] * 2
    assert screening.piotroski_item(lack, 2025, 7)["status"] == LACK     # 5점 + 부족 2개 → 7점 될 수도 있음
    assert screening.piotroski_item([{"status": PASS}] * 4 + [{"status": FAIL}] * 5, 2025, 7)["status"] == FAIL
    assert screening.piotroski_item([{"status": PASS}] * 7 + [{"status": FAIL}] * 2, 2025, 7)["status"] == PASS


# ---------------------------------------------------------------- 화면

@pytest.fixture
def site_with_fund(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _write_data(data)
    # 테스트 데이터의 종목(삼성전자·SK하이닉스·KB금융)에 재무 데이터를 붙인다
    _, raw, fund, earn, _ = _data()
    ren = {"A": "005930", "B": "000660", "K": "105560"}
    for df in (raw, fund):
        df["ticker"] = df["ticker"].map(ren)
    raw.to_parquet(data / "earnings_raw_kr.parquet")
    fund.to_parquet(data / "fundamentals_kr.parquet")
    out = tmp_path / "site"
    dashboard.build(out, data, CFG, now=datetime(2026, 12, 3, 17, 0, tzinfo=KST))
    return out, data


def test_screening_rendered(site_with_fund):
    out, data = site_with_fund
    ov = (out / "index.html").read_text(encoding="utf-8")
    assert "<h2>스크리닝 결과</h2>" not in ov     # 첫 화면에서는 뺐다(README 결정 34)
    sec = (out / "sector" / "반도체.html").read_text(encoding="utf-8")
    assert 'id="screen"' in sec and 'id="sc-005930"' in sec and "종목별 체크리스트" in sec
    assert sec.index('id="members"') < sec.index('id="charts"') < sec.index('id="screening"')   # 스크리닝은 맨 뒤
    assert "투자 권유가 아닌 기준 점검 결과" in sec and "데이터 부족" in sec
    bank = (out / "sector" / "은행지주.html").read_text(encoding="utf-8")
    assert "해당 없음" in bank and "은행·금융지주는 적용하지 않음" in bank
    saved = pd.read_parquet(data / "screening_kr.parquet")
    assert set(saved["status"]) <= {PASS, FAIL, NA, LACK} and saved["value"].ne("").all()


def test_screening_without_fundamentals_shows_lack(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _write_data(data)
    dashboard.build(tmp_path / "site", data, CFG, now=datetime(2026, 12, 3, 17, 0, tzinfo=KST))
    sec = (tmp_path / "site" / "sector" / "반도체.html").read_text(encoding="utf-8")
    assert "<h2>스크리닝 결과</h2>" in sec and "데이터 부족" in sec
