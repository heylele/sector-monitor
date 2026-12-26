"""1단계 테스트 (인터넷 없이 실행)."""
from datetime import date

import pandas as pd
import pytest
import requests

from sector_monitor import collect, coverage, settings, storage, universe
from sector_monitor.sources import kr_prices


def test_config_file_is_valid():
    cfg = settings.load_config()
    assert cfg["kr"]["enabled"] is True
    assert "010620" not in str(cfg["kr"]["sectors"]["조선"].get("tickers", {}))  # 상장폐지 종목 없음


def test_config_rejects_unquoted_code(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text("settings: {}\nkr:\n  sectors:\n    x: {method: list, tickers: {5930: 삼성}}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="따옴표"):
        settings.load_config(p)


def test_quarter_ends():
    q = universe.quarter_ends(date(2021, 12, 2), date(2022, 7, 1))
    assert q == [date(2021, 9, 30), date(2021, 12, 31), date(2022, 3, 31), date(2022, 6, 30)]


def test_select_members_top_n_exclude_include():
    comp = pd.DataFrame({"ticker": ["A", "B", "C", "D"], "name": list("abcd"),
                         "float_mktcap": [400.0, 300, 200, 100]})
    sec = {"top_n": 2, "exclude": {"A": "a"}, "include": {"Z": "z", "B": "b"}}
    m = universe.select_members(sec, comp, 15)
    assert list(m["ticker"]) == ["B", "C", "Z"]      # A 제외, 상위2 = B,C, Z 추가, B는 중복 안 됨
    assert list(m["rank"][:2]) == [1, 2]


def test_membership_periods_chain_quarters():
    cons = pd.DataFrame({
        "sector": ["s", "s", "s"], "ticker": ["A", "A", "B"], "name": ["a", "a", "b"],
        "rebalance_date": pd.to_datetime(["2026-03-31", "2026-06-30", "2026-06-30"]),
        "effective_from": pd.to_datetime(["2026-04-01", "2026-07-01", "2026-07-01"]),
    })
    p = universe.membership_periods(cons, date(2026, 8, 1))
    a1 = p[(p.ticker == "A")].sort_values("start").iloc[0]
    assert a1.end == pd.Timestamp("2026-06-30")
    assert p[p.ticker == "B"].iloc[0].end == pd.Timestamp("2026-08-01")


def test_upsert_overwrites_same_key(tmp_path):
    path = tmp_path / "p.parquet"
    d = pd.to_datetime(["2026-01-02", "2026-01-05"])
    storage.upsert(path, pd.DataFrame({"date": d, "ticker": ["A", "A"], "v": [1, 2]}), ["date", "ticker"])
    out = storage.upsert(path, pd.DataFrame({"date": d[1:], "ticker": ["A"], "v": [9]}), ["date", "ticker"])
    assert list(out["v"]) == [1, 9]
    assert storage.last_dates(out)["A"] == pd.Timestamp("2026-01-05")


def test_plan_ranges_incremental_backfill_and_refill():
    prices = pd.DataFrame({
        "date": pd.to_datetime(["2026-11-27", "2026-11-30", "2026-11-27"]),
        "ticker": ["A", "A", "OLD"], "mktcap": [1.0, None, 1.0],
        "source": ["pykrx", "pykrx(근사)", "pykrx"],
    })
    end, bf = date(2026, 12, 2), date(2021, 12, 2)
    needed = {"A": end, "NEW": end, "OLD": date(2026, 9, 30)}
    plan = collect.plan_ranges(needed, prices, bf, end, refill_mktcap=False)
    assert plan == {"A": date(2026, 12, 1), "NEW": bf}           # OLD는 편입 기간 데이터 완료
    plan = collect.plan_ranges(needed, prices, bf, end, refill_mktcap=True)
    assert plan["A"] == date(2026, 11, 30)                        # 근사값으로 받은 날부터 다시


def test_classify_errors():
    assert kr_prices.classify(requests.ConnectionError()) == "차단"
    assert kr_prices.classify(KeyError("x")) == "형식변경"


def test_fetch_ticker_falls_back_to_fdr(monkeypatch):
    idx = pd.to_datetime(["2026-12-01"])

    def boom(*a):
        raise kr_prices.FetchError("데이터없음", "빈 응답")

    monkeypatch.setattr(kr_prices, "pykrx_adjusted", boom)
    monkeypatch.setattr(kr_prices, "fdr_adjusted",
                        lambda *a: pd.DataFrame({"adj_close_naver": [100.0], "volume": [10.0]}, index=idx))
    monkeypatch.setattr(kr_prices.time, "sleep", lambda s: None)
    df, warns = kr_prices.fetch_ticker("000001", date(2026, 12, 1), date(2026, 12, 1),
                                       kr_prices.Health(price_source="pykrx", cap_ok=False))
    assert df.iloc[0]["source"] == "fdr(근사)"
    assert df.iloc[0]["value_traded"] == 1000.0          # 시총 없으면 거래대금 근사
    assert pd.isna(df.iloc[0]["mktcap"])
    assert any("pykrx" in w for w in warns)


def test_coverage_gap_classification():
    prices = pd.DataFrame({
        "date": pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07",
                                "2026-01-05", "2026-01-07"]),
        "ticker": ["A", "A", "A", "A", "B", "B"], "mktcap": [1.0] * 6,
    })
    periods = pd.DataFrame({"sector": ["s", "s"], "ticker": ["A", "B"], "name": ["a", "b"],
                            "start": pd.to_datetime(["2026-01-01"] * 2), "end": pd.to_datetime(["2026-01-31"] * 2)})
    g = coverage.ticker_gaps(periods, prices).set_index("ticker")
    assert g.loc["B", "before_first"] == 1 and g.loc["B", "middle_gap"] == 1
    assert g.loc["B", "middle_gap_range"] == "2026-01-06"
    assert g.loc["A", ["before_first", "after_last", "middle_gap"]].sum() == 0


