"""2단계 테스트 (인터넷 없이 실행)."""
from datetime import date

import numpy as np
import pandas as pd
import pytest

from sector_monitor import earnings, metrics, settings
from sector_monitor.sources import dart

T = pd.Timestamp


# ---------------------------------------------------------------- 분기 배정

@pytest.mark.parametrize("end,q", [
    ("2026-01-25", "2025Q4"),   # 1월 말 결산 회사의 4분기 → 전년 4분기
    ("2025-04-27", "2025Q1"),
    ("2025-07-27", "2025Q2"),
    ("2025-10-26", "2025Q3"),
    ("2025-09-30", "2025Q3"),
    ("2025-05-31", "2025Q2"),   # 5월 결산 → 6월말이 더 가까움
])
def test_nearest_quarter(end, q):
    assert earnings.nearest_quarter(T(end)) == q


def test_fiscal_period_end():
    assert earnings.fiscal_period_end(2025, "11013") == T("2025-03-31")
    assert earnings.fiscal_period_end(2025, "11011") == T("2025-12-31")
    assert earnings.fiscal_period_end(2025, "11012", acc_mt=3) == T("2024-09-30")


# ---------------------------------------------------------------- DART 파싱

def _row(sj, aid, nm, amt, add=None):
    r = {"sj_div": sj, "account_id": aid, "account_nm": nm, "thstrm_amount": amt}
    if add is not None:
        r["thstrm_add_amount"] = add
    return r


def test_parse_statement_half_year_uses_cumulative_and_3m():
    rows = [
        _row("IS", "ifrs-full_Revenue", "매출액", "74,566", "153,706"),
        _row("IS", "dart_OperatingIncomeLoss", "영업이익", "4676", "11361"),
        _row("IS", "ifrs-full_ProfitLoss", "반기순이익", "5116", "13339"),
        _row("IS", "ifrs-full_ProfitLossAttributableToOwnersOfParent", "지배기업 소유지분", "4934", "12962"),
    ]
    out = dart.parse_statement(rows, "CFS", "H1")
    assert out["cum_revenue"] == 153706 and out["q3m_revenue"] == 74566
    assert out["cum_net_income"] == 12962  # 지배주주 순이익(비지배 포함 순이익이 아님)


def test_parse_statement_cis_only_and_names_and_ofs():
    rows = [
        _row("CIS", "-표준계정코드 미사용-", "영업수익", "100"),
        _row("CIS", "-표준계정코드 미사용-", "영업이익(손실)", "-5"),
        _row("CIS", "ifrs-full_ProfitLoss", "당기순이익(손실)", "-3"),
    ]
    out = dart.parse_statement(rows, "OFS", "FY")
    assert (out["cum_revenue"], out["cum_op_income"], out["cum_net_income"]) == (100, -5, -3)
    assert np.isnan(out["q3m_revenue"])


def _raw(code, fs="CFS", **v):
    base = {"ticker": "A", "bsns_year": 2025, "reprt_code": code, "status": "ok", "fs_div": fs,
            "currency": "KRW", "filed": T("2025-05-15"), "checked_at": T("2025-12-01")}
    for m in earnings.METRICS:
        base[f"cum_{m}"] = v.get(f"cum_{m}", np.nan)
        base[f"q3m_{m}"] = v.get(f"q3m_{m}", np.nan)
    return base


def test_kr_quarterly_q4_is_annual_minus_9m():
    raw = pd.DataFrame([
        _raw("11013", cum_revenue=10, q3m_revenue=10),
        _raw("11012", cum_revenue=25, q3m_revenue=15),
        _raw("11014", cum_revenue=45, q3m_revenue=np.nan),   # 3개월 값 없음 → 누적 차이(45-25)
        _raw("11011", cum_revenue=70),
    ])
    corp = pd.DataFrame({"ticker": ["A"], "acc_mt": [12]})
    q = earnings.kr_quarterly(raw, corp)
    assert list(q["revenue"]) == [10, 15, 20, 25]
    assert list(q["quarter"]) == ["2025Q1", "2025Q2", "2025Q3", "2025Q4"]


def test_kr_quarterly_q4_blank_when_cfs_ofs_mixed():
    raw = pd.DataFrame([_raw("11014", fs="OFS", cum_revenue=45), _raw("11011", fs="CFS", cum_revenue=70)])
    q = earnings.kr_quarterly(raw, pd.DataFrame({"ticker": ["A"], "acc_mt": [12]}))
    assert np.isnan(q.loc[q["fiscal_q"] == 4, "revenue"].iloc[0])


