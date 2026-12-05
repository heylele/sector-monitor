"""스크리닝: 투자 대가 체크리스트(그레이엄·버핏·린치·그린블라트·피오트로스키). README 결정 30.

기준값은 config/screening.yaml. 결과는 대시보드를 만들 때 계산해 data/screening_kr.parquet 에도 남긴다.
기준마다 상태는 네 가지 — 통과 / 미달 / 해당 없음(은행·금융지주에 맞지 않는 기준) / 데이터 부족. 빈칸은 두지 않는다.
판정에 쓰는 숫자:
  - PER·시가총액·순이익: 대시보드 기업별 지표와 같음(최근 4분기 지배주주 순이익, 보통주+우선주 시총)
  - 연간 매출·영업이익·순이익: DART 사업보고서 연간 값(earnings_raw_kr)
  - 재무상태표·영업현금흐름·매출총이익: fundamentals_kr(사업보고서·분기보고서). 최근 값은 가장 최근 보고서
  - 주식수: KRX 상장주식수(보통주+우선주)
투자 권유가 아니라 기준 점검 결과다.
"""
from __future__ import annotations

import math
from pathlib import Path

import pandas as pd
import yaml

from . import metrics
from .settings import ROOT

CONFIG_PATH = ROOT / "config" / "screening.yaml"
PASS, FAIL, NA, LACK = "통과", "미달", "해당 없음", "데이터 부족"
GROUPS = ["그레이엄", "버핏", "린치", "그린블라트", "피오트로스키"]
REQUIRED = {
    "graham": ["per_max", "pbr_max", "per_x_pbr_max", "current_ratio_min", "no_loss_years"],
    "buffett": ["roe_min", "roe_years", "debt_ratio_max", "op_margin_years", "op_margin_std_max", "growth_years", "growth_min_up"],
    "lynch": ["peg_max", "growth_fallback_years"],
    "greenblatt": ["top_pct"],
    "piotroski": ["min_score"],
    "financial": ["sectors", "per_max", "pbr_max", "roe_min", "roe_years"],
}
NAN = float("nan")


def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    validate_config(cfg)
    return cfg


def validate_config(cfg: dict) -> None:
    """기준값 빠짐·잘못된 숫자를 실행 초기에 알기 쉬운 메시지로."""
    for sec, keys in REQUIRED.items():
        if sec not in cfg:
            raise ValueError(f"config/screening.yaml 에 '{sec}' 항목이 없습니다")
        for k in keys:
            v = cfg[sec].get(k)
            if k == "sectors":
                if not isinstance(v, list):
                    raise ValueError(f"screening.yaml {sec}.{k} 는 업종 이름 목록이어야 합니다")
            elif not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
                raise ValueError(f"screening.yaml {sec}.{k} 는 0 이상의 숫자여야 합니다: {v!r}")
    sig = cfg.get("signal", {})
    if not 0 <= sig.get("mid_min", 40) <= sig.get("good_min", 70) <= 100:
        raise ValueError("screening.yaml signal 은 0 ≤ mid_min ≤ good_min ≤ 100 이어야 합니다(예: 40, 70)")
    if not 0 < cfg["greenblatt"]["top_pct"] <= 1:
        raise ValueError("screening.yaml greenblatt.top_pct 는 0보다 크고 1 이하여야 합니다(예: 0.2)")


# ---------------------------------------------------------------- 숫자 준비

def ok(v) -> bool:
    return v is not None and not (isinstance(v, float) and math.isnan(v)) and pd.notna(v)


def div(a, b) -> float:
    return a / b if ok(a) and ok(b) and b != 0 else NAN


def annual(raw: pd.DataFrame, fund: pd.DataFrame, asof: pd.Timestamp) -> dict[str, pd.DataFrame]:
    """종목별 연간 표(index = 사업연도): rev, op, ni + 사업보고서의 재무상태표·현금흐름. asof 까지 공시된 것만."""
    if raw.empty:
        return {}
    fy = raw[(raw["status"] == "ok") & (raw["reprt_code"] == "11011") & (raw["filed"] <= asof)]
    fy = fy.rename(columns={"cum_revenue": "rev", "cum_op_income": "op", "cum_net_income": "ni"})
    fy = fy[["ticker", "bsns_year", "rev", "op", "ni"]].astype({"bsns_year": int})
    if not fund.empty:
        f = fund[(fund["reprt_code"] == "11011") & (fund["filed"] <= asof)].drop(
            columns=["reprt_code", "period", "period_end", "filed", "fs_div"], errors="ignore").astype({"bsns_year": int})
        fy = fy.merge(f, on=["ticker", "bsns_year"], how="left")
    return {t: g.set_index("bsns_year").sort_index() for t, g in fy.groupby("ticker")}