def _fake_run_setup(monkeypatch, tmp_path, tickers, fetch, internet):
    monkeypatch.setattr(collect, "PRICES_KR", tmp_path / "prices.parquet")
    monkeypatch.setattr(collect, "STATUS_KR", tmp_path / "status.json")
    monkeypatch.setattr(collect, "setup_logging", lambda name: __import__("logging").getLogger(name))
    cons = pd.DataFrame({"sector": "s", "ticker": tickers, "name": tickers,
                         "rebalance_date": pd.Timestamp("2026-09-30"),
                         "effective_from": pd.Timestamp("2026-10-01")})
    monkeypatch.setattr(collect.universe, "build_kr", lambda cfg, today: cons)
    monkeypatch.setattr(collect.kr_prices, "health_check",
                        lambda today: kr_prices.Health(price_source="pykrx", cap_ok=True))
    monkeypatch.setattr(collect.kr_prices, "fetch_ticker", fetch)
    monkeypatch.setattr(collect.kr_prices, "internet_ok", internet)
    # 우선주 목록은 실제 data/ 파일 대신 임시 폴더에, 상장 종목 목록은 네트워크 대신 빈 표로
    monkeypatch.setattr(collect.universe, "PREF_PATH", tmp_path / "preferred.parquet")
    monkeypatch.setattr(collect.kr_prices, "listing", lambda: pd.DataFrame({"ticker": [], "name": []}))


def _row(t):
    return pd.DataFrame({"date": [pd.Timestamp("2026-12-01")], "ticker": [t], "close": [1.0], "adj_close_naver": [1.0],
                         "mktcap": [1.0], "volume": [1.0], "value_traded": [1.0], "shares": [1.0],
                         "source": ["pykrx"]})


def test_run_stops_when_internet_drops_and_keeps_saved_rows(monkeypatch, tmp_path):
    tickers = [f"{i:06d}" for i in range(10)]
    calls = []
    net = iter([True] + [False] * 100)   # 시작할 때는 연결, 이후 끊김

    def fetch(t, s, end, h):
        calls.append(t)
        if len(calls) > 2:
            raise kr_prices.FetchError("데이터없음", "빈 응답")
        return _row(t), []

    _fake_run_setup(monkeypatch, tmp_path, tickers, fetch, lambda: next(net))
    code = collect.run_kr({"settings": {"backfill_years": 5}})
    assert code == 1
    assert len(calls) == 5                                   # 2개 성공 + 3번 연속 실패 후 멈춤
    saved = pd.read_parquet(tmp_path / "prices.parquet")
    assert sorted(saved["ticker"]) == tickers[:2]           # 받은 만큼은 저장됨
    assert "인터넷 연결이 끊겨" in (tmp_path / "status.json").read_text(encoding="utf-8")