def test_kr_plan_incremental():
    corp = pd.DataFrame({"ticker": ["A"], "acc_mt": [12]})
    today = date(2026, 12, 3)
    raw = pd.DataFrame([
        {"ticker": "A", "bsns_year": 2026, "reprt_code": "11013", "status": "ok", "checked_at": T("2026-06-01")},
        {"ticker": "A", "bsns_year": 2026, "reprt_code": "11014", "status": "nodata", "checked_at": T("2026-11-20")},
        {"ticker": "A", "bsns_year": 2025, "reprt_code": "11013", "status": "nodata", "checked_at": T("2025-06-01")},
    ])
    plan = earnings.kr_plan({"A": (2025, 2026)}, corp, raw, today)
    assert ("A", 2026, "11013") not in plan          # 이미 받음
    assert ("A", 2026, "11014") in plan              # 최근 분기 '없음' → 다시 확인
    assert ("A", 2025, "11013") not in plan          # 오래된 '없음' → 영구히 없음
    assert ("A", 2026, "11011") not in plan          # 아직 기간이 끝나지 않음
    assert ("A", 2025, "11011") in plan


def test_kr_needed_years():
    cons = pd.DataFrame({
        "ticker": ["OLD", "NEW", "OLD"],
        "rebalance_date": pd.to_datetime(["2021-09-30", "2024-03-31", "2026-09-30"]),
        "effective_from": pd.to_datetime(["2021-10-01", "2024-04-01", "2026-10-01"]),
    })
    need = earnings.kr_needed_years(cons, 2015, date(2026, 12, 3))
    assert need["OLD"] == (2015, 2026)
    assert need["NEW"] == (2023, 2024)   # 편입 전년부터, 마지막 편입 분기까지


# ---------------------------------------------------------------- 업종 지표

def _rows():
    d = pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06"])
    return pd.DataFrame({
        "sector": "S", "date": list(d) * 2, "ticker": ["A"] * 3 + ["B"] * 3,
        "ret": [np.nan, 0.10, 0.0, np.nan, -0.10, 0.0],
        "mktcap": [300.0, 330, 330, 100, 90, 90], "prev_mktcap": [np.nan, 300, 330, np.nan, 100, 90],
        "value_traded": 1.0,
    })


def test_sector_index_cap_and_equal_weight():
    out = metrics.sector_index(_rows()).set_index("date")
    assert out["index_cw"].iloc[0] == 100
    assert out["index_cw"].iloc[1] == pytest.approx(100 * (1 + (300 * 0.1 - 100 * 0.1) / 400))  # +5%
    assert out["index_ew"].iloc[1] == pytest.approx(100.0)                                    # (+10−10)/2


def test_sector_index_new_listing_joins_next_day():
    r = _rows()
    r.loc[r["ticker"] == "B", ["ret", "prev_mktcap"]] = [[np.nan, np.nan], [np.nan, np.nan], [0.5, 90]]
    out = metrics.sector_index(r).set_index("date")
    assert out["ret_cw"].iloc[1] == pytest.approx(0.10)   # B는 아직 수익률 없음
    assert out["ret_cw"].iloc[2] == pytest.approx(0.5 * 90 / 420)


def test_ttm_and_per_use_filed_date():
    earn = pd.DataFrame({
        "ticker": "A", "quarter": ["2025Q1", "2025Q2", "2025Q3", "2025Q4"],
        "period_end": pd.to_datetime(["2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31"]),
        "filed": pd.to_datetime(["2025-05-15", "2025-08-14", "2025-11-14", "2026-03-10"]),
        "net_income": [1.0, 1, 1, 2],
    })
    ttm = metrics.ttm_net_income(earn)
    assert len(ttm) == 1 and ttm["ttm_ni"].iloc[0] == 5 and ttm["available"].iloc[0] == T("2026-03-10")
    rows = pd.DataFrame({"sector": "S", "ticker": "A", "mktcap": 50.0,
                         "date": pd.to_datetime(["2026-03-09", "2026-03-10"])})
    per = metrics.sector_per(rows, ttm)
    assert np.isnan(per["per"].iloc[0])        # 공시 전날에는 아직 모름
    assert per["per"].iloc[1] == 10


def test_per_blank_when_sector_loss():
    ttm = pd.DataFrame({"ticker": ["A"], "available": [T("2026-01-01")], "ttm_end": [T("2025-12-31")],
                        "ttm_ni": [-5.0]})
    rows = pd.DataFrame({"sector": "S", "ticker": ["A"], "mktcap": [50.0], "date": [T("2026-02-01")]})
    assert np.isnan(metrics.sector_per(rows, ttm)["per"].iloc[0])