def latest_bs(fund: pd.DataFrame, asof: pd.Timestamp) -> pd.DataFrame:
    """종목별 asof 까지 공시된 가장 최근 보고서의 재무상태표."""
    if fund.empty:
        return pd.DataFrame()
    f = fund[fund["filed"] <= asof].sort_values("period_end")
    return f.drop_duplicates("ticker", keep="last").set_index("ticker")


def ttm_op(earn: pd.DataFrame, asof: pd.Timestamp) -> dict[str, float]:
    """최근 4개 분기 영업이익 합(4개 분기가 연속이고 모두 있을 때만). 그린블라트 EBIT 대용."""
    out = {}
    if earn.empty:
        return out
    e = earn[(earn["filed"] <= asof)].dropna(subset=["op_income"]).sort_values("period_end")
    for t, g in e.groupby("ticker"):
        g = g.drop_duplicates("quarter", keep="last").tail(4)
        if len(g) < 4:
            continue
        q = pd.PeriodIndex(g["quarter"], freq="Q")
        if (q[-1] - q[0]).n == 3:
            out[t] = float(g["op_income"].sum())
    return out


def year_end_shares(prices: pd.DataFrame, prefs: pd.DataFrame, years: list[int]) -> dict[tuple[str, int], float]:
    """(종목, 연도) → 그해 마지막 거래일의 주식수(보통주+우선주). 피오트로스키 '주식수 늘지 않음'용."""
    out = {}
    if prices.empty:
        return out
    for y in years:
        d = prices[prices["date"] <= pd.Timestamp(y, 12, 31)]["date"]
        if d.empty or d.max() < pd.Timestamp(y, 12, 1):
            continue
        caps = metrics.company_caps(prices[prices["date"] == d.max()], prefs)
        out.update({(r.ticker, y): r.shares_total for r in caps.itertuples()})
    return out


# ---------------------------------------------------------------- 표시용 숫자

def x(v, nd=1) -> str:
    return f"{v:.{nd}f}배" if ok(v) else "–"


def p(v, nd=1) -> str:
    return f"{v * 100:.{nd}f}%" if ok(v) else "–"


def item(group: str, key: str, label: str, status: str, value: str, rule: str, num: float = NAN) -> dict:
    """num: 부분 점수용 실제 숫자(PEG 값, 마법공식 순위 백분위, F-스코어). 나머지 기준은 통과/미달만 본다."""
    return {"group": group, "key": key, "label": label, "status": status, "value": value, "rule": rule, "num": num}


def judge(v: float, limit: float, le: bool = True) -> str:
    return PASS if (v <= limit if le else v >= limit) else FAIL


# ---------------------------------------------------------------- 기준별 판정

def per_item(per, ttm_ni, limit, group="그레이엄"):
    rule = f"PER ≤ {limit:g}"
    if not ok(ttm_ni):
        return item(group, "per", "PER", LACK, "최근 4개 분기 실적 없음", rule)
    if ttm_ni <= 0:
        return item(group, "per", "PER", FAIL, "적자(최근 4개 분기)", rule)
    return item(group, "per", "PER", judge(per, limit), x(per), rule)


def pbr_value(mktcap, equity) -> tuple[float, str | None]:
    """(PBR, 문제) 문제: '데이터 부족' 또는 '자본잠식'."""
    if not ok(mktcap) or not ok(equity):
        return NAN, LACK
    if equity <= 0:
        return NAN, "자본잠식"
    return mktcap / equity, None


def pbr_item(pbr, prob, limit, group="그레이엄"):
    rule = f"PBR ≤ {limit:g}"
    if prob == LACK:
        return item(group, "pbr", "PBR", LACK, "자본 또는 시가총액 없음", rule)
    if prob:
        return item(group, "pbr", "PBR", FAIL, prob, rule)
    return item(group, "pbr", "PBR", judge(pbr, limit), x(pbr, 2), rule)