def test_run_continues_on_failures_when_internet_is_fine(monkeypatch, tmp_path):
    tickers = [f"{i:06d}" for i in range(6)]

    def fetch(t, s, end, h):
        if t in tickers[:4]:
            raise kr_prices.FetchError("데이터없음", "빈 응답")
        return _row(t), []

    _fake_run_setup(monkeypatch, tmp_path, tickers, fetch, lambda: True)
    assert collect.run_kr({"settings": {"backfill_years": 5}}) == 0    # 일부 종목 실패는 경고만
    assert sorted(pd.read_parquet(tmp_path / "prices.parquet")["ticker"]) == tickers[4:]


def test_empty_response_for_up_to_date_ticker_is_not_failure(monkeypatch, tmp_path):
    tickers = ["000001", "000002"]
    _row("000001").to_parquet(tmp_path / "prices.parquet")    # 000001은 이미 데이터 있음

    def fetch(t, s, end, h):
        raise kr_prices.FetchError("데이터없음", "빈 응답")      # 장 시작 전이라 둘 다 빈 응답

    _fake_run_setup(monkeypatch, tmp_path, tickers, fetch, lambda: True)
    collect.run_kr({"settings": {"backfill_years": 5}})
    import json
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status["tickers_failed"] == ["000002"]              # 새 종목만 실패로 셈


def test_last_closed_day_before_and_after_cutoff():
    from datetime import datetime
    assert settings.kr_last_closed_day(datetime(2026, 12, 3, 9, 55, tzinfo=settings.KST)) == date(2026, 12, 2)
    assert settings.kr_last_closed_day(datetime(2026, 12, 3, 17, 21, tzinfo=settings.KST)) == date(2026, 12, 2)  # 시간외 거래 중
    assert settings.kr_last_closed_day(datetime(2026, 12, 3, 18, 7, tzinfo=settings.KST)) == date(2026, 12, 3)


def test_drop_unclosed_removes_intraday_rows(monkeypatch, tmp_path):
    import logging
    monkeypatch.setattr(collect, "PRICES_KR", tmp_path / "prices.parquet")
    p = pd.concat([_row("A"), _row("A").assign(date=pd.Timestamp("2026-12-03"))], ignore_index=True)
    out = collect.drop_unclosed(p, date(2026, 12, 2), logging.getLogger("t"))
    assert list(out["date"]) == [pd.Timestamp("2026-12-01")]
    assert len(pd.read_parquet(tmp_path / "prices.parquet")) == 1


def test_call_gives_up_on_hanging_request():
    import threading
    hang = threading.Event()
    with pytest.raises(kr_prices.FetchError) as ei:
        kr_prices._call(lambda: hang.wait(30), timeout=0.2)
    assert ei.value.kind == "차단"
    hang.set()
    assert kr_prices._call(lambda x: x + 1, 1) == 2
    with pytest.raises(KeyError):
        kr_prices._call(lambda: {}["x"])


def _one(close, naver, shares):
    n = len(close)
    return pd.DataFrame({"date": pd.date_range("2026-01-01", periods=n), "close": close,
                         "adj_close_naver": naver, "shares": shares})


def test_adjust_uses_official_close_on_normal_days():
    from sector_monitor import adjust
    # 네이버 종가가 시간외 거래로 1% 어긋나도 공식 종가 수익률(+10%)을 쓴다
    r = adjust.daily_returns(_one([100.0, 110.0], [100.0, 109.0], [1e6, 1e6]))
    assert r.iloc[1] == pytest.approx(0.10)


def test_adjust_uses_naver_on_split_and_bonus_issue():
    from sector_monitor import adjust
    # 5:1 액면분할: 공식 종가 500→102, 주식수 5배 → 네이버 수익률(+2%) 사용
    r = adjust.daily_returns(_one([500.0, 102.0], [100.0, 102.0], [1e6, 5e6]))
    assert r.iloc[1] == pytest.approx(0.02)
    # 무상증자 권리락: 주식수는 나중에 바뀌지만 가격만 반토막 → 차이 5% 초과로 이벤트 처리
    r = adjust.daily_returns(_one([100.0, 49.0], [50.0, 49.0], [1e6, 1e6]))
    assert r.iloc[1] == pytest.approx(-0.02)


def test_adjusted_close_ends_at_official_close():
    from sector_monitor import adjust
    a = adjust.adjusted_close(_one([500.0, 102.0, 104.0], [100.0, 102.0, 104.5], [1e6, 5e6, 5e6]))
    assert a.iloc[-1] == 104.0
    assert a.iloc[0] == pytest.approx(104.0 / (1.02 * (104 / 102)))
