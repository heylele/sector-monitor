"""7단계: 예상 성장률, 스크리닝 종합 신호, 업종별 자금 흐름(README 결정 31)."""
import math

import pandas as pd
import pytest

from sector_monitor import dashboard, preview, screening


@pytest.mark.parametrize("est, base, g, txt", [
    (120, 100, 0.2, None), (80, 100, -0.2, None), (50, -10, None, "흑자 전환"),
    (-5, 10, None, "적자 전환"), (-5, -10, None, "적자 축소"), (-20, -10, None, "적자 지속"), (10, float("nan"), None, None),
])
def test_growth(est, base, g, txt):
    v, t = preview.growth(est, base)
    assert t == txt
    assert (math.isnan(v) if g is None else v == pytest.approx(g))


def test_actual_prefers_fnguide_then_dart():
    surp = pd.DataFrame({"ticker": ["A"], "quarter": ["2026Q3"], "account": ["op"], "actual": [110.0]})
    earn = pd.DataFrame({"ticker": ["A", "A"], "quarter": ["2026Q3", "2025Q4"], "op_income": [100.0, 50.0], "net_income": [1.0, 2.0]})
    assert preview.actual_of("A", "2026Q3", "op", earn, surp) == 110
    assert preview.actual_of("A", "2025Q4", "op", earn, surp) == 50
    assert preview.actual_of("A", "2025Q4", "ni", earn, surp) == 2
    assert math.isnan(preview.actual_of("B", "2025Q4", "op", earn, surp))


CFG = {"lynch": {"peg_max": 1.0}, "greenblatt": {"top_pct": 0.2}, "piotroski": {"min_score": 7},
       "signal": {"good_min": 70, "mid_min": 40}}


def _it(g, key, st, num=float("nan")):
    return {"group": g, "key": key, "status": st, "num": num}


def test_credit_partial():
    P, F = screening.PASS, screening.FAIL
    assert screening.credit(_it("린치", "peg", F, 1.5), CFG) == pytest.approx(0.35)
    assert screening.credit(_it("그린블라트", "magic", F, 0.4), CFG) == pytest.approx(0.35)
    assert screening.credit(_it("그린블라트", "magic", F, 0.9), CFG) == 0
    assert screening.credit(_it("피오트로스키", "fscore", F, 2), CFG) == 0
    assert screening.credit(_it("그레이엄", "per", F), CFG) == 0
    assert screening.credit(_it("그레이엄", "per", P), CFG) == 1
    assert screening.credit(_it("그레이엄", "per", screening.LACK), CFG) is None


def test_signal_groups_weighted_equally_and_hold():
    P, F, L = screening.PASS, screening.FAIL, screening.LACK
    items = ([_it("그레이엄", f"g{i}", P) for i in range(5)] + [_it("버핏", f"b{i}", F) for i in range(4)]
             + [_it("린치", "peg", P), _it("그린블라트", "magic", P), _it("피오트로스키", "fscore", P, 8)])
    v = {"items": items, "financial": False, "n_app": 12, "n_lack": 0}
    s = screening.signal_of(v, CFG)
    assert s["score"] == pytest.approx(80) and s["signal"] == "good"     # 버핏 0점이어도 4/5 대가 만점
    v2 = {"items": [_it("그레이엄", "per", P)] + [_it("버핏", f"b{i}", L) for i in range(4)], "financial": False,
          "n_app": 1, "n_lack": 4}
    assert screening.signal_of(v2, CFG)["signal"] == "hold"
    # 버핏 기준 하나만 통과·셋 데이터 부족이면 만점이 아니라 (1 + 0.5×3) ÷ 4
    v3 = {"items": [_it("버핏", "b0", P)] + [_it("버핏", f"b{i}", L) for i in range(1, 4)]
          + [_it("그레이엄", f"g{i}", P) for i in range(5)] + [_it("린치", "peg", P)], "financial": False, "n_app": 7, "n_lack": 3}
    assert screening.signal_of(v3, CFG)["group_score"]["버핏"] == pytest.approx(0.625)


def test_value_flow_share_shift():
    days = pd.bdate_range("2026-09-01", periods=70)
    rows = []
    for i, d in enumerate(days):
        late = i >= 65
        rows += [{"date": d, "ticker": "A", "value_traded": 300.0 if late else 100.0},
                 {"date": d, "ticker": "B", "value_traded": 100.0}]
    prices = pd.DataFrame(rows)
    comps = {"X": pd.DataFrame({"ticker": ["A"]}), "Y": pd.DataFrame({"ticker": ["B"]})}
    tbl, weekly = dashboard.value_flow(prices, comps, days[-1])
    t = tbl.set_index("sector")
    assert t.at["X", "share_5d"] == pytest.approx(0.75) and t.at["X", "label"] == "돈 몰림"
    assert t.at["Y", "label"] == "돈 빠짐"
    assert len(weekly["weeks"]) == dashboard.FLOW_WEEKS and {r["name"] for r in weekly["rows"]} == {"X", "Y"}