def roe_series(a: pd.DataFrame, years: int) -> list[tuple[int, float]]:
    """최근 사업연도부터 years 개: (연도, ROE). ROE = 지배주주 순이익 ÷ 평균 지배주주 자본(전년 자본이 없으면 기말 자본)."""
    out = []
    if a is None or a.empty or "bs_equity_owner" not in a:
        return out
    for y in sorted(a.index, reverse=True)[:years]:
        ni, eq = a.at[y, "ni"], a.at[y, "bs_equity_owner"]
        prev = a.at[y - 1, "bs_equity_owner"] if (y - 1) in a.index else NAN
        base = (eq + prev) / 2 if ok(eq) and ok(prev) else eq
        out.append((y, div(ni, base) if ok(base) and base > 0 else NAN))
    return out


def roe_item(a, years, limit, group="버핏"):
    rule = f"ROE ≥ {limit * 100:g}% {years}년 연속"
    s = roe_series(a, years)
    vals = [(y, v) for y, v in s if ok(v)]
    # 기준값과 반올림이 같아지면(예: 9.97% → 10.0%) 미달인데 통과처럼 보이므로 소수 둘째 자리까지
    text = " · ".join(f"{str(y)[2:]}년 {p(v, 2 if round(v * 100, 1) == round(limit * 100, 1) else 1)}" for y, v in vals) or "–"
    if any(v < limit for _, v in vals):
        return item(group, "roe", "ROE", FAIL, text, rule)
    if len(vals) < years:
        return item(group, "roe", "ROE", LACK, (text + f" ({len(vals)}년치만 있음)") if vals else "자본 데이터 없음", rule)
    return item(group, "roe", "ROE", PASS, text, rule)


def no_loss_item(a, years):
    rule = f"최근 {years}년 순이익 적자 없음"
    ni = a["ni"].dropna().sort_index().tail(years) if a is not None and not a.empty else pd.Series(dtype=float)
    losses = [str(y) for y, v in ni.items() if v <= 0]
    if losses:
        return item("그레이엄", "no_loss", "적자 없음", FAIL, f"적자 연도: {', '.join(losses)}", rule)
    if len(ni) < years:
        return item("그레이엄", "no_loss", "적자 없음", LACK, f"{len(ni)}년치만 있음", rule)
    return item("그레이엄", "no_loss", "적자 없음", PASS, f"{ni.index.min()}~{ni.index.max()}년 모두 흑자", rule)


def margin_std_item(a, years, limit):
    rule = f"최근 {years}년 영업이익률 표준편차 ≤ {limit * 100:g}%p"
    if a is None or a.empty:
        return item("버핏", "margin_std", "영업이익률 안정", LACK, "연간 실적 없음", rule)
    m = (a["op"] / a["rev"]).where(a["rev"] > 0).dropna().sort_index().tail(years)
    if len(m) < years:
        return item("버핏", "margin_std", "영업이익률 안정", LACK, f"{len(m)}년치만 있음", rule)
    sd = float(m.std(ddof=0))
    return item("버핏", "margin_std", "영업이익률 안정", judge(sd, limit),
                f"표준편차 {sd * 100:.1f}%p (평균 {m.mean() * 100:.1f}%)", rule)


def growth_item(a, years, need):
    rule = f"최근 {years}년 중 {need}년 이상 순이익 증가"
    ni = a["ni"].dropna().sort_index() if a is not None and not a.empty else pd.Series(dtype=float)
    ni = ni[ni.index.isin(range(ni.index.max() - years, ni.index.max() + 1))] if len(ni) else ni
    ch = [(y, ni[y] > ni[y - 1]) for y in ni.index if (y - 1) in ni.index]
    ups = sum(1 for _, u in ch if u)
    text = f"{len(ch)}년 중 {ups}년 증가" if ch else f"연간 순이익 {len(ni)}년치만 있음"
    if ups >= need:
        return item("버핏", "growth", "이익 성장 지속", PASS, text, rule)
    if ups + (years - len(ch)) < need:
        return item("버핏", "growth", "이익 성장 지속", FAIL, text, rule)
    return item("버핏", "growth", "이익 성장 지속", LACK, text + (" (기간 부족)" if ch else ""), rule)