def test_sector_quarterly_like_for_like_yoy():
    cons = pd.DataFrame({"sector": "S", "ticker": ["A", "B"], "rebalance_date": T("2024-12-31")})
    earn = pd.DataFrame({
        "ticker": ["A", "A", "B"], "quarter": ["2024Q1", "2025Q1", "2025Q1"],
        "period_end": pd.to_datetime(["2024-03-31", "2025-03-31", "2025-03-31"]),
        "revenue": [100.0, 120, 999], "op_income": [10.0, 15, 50], "net_income": [8.0, 9, 1],
    })
    q = metrics.sector_quarterly(earn, cons, {"S": "op_income"}).set_index("quarter")
    assert q.loc["2025Q1", "profit"] == 65                    # 합계는 전체
    assert q.loc["2025Q1", "profit_yoy"] == pytest.approx(0.5)  # B는 작년 값이 없어 YoY에서 제외
    assert q.loc["2025Q1", "revenue_yoy"] == pytest.approx(0.2)
    assert bool(q.loc["2024Q1", "backfilled"])               # 구성 이력 이전 분기
    nq = metrics.sector_quarterly(earn, cons, {"S": "net_income"}).set_index("quarter")
    assert nq.loc["2025Q1", "profit"] == 10 and nq.loc["2025Q1", "profit_yoy"] == pytest.approx(9 / 8 - 1)


def test_yoy_blank_when_loss():
    assert np.isnan(metrics._yoy(pd.Series([5.0]), pd.Series([-2.0])))
    assert np.isnan(metrics._yoy(pd.Series([-1.0]), pd.Series([2.0])))


def test_lag_correlation_detects_price_leading():
    qs = pd.period_range("2020Q1", periods=20, freq="Q")
    rng = np.random.default_rng(0)
    r = rng.normal(size=20)
    qret = pd.DataFrame({"sector": "S", "quarter": qs.astype(str), "index_return": r})
    # 실적 YoY가 주가 수익률을 1분기 늦게 따라감: yoy[t+1] = ret[t]
    qearn = pd.DataFrame({"sector": "S", "quarter": (qs + 1).astype(str), "profit_yoy": r, "complete": True})
    lag = metrics.lag_correlation(qret, qearn).set_index("lag")
    assert lag.loc[1, "corr"] == pytest.approx(1.0)
    assert lag["corr"].abs().idxmax() == 1
    assert "표본" in lag.loc[1, "warning"]


def test_config_bank_profit_and_kr_only():
    cfg = settings.load_config()
    assert cfg["kr"]["sectors"]["은행지주"]["profit"] == "net_income"
    assert "us" not in cfg                                  # 국내 한정(2026-12-03 결정)
    assert "2023년 3분기" in cfg["kr"]["sectors"]["은행지주"]["note"]   # 대시보드 각주(결정 17)


def test_redact_hides_api_key(monkeypatch):
    monkeypatch.setenv("DART_API_KEY", "abc123secret")
    msg = "Max retries exceeded with url: /api/x.json?crtfc_key=abc123secret&corp_code=1 (abc123secret)"
    out = dart.redact(msg)
    assert "abc123secret" not in out and "crtfc_key=***" in out


def test_connection_error_message_has_no_key(monkeypatch):
    import requests
    monkeypatch.setenv("DART_API_KEY", "abc123secret")
    monkeypatch.setattr(dart.time, "sleep", lambda s: None)

    class S:
        def get(self, url, params, timeout):
            raise requests.ConnectionError(f"failed url {url}?crtfc_key={params['crtfc_key']}")
    with pytest.raises(requests.ConnectionError) as ei:
        dart._get("fnlttSinglAcntAll.json", {}, S())
    assert "abc123secret" not in str(ei.value)


def test_parse_owner_net_income_by_name_takes_first_in_order():
    rows = [  # 표준 ID 없이 이름만, 포괄이익 귀속분(ord 30)이 먼저 나와도 순서상 앞(ord 20)을 씀
        {"sj_div": "CIS", "account_id": "-표준계정코드 미사용-", "account_nm": "지배기업의 소유주지분",
         "thstrm_amount": "999", "ord": "30"},
        {"sj_div": "CIS", "account_id": "-표준계정코드 미사용-", "account_nm": "지배기업의 소유주지분",
         "thstrm_amount": "135", "ord": "20"},
    ]
    assert dart.parse_statement(rows, "CFS", "Q1")["cum_net_income"] == 135
