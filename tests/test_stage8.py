"""8단계: 구성 기업 통합 표, 기업 정보 창(사업 내용·매출 구성)(README 결정 34)."""
import pandas as pd
import pytest

from sector_monitor import dashboard


def test_mix_shares_normalizes_and_groups_small_items():
    assert dashboard.mix_value("10-2.5+1") == pytest.approx(8.5)
    out = dashboard.mix_shares([["기타", "5+5"], ["A", 60], ["B", 130]])          # 내부거래 제거 전 합계 200
    assert out == [{"k": "B", "p": 65.0}, {"k": "A", "p": 30.0}, {"k": "기타", "p": 5.0}]
    many = dashboard.mix_shares([[f"품목{i}", 10] for i in range(10)])
    assert len(many) == dashboard.MIX_TOP + 1 and many[-1] == {"k": "기타", "p": 30.0}
    assert dashboard.mix_shares([]) == [] and dashboard.mix_shares(None) == []


def test_companies_file_is_valid():
    info = dashboard.load_companies()
    assert len(info) > 100
    for t, c in info.items():
        assert isinstance(t, str) and len(t) == 6 and c["desc"] and c["rcept_no"].isdigit() and len(c["rcept_no"]) == 14
        shares = dashboard.mix_shares(c["mix"])
        assert shares or c.get("note"), f"{t}: 매출 구성이 없으면 이유(note)를 적는다"
        assert not shares or sum(x["p"] for x in shares) == pytest.approx(100, abs=0.5)


def test_company_cards_without_info():
    row = {"ticker": "999999", "name": "새 회사", "mktcap": 1e12, "per": 10.0, "per_e": float("nan"), "ret_1y": 0.1}
    c = dashboard.company_cards(pd.DataFrame([row]), {})["999999"]
    assert c["desc"] is None and c["mix"] == [] and c["url"] is None


def test_table_column_count_matches_header():
    assert len(dashboard._preview_cells(None)) == sum(g == "e" for g, _, _ in dashboard.COLS)