def cagr(a, years) -> float:
    ni = a["ni"].dropna().sort_index() if a is not None and not a.empty else pd.Series(dtype=float)
    if len(ni) < 2:
        return NAN
    last = ni.index.max()
    if (last - years) not in ni.index:
        return NAN
    v0, v1 = ni[last - years], ni[last]
    return (v1 / v0) ** (1 / years) - 1 if v0 > 0 and v1 > 0 else NAN


def peg_item(per, ttm_ni, growth_e, a, cfg):
    lim, k = cfg["peg_max"], cfg["growth_fallback_years"]
    rule = f"PEG = PER ÷ 이익 증가율(%) ≤ {lim:g}"
    if not ok(ttm_ni):
        return item("린치", "peg", "PEG", LACK, "최근 4개 분기 실적 없음", rule)
    if ttm_ni <= 0:
        return item("린치", "peg", "PEG", FAIL, "적자(PER 없음)", rule)
    g, src = (growth_e, "증권사 예상 증가율") if ok(growth_e) else (cagr(a, k), f"최근 {k}년 연평균 증가율")
    if not ok(g):
        return item("린치", "peg", "PEG", LACK, "이익 증가율 없음", rule)
    if g <= 0:
        return item("린치", "peg", "PEG", FAIL, f"{src} {p(g)} (성장 없음)", rule)
    peg = per / (g * 100)
    return item("린치", "peg", "PEG", judge(peg, lim), f"{peg:.2f} (PER {per:.1f} ÷ {src} {p(g)})", rule, num=peg)


def piotroski(a: pd.DataFrame, shares: dict, t: str) -> tuple[list[dict], int]:
    """9개 항목(직전 사업연도 대비). 항목 목록과 기준 연도."""
    names = ["ROA 흑자", "영업현금흐름 흑자", "ROA 개선", "영업현금흐름 > 순이익", "장기부채 비율 하락",
             "유동비율 개선", "주식수 늘지 않음", "매출총이익률 개선", "자산회전율 개선"]
    if a is None or a.empty or "bs_assets" not in a or a["bs_assets"].dropna().empty:
        return [item("피오트로스키", f"f{i}", n, LACK, "재무상태표 없음", "") for i, n in enumerate(names, 1)], 0
    y = int(a["bs_assets"].dropna().index.max())
    c = a.loc[y]
    pr = a.loc[y - 1] if (y - 1) in a.index else None
    g = lambda r, k: r[k] if r is not None and k in r and ok(r[k]) else NAN   # noqa: E731

    def gm(r):
        gp = g(r, "is_gross_profit")
        if not ok(gp) and ok(g(r, "rev")) and ok(g(r, "is_cost_of_sales")):
            gp = g(r, "rev") - g(r, "is_cost_of_sales")
        return div(gp, g(r, "rev"))

    roa_c, roa_p = div(g(c, "ni"), g(c, "bs_assets")), div(g(pr, "ni"), g(pr, "bs_assets"))
    lev_c, lev_p = div(g(c, "bs_noncur_liab"), g(c, "bs_assets")), div(g(pr, "bs_noncur_liab"), g(pr, "bs_assets"))
    cr_c, cr_p = div(g(c, "bs_cur_assets"), g(c, "bs_cur_liab")), div(g(pr, "bs_cur_assets"), g(pr, "bs_cur_liab"))
    sh_c, sh_p = shares.get((t, y), NAN), shares.get((t, y - 1), NAN)
    at_c, at_p = div(g(c, "rev"), g(c, "bs_assets")), div(g(pr, "rev"), g(pr, "bs_assets"))
    gm_c, gm_p = gm(c), gm(pr)
    cfo, ni = g(c, "cf_cfo"), g(c, "ni")
    tests = [
        (roa_c > 0 if ok(roa_c) else None, f"{p(roa_c)}"),
        (cfo > 0 if ok(cfo) else None, f"{cfo / 1e8:,.0f}억원" if ok(cfo) else "–"),
        (roa_c > roa_p if ok(roa_c) and ok(roa_p) else None, f"{p(roa_p)} → {p(roa_c)}"),
        (cfo > ni if ok(cfo) and ok(ni) else None, f"{cfo / 1e8:,.0f}억 vs {ni / 1e8:,.0f}억" if ok(cfo) and ok(ni) else "–"),
        (lev_c < lev_p if ok(lev_c) and ok(lev_p) else None, f"{p(lev_p)} → {p(lev_c)}"),
        (cr_c > cr_p if ok(cr_c) and ok(cr_p) else None, f"{x(cr_p, 2)} → {x(cr_c, 2)}"),
        (sh_c <= sh_p if ok(sh_c) and ok(sh_p) else None,
         f"{sh_p / 1e6:,.1f}백만 → {sh_c / 1e6:,.1f}백만주" if ok(sh_c) and ok(sh_p) else "–"),
        (gm_c > gm_p if ok(gm_c) and ok(gm_p) else None, f"{p(gm_p)} → {p(gm_c)}"),
        (at_c > at_p if ok(at_c) and ok(at_p) else None, f"{x(at_p, 2)} → {x(at_c, 2)}"),
    ]
    out = []
    for i, (n, (res, val)) in enumerate(zip(names, tests), 1):
        st = LACK if res is None else PASS if res else FAIL
        out.append(item("피오트로스키", f"f{i}", n, st, val if res is not None else (val if val not in ("–", "– → –") else "데이터 없음"),
                        f"{y - 1}→{y}년"))
    return out, y


def piotroski_item(f_items: list[dict], year: int, min_score: int) -> dict:
    score = sum(i["status"] == PASS for i in f_items)
    lack = sum(i["status"] == LACK for i in f_items)
    rule = f"F-스코어 ≥ {min_score}점(9점 만점)"
    text = f"{score}/9점" + (f" ({lack}개 데이터 부족)" if lack else "") + (f" · {year}년 기준" if year else "")
    if score >= min_score:
        st = PASS
    elif score + lack >= min_score:
        st = LACK
    else:
        st = FAIL
    return item("피오트로스키", "fscore", "F-스코어", st, text, rule, num=score)


# ---------------------------------------------------------------- 전체

def screen(stats: pd.DataFrame, sector_of: dict[str, str], raw: pd.DataFrame, fund: pd.DataFrame, earn: pd.DataFrame,
           prices: pd.DataFrame, prefs: pd.DataFrame, asof: pd.Timestamp, cfg: dict) -> dict[str, dict]:
    """stats: 기업별 지표(dashboard.company_stats 를 합친 것, 종목당 한 줄). sector_of: 종목 → 업종(금융 판정용).
    돌려주는 값: 종목 → {items(기준별), fscore_items(9개), n_pass, n_app, n_lack, financial}."""
    asof = pd.Timestamp(asof)
    ann = annual(raw, fund, asof)
    bs = latest_bs(fund, asof)
    op4 = ttm_op(earn, asof)
    years = sorted({int(y) for a in ann.values() for y in a.index})[-3:]
    shares = year_end_shares(prices, prefs, years)
    fin_secs = set(cfg["financial"]["sectors"])
    G, B, L, GB, F = (cfg[k] for k in ("graham", "buffett", "lynch", "greenblatt", "piotroski"))

    out, magic = {}, {}
    for _, r in stats.drop_duplicates("ticker").iterrows():
        t = r["ticker"]
        a = ann.get(t)
        b = bs.loc[t] if t in bs.index else None
        bget = lambda k: b[k] if b is not None and k in b and ok(b[k]) else NAN   # noqa: E731
        fin = sector_of.get(t) in fin_secs
        pbr, prob = pbr_value(r["mktcap"], bget("bs_equity_owner"))
        items = []
        if fin:
            FN = cfg["financial"]
            items += [per_item(r["per"], r["ttm_ni"], FN["per_max"]), pbr_item(pbr, prob, FN["pbr_max"]),
                      roe_item(a, FN["roe_years"], FN["roe_min"])]
            why = "은행·금융지주는 적용하지 않음"
            for g, k, lab in [("그레이엄", "per_x_pbr", "PER × PBR"), ("그레이엄", "current", "유동비율"),
                              ("그레이엄", "no_loss", "적자 없음"), ("버핏", "debt", "부채비율"),
                              ("버핏", "margin_std", "영업이익률 안정"), ("버핏", "growth", "이익 성장 지속"),
                              ("린치", "peg", "PEG"), ("그린블라트", "magic", "마법공식 순위"), ("피오트로스키", "fscore", "F-스코어")]:
                items.append(item(g, k, lab, NA, why, ""))
            f_items = []
        else:
            items.append(per_item(r["per"], r["ttm_ni"], G["per_max"]))
            items.append(pbr_item(pbr, prob, G["pbr_max"]))
            rule = f"PER × PBR ≤ {G['per_x_pbr_max']:g}"
            if items[0]["status"] == FAIL and not ok(r["per"]) or items[1]["status"] == FAIL and not ok(pbr):
                items.append(item("그레이엄", "per_x_pbr", "PER × PBR", FAIL, "적자 또는 자본잠식", rule))
            elif ok(r["per"]) and ok(pbr):
                v = r["per"] * pbr
                items.append(item("그레이엄", "per_x_pbr", "PER × PBR", judge(v, G["per_x_pbr_max"]), f"{v:.1f}", rule))
            else:
                items.append(item("그레이엄", "per_x_pbr", "PER × PBR", LACK, "PER 또는 PBR 없음", rule))
            cr = div(bget("bs_cur_assets"), bget("bs_cur_liab"))
            rule = f"유동비율 ≥ {G['current_ratio_min']:g}배"
            items.append(item("그레이엄", "current", "유동비율", judge(cr, G["current_ratio_min"], le=False), x(cr, 2), rule)
                         if ok(cr) else item("그레이엄", "current", "유동비율", LACK, "유동자산·유동부채 없음", rule))
            items.append(no_loss_item(a, G["no_loss_years"]))
            items.append(roe_item(a, B["roe_years"], B["roe_min"]))
            eq_total = bget("bs_equity")
            dr = div(bget("bs_liab"), eq_total)
            rule = f"부채비율 ≤ {B['debt_ratio_max'] * 100:g}%"
            if ok(eq_total) and eq_total <= 0:
                items.append(item("버핏", "debt", "부채비율", FAIL, "자본잠식", rule))
            else:
                items.append(item("버핏", "debt", "부채비율", judge(dr, B["debt_ratio_max"]), p(dr, 0), rule)
                             if ok(dr) else item("버핏", "debt", "부채비율", LACK, "부채·자본 없음", rule))
            items.append(margin_std_item(a, B["op_margin_years"], B["op_margin_std_max"]))
            items.append(growth_item(a, B["growth_years"], B["growth_min_up"]))
            items.append(peg_item(r["per"], r["ttm_ni"], r.get("ni_e_growth", NAN), a, L))
            # 그린블라트: 순위는 모두 모은 뒤
            ebit = op4.get(t, NAN)
            debt = bget("bs_debt") if ok(bget("bs_debt")) else 0.0
            cash = bget("bs_cash") if ok(bget("bs_cash")) else 0.0
            ev = r["mktcap"] + debt - cash if ok(r["mktcap"]) else NAN
            cap_used = bget("bs_cur_assets") - bget("bs_cur_liab") + bget("bs_ppe")
            if ok(ebit) and ok(ev) and ev > 0 and ok(cap_used) and cap_used > 0:
                magic[t] = {"ey": ebit / ev, "roic": ebit / cap_used}
            items.append(item("그린블라트", "magic", "마법공식 순위", LACK,
                              "최근 4개 분기 영업이익 또는 재무상태표 없음", f"비금융 구성종목 중 상위 {GB['top_pct'] * 100:g}%"))
            f_items, fy = piotroski(a, shares, t)
            items.append(piotroski_item(f_items, fy, F["min_score"]))
        out[t] = {"items": items, "fscore_items": f_items, "financial": fin}

    # 그린블라트 순위: 이익수익률(EBIT/EV)과 자본수익률(ROIC) 각각 높은 순 → 순위 합이 작은 순
    if magic:
        m = pd.DataFrame(magic).T
        m["score"] = m["ey"].rank(ascending=False, method="min") + m["roic"].rank(ascending=False, method="min")
        m = m.sort_values(["score", "ey"], ascending=[True, False])
        m["pos"] = range(1, len(m) + 1)
        cut = math.ceil(len(m) * GB["top_pct"])
        for t, row in m.iterrows():
            it = next(i for i in out[t]["items"] if i["key"] == "magic")
            it.update(status=PASS if row["pos"] <= cut else FAIL, num=row["pos"] / len(m),
                      value=f"{int(row['pos'])}위 / {len(m)}개 (EBIT/EV {p(row['ey'])}, ROIC {p(row['roic'], 0)})")
    for v in out.values():
        st = [i["status"] for i in v["items"]]
        v.update(n_pass=st.count(PASS), n_app=st.count(PASS) + st.count(FAIL), n_lack=st.count(LACK))
        v.update(signal_of(v, cfg))
    return out


# ---------------------------------------------------------------- 종합 신호(신호등)

SIGNALS = {"good": "양호", "mid": "보통", "weak": "미흡", "hold": "판단 보류"}


PARTIAL_MAX = 0.7   # 미달 기준의 부분 점수 상한: 아깝게 놓쳐도 통과(1점)와는 차이를 둔다
LACK_CREDIT = 0.5   # 여러 기준이 있는 대가(그레이엄·버핏)에서 데이터 부족 기준은 중간값으로 친다(한두 기준만 보고 만점이 되지 않게)


def credit(i: dict, cfg: dict) -> float | None:
    """기준 하나의 점수 0~1. 통과 1, 미달 0. 단 한 줄 기준(PEG·마법공식·F-스코어)은 미달이어도 기준에 얼마나 가까운지
    부분 점수(최대 PARTIAL_MAX). 해당 없음·데이터 부족은 None(데이터 부족 처리는 signal_of 에서)."""
    if i["status"] == PASS:
        return 1.0
    if i["status"] != FAIL:
        return None
    n = i.get("num", NAN)
    if not ok(n):
        return 0.0
    if i["key"] == "peg":            # 기준(1배) 바로 위 0.7 → 2배 0
        lim = cfg["lynch"]["peg_max"]
        f = 1 - (n - lim) / lim
    elif i["key"] == "magic":        # 상위 20% 경계 0.7 → 상위 60% 0
        top = cfg["greenblatt"]["top_pct"]
        f = 1 - (n - top) / max(0.6 - top, 0.1)
    elif i["key"] == "fscore":       # 기준 점수 바로 아래 → 0.7 쪽, 2점 이하 0
        lo, hi = 2, cfg["piotroski"]["min_score"]
        f = (n - lo) / (hi - lo)
    else:
        return 0.0
    return PARTIAL_MAX * max(0.0, min(1.0, f))


def signal_of(v: dict, cfg: dict) -> dict:
    """종합 점수 = 대가별 점수(판정 가능한 기준 점수의 평균)를 다시 평균한 값 ×100. 대가마다 기준 수가 달라도(그레이엄 5개, 린치 1개)
    같은 무게가 되게 한다. 판정 가능한 기준이 절반 미만이거나 점수를 낸 대가가 너무 적으면 '판단 보류'."""
    S = cfg.get("signal", {})
    good, mid = S.get("good_min", 70), S.get("mid_min", 40)
    groups = {}
    multi = {g for g in GROUPS if sum(i["group"] == g and i["status"] != NA for i in v["items"]) > 1}
    for i in v["items"]:
        c = credit(i, cfg)
        if c is None and i["status"] == LACK and i["group"] in multi:
            c = LACK_CREDIT
        if c is not None:
            groups.setdefault(i["group"], []).append(c)
    by_group = {g: sum(cs) / len(cs) for g, cs in groups.items()}
    score = 100 * sum(by_group.values()) / len(by_group) if by_group else NAN
    need_groups = 2 if v["financial"] else 3
    if not by_group or v["n_app"] < (v["n_app"] + v["n_lack"]) / 2 or len(by_group) < need_groups:
        sig = "hold"
    else:
        sig = "good" if score >= good else "mid" if score >= mid else "weak"
    return {"score": score, "signal": sig, "group_score": by_group}


def to_frame(res: dict[str, dict], asof) -> pd.DataFrame:
    """저장용: 종목·기준별 한 줄(피오트로스키 9개 항목 포함)."""
    rows = []
    for t, v in res.items():
        for i in v["items"] + v["fscore_items"]:
            rows.append({"asof": pd.Timestamp(asof), "ticker": t, **i})
    return pd.DataFrame(rows, columns=["asof", "ticker", "group", "key", "label", "status", "value", "rule"])
