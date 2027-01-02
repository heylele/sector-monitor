"""3단계 대시보드(정적 웹페이지) 생성: python -m sector_monitor.dashboard

data/ 의 계산 결과를 읽어 site/ 에 HTML을 만든다(서버 불필요, 파일을 바로 열어도 됨).
  site/index.html            첫 화면: 업종지수 비교, 업종 바로가기, 실적 발표 일정, 이익 전망 변화, 수익률, 자금 흐름
  site/sector/<업종>.html    업종 상세: 구성 기업 표(주가·밸류에이션·실적 프리뷰), 기업 정보 창, 공시, 그래프, 스크리닝
  site/assets/               plotly.min.js(Plotly 그래프 라이브러리), app.js(그리기), style.css
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import math
import shutil
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pandas as pd
import plotly
import yaml

from . import adjust, commentary, consensus, disclosures, metrics, preview, screening, storage, universe
from .settings import DATA_DIR, KST, ROOT, load_config, now_kst, setup_logging

SITE_DIR = ROOT / "site"
COMPANIES_PATH = ROOT / "config" / "companies.yaml"
WEB_DIR = Path(__file__).parent / "web"
SURGE_RATIO = 1.5      # metrics.SURGE_RATIO 와 같은 값(README 결정 7)
TOP_N = 5
TRILLION = 1e12


# ---------------------------------------------------------------- 공통

def esc(s: object) -> str:
    return html.escape(str(s))


def page_name(sector: str) -> str:
    """업종 상세 페이지 파일 이름(파일 이름에 못 쓰는 문자만 바꾼다)."""
    bad = '<>:"/\\|?*'
    return "".join("_" if c in bad else c for c in sector).strip() + ".html"


def sector_href(sector: str, from_sector_page: bool = False) -> str:
    return ("" if from_sector_page else "sector/") + quote(page_name(sector))


def clean(v):
    """JSON 용: NaN/inf → null, numpy 값 → 파이썬 값."""
    if isinstance(v, dict):
        return {k: clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [clean(x) for x in v]
    if hasattr(v, "item") and not isinstance(v, (str, bytes)):
        v = v.item()
    if isinstance(v, float):
        return None if not math.isfinite(v) else v
    return v


def rounded(s: pd.Series, nd: int = 3) -> list:
    return [None if pd.isna(v) else round(float(v), nd) for v in s]


def dates(s: pd.Series) -> list[str]:
    return [d.strftime("%Y-%m-%d") for d in pd.to_datetime(s)]


def pct(v: float | None, signed: bool = True) -> str:
    if v is None or pd.isna(v):
        return "–"
    return f"{v * 100:+.1f}%" if signed else f"{v * 100:.1f}%"


def updown(v: float | None) -> str:
    if v is None or pd.isna(v) or v == 0:
        return ""
    return "up" if v > 0 else "down"


def won(v: float) -> str:
    if pd.isna(v):
        return "–"
    if abs(v) >= TRILLION:
        return f"{v / TRILLION:,.1f}조원"
    return f"{v / 1e8:,.0f}억원"


def fmt_kst(iso: str | None) -> str:
    if not iso:
        return "기록 없음"
    t = datetime.fromisoformat(iso)
    if t.tzinfo is not None:
        t = t.astimezone(KST)
    return t.strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------- 입력

def load_inputs(data_dir: Path) -> dict:
    def pq(name):
        return storage.read(data_dir / f"{name}.parquet")

    def js(name):
        p = data_dir / f"{name}.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    return {
        "daily": pq("sector_daily_kr"), "flow": pq("sector_flow_kr"),
        "quarterly": pq("sector_quarterly_kr"), "lag": pq("sector_lag_kr"),
        "prices": pq("prices_kr"), "cons": pq("constituents_kr"), "earnings": pq("earnings_kr"),
        "prefs": pq(universe.PREF_PATH.stem), "consensus": consensus.latest(data_dir / consensus.PATH.name),
        "disclosures": disclosures.dedupe_corrections(pq(disclosures.PATH.stem)),
        "status_disc": js("status_disclosures_kr"), "status_prev": js(preview.STATUS.stem),
        "preview": preview.load_view(data_dir),
        "raw": pq("earnings_raw_kr"), "fund": pq("fundamentals_kr"),
        "status": js("status_kr"), "status_earn": js("status_earnings_kr"), "status_cns": js("status_consensus_kr"),
    }


# ---------------------------------------------------------------- 기업별 지표

RET_DAYS = {"ret_1w": 5, "ret_1m": 21, "ret_3m": 63, "ret_1y": 252}   # 업종 수익률과 같은 거래일 수


def latest_ttm(earn: pd.DataFrame, asof: pd.Timestamp) -> pd.DataFrame:
    """asof 날까지 공시된 최근 4개 분기(TTM) 지배주주 순이익. 업종 PER과 같은 규칙
    (공시일 이후에만 반영, 마지막 분기말이 270일보다 오래되면 버림). 열: ticker, ttm_ni, ttm_end."""
    if earn.empty:
        return pd.DataFrame(columns=["ticker", "ttm_ni", "ttm_end"])
    t = metrics.ttm_net_income(earn)
    t = t[t["available"] <= asof].sort_values("available").drop_duplicates("ticker", keep="last")
    t = t[(asof - t["ttm_end"]).dt.days <= metrics.TTM_MAX_AGE_DAYS]
    return t[["ticker", "ttm_ni", "ttm_end"]]


def last_reported_quarter(earn: pd.DataFrame, asof: pd.Timestamp) -> dict[str, str]:
    """종목별로 asof 까지 실적이 공시된 마지막 분기(예: '2026Q3')."""
    if earn.empty:
        return {}
    e = earn[(earn["filed"] <= asof) & earn["net_income"].notna()]
    return e.groupby("ticker")["quarter"].max().to_dict()


def sparkline(y: list[float], w: int = 92, h: int = 26) -> str:
    """최근 1년 주가 미니 그래프(SVG). 1년 전보다 오르면 빨강, 내리면 파랑."""
    y = [v for v in y if v is not None and not pd.isna(v)]
    if len(y) < 2:
        return ""
    step = max(1, len(y) // 60)
    pts = y[::step] + ([y[-1]] if (len(y) - 1) % step else [])
    lo, hi = min(pts), max(pts)
    span = (hi - lo) or 1
    xy = " ".join(f"{i * (w - 2) / (len(pts) - 1) + 1:.1f},{h - 2 - (v - lo) / span * (h - 4):.1f}" for i, v in enumerate(pts))
    color = "#d7263d" if pts[-1] >= pts[0] else "#1f5fbf"
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" aria-label="최근 1년 주가 추이">'
            f'<polyline points="{xy}" fill="none" stroke="{color}" stroke-width="1.5"/></svg>')


NAN = float("nan")


def _pos(v) -> bool:
    return v is not None and pd.notna(v) and v > 0


def company_stats(mem: pd.DataFrame, adj: pd.DataFrame, ttm: pd.DataFrame, last_date: pd.Timestamp,
                  caps: pd.DataFrame | None = None, cns: pd.DataFrame | None = None,
                  reported: dict[str, str] | None = None) -> pd.DataFrame:
    """지금 구성종목별 지표.
    caps: 마지막 날 회사 전체 시총·주식수(보통주+우선주, 열 ticker/mktcap_total/shares_total). 없으면 보통주만.
    cns: 종목별 최신 컨센서스(consensus.latest). reported: 종목별 실적이 나온 마지막 분기."""
    ttm = ttm.set_index("ticker")
    caps = caps.set_index("ticker") if caps is not None and not caps.empty else pd.DataFrame()
    cns = cns.set_index("ticker") if cns is not None and not cns.empty else pd.DataFrame()
    reported = reported or {}
    rows = []
    for _, m in mem.iterrows():
        t = m["ticker"]
        p = adj[(adj["ticker"] == t) & (adj["date"] <= last_date)].sort_values("date")
        if p.empty or p["date"].iloc[-1] != last_date:
            continue  # 오늘 거래되지 않은 종목(거래정지 등)은 표에서 뺀다
        a = p["adj_close"].to_numpy()
        last = p.iloc[-1]
        cap = caps["mktcap_total"].get(t, last["mktcap"]) if not caps.empty else last["mktcap"]
        shares = caps["shares_total"].get(t, last["shares"]) if not caps.empty else last["shares"]
        ni = ttm["ttm_ni"].get(t, NAN)
        c = cns.loc[t] if t in cns.index else None
        eps_e = c["eps_e"] if c is not None else NAN
        ni_e = c["ni_e"] if c is not None else NAN
        ni_prev = c["ni_prev"] if c is not None else NAN
        nq = c["nq"] if c is not None and pd.notna(c["nq"]) else None
        nq_ok = nq is not None and (t not in reported or str(nq) > reported[t])  # 이미 실적이 나온 분기 추정치는 안 씀
        r = {"ticker": t, "name": m["name"], "close": last["close"], "mktcap": cap, "shares": shares,
             "ttm_ni": ni,
             "eps": ni / shares if pd.notna(ni) and _pos(shares) else NAN,
             "per": cap / ni if pd.notna(cap) and _pos(ni) else NAN,
             "fy_e": c["fy"] if c is not None and pd.notna(c["fy"]) else None,
             "eps_e": eps_e, "ni_e": ni_e,
             "per_e": last["close"] / eps_e if _pos(eps_e) else NAN,
             "ni_e_growth": ni_e / ni_prev - 1 if _pos(ni_e) and _pos(ni_prev) else NAN,
             "ni_e_ctrl": eps_e * shares if pd.notna(eps_e) and _pos(shares) else NAN,  # 지배주주 기준 예상 순이익(업종 합산용)
             "nq": nq if nq_ok else None, "nq_ni_e": c["nq_ni_e"] if c is not None and nq_ok else NAN,
             "spark": list(a[-252:])}
        for k, n in RET_DAYS.items():
            r[k] = a[-1] / a[-1 - n] - 1 if len(a) > n and a[-1 - n] > 0 else NAN
        rows.append(r)
    cols = ["ticker", "name", "close", "mktcap", "shares", "ttm_ni", "eps", "per", "fy_e", "eps_e", "ni_e", "per_e",
            "ni_e_growth", "ni_e_ctrl", "nq", "nq_ni_e", "spark", *RET_DAYS]
    return pd.DataFrame(rows, columns=cols).sort_values("mktcap", ascending=False).reset_index(drop=True)


def avg_per(stats: pd.DataFrame, col: str = "per") -> tuple[float, float, int]:
    """기업 PER 단순평균·중앙값(적자·실적 없는 기업 제외)과 계산에 쓴 기업 수."""
    p = stats[col].dropna() if col in stats else pd.Series(dtype=float)
    return (p.mean(), p.median(), len(p)) if len(p) else (NAN, NAN, 0)


def sector_forward_per(stats: pd.DataFrame) -> tuple[float, float]:
    """업종 예상 PER = 추정치 있는 기업의 시총 합 ÷ 예상 지배주주 순이익 합. (값, 시총 커버리지)."""
    if stats.empty:
        return NAN, 0.0
    has = stats["ni_e_ctrl"].notna() & stats["mktcap"].notna()
    ni = stats.loc[has, "ni_e_ctrl"].sum()
    cov = stats.loc[has, "mktcap"].sum() / stats["mktcap"].sum() if stats["mktcap"].sum() else 0.0
    return (stats.loc[has, "mktcap"].sum() / ni if has.any() and ni > 0 else NAN), cov


def per_text(v: float) -> str:
    return "–" if v is None or pd.isna(v) else f"{v:.1f}배"


def _num(v, nd=6):
    return "" if v is None or pd.isna(v) else f' data-v="{v:.{nd}g}"'


def _table(head: list[str], rows: list[str], tid: str, unsortable=(1,)) -> str:
    ths = "".join(f'<th data-col="{i}"{"" if i in unsortable else " class=\"sort\""}>{h}</th>' for i, h in enumerate(head))
    return (f'<div class="tscroll"><table class="t sortable sticky1" id="{tid}"><thead><tr>' + ths
            + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>")


def _name_cell(r, badges: dict | None = None) -> str:
    """기업 이름(누르면 사업 내용·매출 구성 창이 열린다)."""
    b = (badges or {}).get(r["ticker"], "")
    return (f'<td data-v="{esc(r["name"])}"><a class="co" href="#co-{esc(r["ticker"])}">{esc(r["name"])}</a>'
            f'<div class="muted">{esc(r["ticker"])}{b}</div></td>')


# ---------------------------------------------------------------- 강조(하이라이트)

GAP_TH = 0.30      # 예상 PER이 지금 PER보다 30% 이상 낮거나 높으면 강조
LOW_BASE_PER = 100  # 지금 PER이 이보다 높으면 최근 이익이 아주 작아(저이익 기저) 예상 이익 증가율이 부풀려 보인다
GAP_LABEL = {"up": "이익 증가 기대", "turn_up": "흑자 전환 예상", "down": "이익 감소 우려", "turn_down": "적자 전환 예상"}


def per_gap(r) -> tuple[str | None, float]:
    """(종류, 예상 이익 증가율 = 지금 PER ÷ 예상 PER − 1). 이익 증가 기대는 +, 감소 우려는 −.
    종류는 예상 PER ÷ 지금 PER로 가른다: up/down(30% 넘게 낮음/높음), turn_up(적자→흑자 예상), turn_down(흑자→적자 예상)."""
    per, per_e, ni, eps_e = r["per"], r["per_e"], r["ttm_ni"], r["eps_e"]
    if pd.notna(per) and pd.notna(per_e):
        ratio = per_e / per
        kind = "up" if ratio <= 1 - GAP_TH else "down" if ratio >= 1 + GAP_TH else None
        return kind, per / per_e - 1
    if pd.notna(ni) and ni <= 0 and _pos(eps_e):
        return "turn_up", NAN
    if _pos(ni) and pd.notna(eps_e) and eps_e <= 0:
        return "turn_down", NAN
    return None, NAN


def gap_tag(kind: str | None, g: float) -> str:
    if not kind:
        return ""
    cls = "good" if kind in ("up", "turn_up") else "bad"
    return f'<span class="tag {cls}">{GAP_LABEL[kind]}{f" {g * 100:+.0f}%" if pd.notna(g) else ""}</span>'


def _sector_links_inline(sector: str | list[str] | None) -> str:
    secs = [sector] if isinstance(sector, str) else (sector or [])
    return "".join(f' <a class="muted" href="{sector_href(x)}">{esc(x)}</a>' for x in secs)


def _dedupe(items: list[tuple], sec_idx: int = 3) -> list[tuple]:
    """한 기업이 여러 업종에 있으면(예: 주성엔지니어링 = 반도체·반도체소부장) 처음 것만 남기고 업종 이름을 합친다."""
    seen: dict[str, list] = {}
    out = []
    for it in items:
        t = it[0]["ticker"]
        if t in seen:
            seen[t][sec_idx].append(it[sec_idx])
            continue
        row = list(it)
        row[sec_idx] = [it[sec_idx]]
        seen[t] = row
        out.append(row)
    return [tuple(r) for r in out]


def _gap_item(r, kind, g, sector: str | list[str] | None = None) -> str:
    where = _sector_links_inline(sector)
    now = per_text(r["per"]) if pd.notna(r["per"]) else "적자"
    fwd = per_text(r["per_e"]) if pd.notna(r["per_e"]) else "적자"
    low = (f' <span class="tag lowbase" title="지금 PER이 {LOW_BASE_PER}배를 넘어 최근 이익이 아주 작습니다. '
           f'이익이 조금만 늘어도 증가율이 크게 나옵니다.">저이익 기저</span>'
           if pd.notna(r["per"]) and r["per"] > LOW_BASE_PER else "")
    page = sector_href(sector if isinstance(sector, str) else sector[0]) if sector else ""
    return f'<li><a class="co" href="{page}#co-{esc(r["ticker"])}">{esc(r["name"])}</a>{where}<span class="v">PER {now} → 예상 {fwd}</span>{gap_tag(kind, g)}{low}</li>'


def _gap_order(it) -> float:
    """정렬 값: 예상 이익 증가율. 흑자 전환은 맨 위(증가 기대), 적자 전환은 맨 위(감소 우려)."""
    return it[2] if pd.notna(it[2]) else (math.inf if it[1] == "turn_up" else -math.inf)


def gap_lists(items: list[tuple]) -> str:
    """items: (행, 종류, 차이, 업종|None). 이익 증가 기대 / 감소 우려 두 목록."""
    ups = sorted([i for i in items if i[1] in ("up", "turn_up")], key=_gap_order, reverse=True)
    downs = sorted([i for i in items if i[1] in ("down", "turn_down")], key=_gap_order)

    def ul(xs, empty):
        return "<ul class=\"hl\">" + ("".join(_gap_item(*x) for x in xs) or f'<li class="muted">{empty}</li>') + "</ul>"
    return ('<div class="hl-grid">'
            f'<div><h3>📈 예상 PER이 30% 이상 낮음 — 이익 증가 기대</h3>{ul(ups, "해당 기업 없음")}</div>'
            f'<div><h3>📉 예상 PER이 30% 이상 높음 — 이익 감소 우려</h3>{ul(downs, "해당 기업 없음")}</div></div>')


def highlight_section(stats: pd.DataFrame) -> str:
    items = [(r, *per_gap(r), None) for _, r in stats.iterrows()]
    items = [i for i in items if i[1]]
    return f"""
<section class="card" id="outlook">
  <h2>이익 전망 변화</h2>
  <p class="sub">증권사 예상 순이익으로 계산한 예상 PER이 지금 PER과 크게 다르면, 증권사들이 올해 이익이 지난 4개 분기보다 크게 늘거나 줄 것으로 본다는 뜻입니다. %는 예상 이익 증가율(지금 PER ÷ 예상 PER − 1)입니다.</p>
  {gap_lists(items)}
</section>"""


# ---------------------------------------------------------------- 스크리닝 결과(README 결정 30)

SC_TAG = {screening.PASS: "pass", screening.FAIL: "fail", screening.NA: "na", screening.LACK: "lack"}
SC_ICON = {screening.PASS: "✓", screening.FAIL: "✗", screening.NA: "–", screening.LACK: "?"}
SC_NOTE = "투자 권유가 아닌 기준 점검 결과입니다. 기준을 통과했다고 좋은 투자처라는 뜻이 아니며, 숫자에 드러나지 않는 사정은 따로 확인해야 합니다."


def sc_tag(status: str, text: str | None = None) -> str:
    return f'<span class="tag sc-{SC_TAG[status]}">{SC_ICON[status]} {esc(text or status)}</span>'


SIG_RANK = {"good": 0, "mid": 1, "weak": 2, "hold": 3}


def signal_tag(v: dict) -> str:
    """신호등: 초록 양호·노랑 보통·주황 미흡·회색 판단 보류. 상승·하락의 빨강·파랑과 겹치지 않게 하고 글자를 함께 쓴다(결정 18·23).
    마우스를 올리면 대가별 점수."""
    sig, sc = v["signal"], v["score"]
    tip = " · ".join(f"{g} {x * 100:.0f}" for g, x in v["group_score"].items())
    if sig == "hold":
        tip = f"판정 가능한 기준이 적어 보류 ({v['n_app']}개 판정, {v['n_lack']}개 데이터 부족)" + (f" · {tip}" if tip else "")
    num = "" if sig == "hold" or pd.isna(sc) else f" <b>{sc:.0f}</b>"
    return f'<span class="sig sig-{sig}" title="{esc(tip)}"><i></i>{screening.SIGNALS[sig]}{num}</span>'


def sc_order(comp: pd.DataFrame, res: dict) -> list:
    """종합 신호(양호 → 보통 → 미흡 → 보류), 같은 신호 안에서는 종합 점수 높은 순, 같으면 통과 기준 수."""
    rows = [r for _, r in comp.iterrows() if r["ticker"] in res]

    def key(r):
        v = res[r["ticker"]]
        sc = v["score"] if pd.notna(v["score"]) else -1
        return (SIG_RANK[v["signal"]], -sc, -v["n_pass"], r["name"])
    return sorted(rows, key=key)


SIG_LEGEND = ('<p class="sub sig-legend"><b>종합 신호</b>: '
              + " ".join(f'<span class="sig sig-{k}"><i></i>{screening.SIGNALS[k]}</span>' for k in ("good", "mid", "weak", "hold"))
              + ' — 다섯 대가의 점수를 같은 무게로 평균한 0~100점입니다(70점 이상 양호, 40점 이상 보통). '
              'PEG·마법공식·F-스코어는 미달이어도 기준에 가까우면 부분 점수를 줍니다. 판정 가능한 기준이 절반이 안 되면 판단 보류. '
              '신호에 마우스를 올리면 대가별 점수가 보입니다.</p>')


def _group_cell(items: list[dict], group: str) -> str:
    g = [i for i in items if i["group"] == group]
    if not g or all(i["status"] == screening.NA for i in g):
        return '<td class="muted">해당 없음</td>'
    if len(g) == 1:   # 린치·그린블라트·피오트로스키는 한 기준: 값까지 보여 준다
        i = g[0]
        short = i["value"].split(" (")[0] if i["status"] in (screening.PASS, screening.FAIL) else i["status"]
        return f'<td data-v="{["미달", "데이터 부족", "통과"].index(i["status"]) if i["status"] != screening.NA else ""}">{sc_tag(i["status"], short)}</td>'
    app = [i for i in g if i["status"] != screening.NA]
    n_pass = sum(i["status"] == screening.PASS for i in app)
    lack = sum(i["status"] == screening.LACK for i in app)
    extra = f' <span class="muted">부족 {lack}</span>' if lack else ""
    return f'<td data-v="{n_pass}"><b>{n_pass}</b>/{len(app)}{extra}</td>'


def screening_table(comp: pd.DataFrame, res: dict) -> str:
    """기업 이름을 누르면 아래 종목별 카드가 열린다."""
    rows = []
    for r in sc_order(comp, res):
        v = res[r["ticker"]]
        items = v["items"]
        rate = v["n_pass"] / v["n_app"] if v["n_app"] else 0
        sv = (3 - SIG_RANK[v["signal"]]) * 1000 + (v["score"] if pd.notna(v["score"]) else 0)
        rows.append(f'<tr><td data-v="{esc(r["name"])}"><a href="#sc-{esc(r["ticker"])}"><b>{esc(r["name"])}</b></a>'
                    f'<div class="muted">{esc(r["ticker"])}{" · 금융" if v["financial"] else ""}</div></td>'
                    f'<td data-v="{sv:.2f}">{signal_tag(v)}</td>'
                    f'<td data-v="{v["n_pass"] + rate / 100:.4f}"><b>{v["n_pass"]}</b>/{v["n_app"] + v["n_lack"]}'
                    + (f' <span class="muted">부족 {v["n_lack"]}</span>' if v["n_lack"] else "") + "</td>"
                    + "".join(_group_cell(items, g) for g in screening.GROUPS) + "</tr>")
    if not rows:
        return '<div class="empty">스크리닝할 기업 데이터가 없습니다.</div>'
    head = ["기업", "종합 신호<br><small>0~100점</small>", "통과<br><small>통과 / 적용 기준</small>", "그레이엄<br><small>5개 기준</small>", "버핏<br><small>4개 기준</small>",
            "린치<br><small>PEG</small>", "그린블라트<br><small>마법공식 순위</small>", "피오트로스키<br><small>F-스코어</small>"]
    return _table(head, rows, "screen", unsortable=())


def screening_cards(comp: pd.DataFrame, res: dict) -> str:
    """종목별 체크리스트 카드: 기준마다 통과/미달·실제 값·기준값. 표에서 이름을 누르면 해당 카드가 열린다."""
    cards = []
    for r in sc_order(comp, res):
        v = res[r["ticker"]]
        trs = []
        for i in v["items"]:
            trs.append(f'<tr><td>{esc(i["group"])} · {esc(i["label"])}</td><td>{sc_tag(i["status"])}</td>'
                       f'<td>{esc(i["value"])}</td><td class="muted">{esc(i["rule"])}</td></tr>')
            if i["key"] == "fscore" and v["fscore_items"]:
                sub = "".join(f'<li>{sc_tag(f["status"], f["label"])} <span class="muted">{esc(f["value"])}</span></li>'
                              for f in v["fscore_items"])
                trs.append(f'<tr class="fsub"><td colspan="4"><ul class="fs">{sub}</ul></td></tr>')
        cards.append(
            f'<details class="sc-card" id="sc-{esc(r["ticker"])}"><summary><b>{esc(r["name"])}</b> '
            f'<span class="muted">{esc(r["ticker"])}</span> {signal_tag(v)} <span class="sc-sum">통과 {v["n_pass"]} · 미달 {v["n_app"] - v["n_pass"]}'
            + (f' · 데이터 부족 {v["n_lack"]}' if v["n_lack"] else "") + "</span></summary>"
            '<div class="tscroll"><table class="t sc"><thead><tr><th>기준</th><th>결과</th><th>실제 값</th><th>기준값</th></tr></thead><tbody>'
            + "".join(trs) + "</tbody></table></div></details>")
    return '<div class="sc-cards">' + "".join(cards) + "</div>"


def screening_section(comp: pd.DataFrame, res: dict) -> str:
    """업종 페이지: 통과 기준이 많은 순 표 + 종목별 체크리스트 카드."""
    if not res:
        return ""
    return f"""
<section class="card" id="screening">
  <h2>스크리닝 결과</h2>
  <p class="sub">그레이엄·버핏·린치·그린블라트·피오트로스키의 기준을 지금 숫자에 대어 본 결과입니다. 종합 신호가 좋은 순서이고, 기업 이름을 누르면 아래에서 기준별 실제 값을 볼 수 있습니다. 은행·금융지주는 PER·PBR·ROE만 봅니다.</p>
  {SIG_LEGEND}
  {screening_table(comp, res)}
  <h3 class="mt">종목별 체크리스트</h3>
  {screening_cards(comp, res)}
  <p class="disclaimer">⚠ {SC_NOTE}</p>
</section>"""


def market_highlights(comps: dict[str, pd.DataFrame], top: int = 8, orders_html: str = "") -> str:
    """첫 화면: 전체 업종에서 예상 PER이 지금 PER과 크게 다른 기업(이익 전망 변화)과 최근 수주."""
    gaps = []
    for sec, st in comps.items():
        for _, r in st.iterrows():
            kind, g = per_gap(r)
            if kind:
                gaps.append((r, kind, g, sec))
    # 목록이 길어지지 않게 위에서 top 개씩
    ups = _dedupe(sorted([g for g in gaps if g[1] in ("up", "turn_up")], key=_gap_order, reverse=True))[:top]
    downs = _dedupe(sorted([g for g in gaps if g[1] in ("down", "turn_down")], key=_gap_order))[:top]
    return f"""
<section class="card">
  <h2>이익 전망 변화와 수주 (전체 업종)</h2>
  <p class="sub">예상 PER은 증권사 추정치(올해 연간) 기준입니다. %는 예상 이익 증가율(지금 PER ÷ 예상 PER − 1)입니다. 각 목록 상위 {top}개.</p>
  {gap_lists(ups + downs)}
  {orders_html}
</section>"""


# ---------------------------------------------------------------- 공시

DART_VIEW = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={}"
SHOW_DAYS = 90      # 업종 화면에 보여 줄 공시 기간
ORDER_DAYS = 30     # '최근 수주' 표시 기간
NEW_DAYS = 7        # '새 공시' 표시 기간
CAT_ORDER = [c for c, _ in disclosures.CATEGORIES]


def recent(disc: pd.DataFrame, last_date: pd.Timestamp, days: int, tickers=None) -> pd.DataFrame:
    if disc.empty:
        return disc
    d = disc[disc["rcept_dt"] > last_date - pd.Timedelta(days=days)]
    return d[d["ticker"].isin(tickers)] if tickers is not None else d


NEW_ORDER_DAYS = 60   # 계약일이 이보다 오래된 정정 공시(옛 계약 변경)는 '새 수주'로 세지 않는다


def is_order(r, last_date: pd.Timestamp | None = None) -> bool:
    """새 수주인지: 수주 공시이고, 해지가 아니고, 계약일이 최근(정정으로 다시 나온 옛 계약 제외)."""
    if r["category"] != "수주" or "해지" in r["report_nm"]:
        return False
    cd = r.get("contract_date")
    if last_date is not None and isinstance(cd, str) and cd:
        return pd.Timestamp(cd) >= last_date - pd.Timedelta(days=NEW_ORDER_DAYS)
    return True


def disclosure_badges(disc: pd.DataFrame, last_date: pd.Timestamp) -> dict[str, str]:
    """종목별 이름 옆 표시: 최근 30일 수주 건수, 최근 7일 주요 공시."""
    out: dict[str, str] = {}
    if disc.empty:
        return out
    for t, g in recent(disc, last_date, ORDER_DAYS).groupby("ticker"):
        tags = []
        n = sum(is_order(r, last_date) for _, r in g.iterrows())
        if n:
            tags.append(f'<span class="tag order" title="최근 {ORDER_DAYS}일 수주 공시">수주 {n}</span>')
        if (g["rcept_dt"] > last_date - pd.Timedelta(days=NEW_DAYS)).any():
            tags.append(f'<span class="tag news" title="최근 {NEW_DAYS}일 주요 공시">새 공시</span>')
        if tags:
            out[t] = " " + " ".join(tags)
    return out


def contract_line(r) -> str:
    """수주 공시 한 줄 요약: 금액 · 매출액 대비 · 상대 · 내용 · 기간."""
    bits = []
    if pd.notna(r.get("contract_amt")):
        bits.append(f"<b>{won(r['contract_amt'])}</b>")
    if pd.notna(r.get("sales_ratio")):
        bits.append(f"매출액 대비 <b>{r['sales_ratio']:.1f}%</b>")
    for k in ("counterparty", "contract_desc", "region"):
        v = r.get(k)
        if isinstance(v, str) and v and v != "-":
            bits.append(esc(v))
    if isinstance(r.get("contract_start"), str) and isinstance(r.get("contract_end"), str):
        bits.append(f"{r['contract_start']} ~ {r['contract_end']}")
    return " · ".join(bits)


def _disc_item(r, name: str, sector: str | None = None) -> str:
    cat = r["category"]
    cls = "order" if cat == "수주" else "cat"
    where = f' <a class="muted" href="{sector_href(sector)}">{esc(sector)}</a>' if sector else ""
    line = contract_line(r) if cat == "수주" else ""
    summ = r.get("summary")
    detail = (f'<details><summary>내용 보기</summary><p>{esc(summ)}</p></details>'
              if isinstance(summ, str) and summ else "")
    fix = ' <span class="muted">(정정)</span>' if r.get("correction") else ""
    return (f'<li data-cat="{esc(cat)}"><div class="dh"><span class="muted">{r["rcept_dt"]:%m-%d}</span> '
            f'<b>{esc(name)}</b>{where} <span class="tag {cls}">{esc(cat)}</span></div>'
            f'<div><a href="{DART_VIEW.format(r["rcept_no"])}" target="_blank" rel="noopener">{esc(r["report_nm"])}</a>{fix}</div>'
            + (f'<div class="cl">{line}</div>' if line else "") + detail + "</li>")


def disclosure_section(disc: pd.DataFrame, names: dict[str, str], last_date: pd.Timestamp) -> str:
    d = recent(disc, last_date, SHOW_DAYS, list(names))
    if d.empty:
        body = '<div class="empty">최근 90일 동안 주요 공시가 없습니다(또는 아직 공시를 수집하지 않았습니다).</div>'
        chips = ""
    else:
        d = d.sort_values(["rcept_dt", "rcept_no"], ascending=False)
        cats = [c for c in CAT_ORDER if c in set(d["category"])]
        counts = d["category"].value_counts()
        chips = ('<div class="chips" id="disc-filter"><button type="button" class="on" data-cat="">전체 ' + str(len(d)) + "</button>"
                 + "".join(f'<button type="button" data-cat="{esc(c)}">{esc(c)} {counts[c]}</button>' for c in cats) + "</div>")
        body = '<ul class="disc" id="disc-list">' + "".join(_disc_item(r, names.get(r["ticker"], r["ticker"])) for _, r in d.iterrows()) + "</ul>"
    return f"""
<section class="card" id="disclosures">
  <h2>최근 주요 공시 (90일)</h2>
  <p class="sub">수주·실적·자사주·증자·배당·투자·합병/분할 등 투자 판단에 쓰일 만한 공시만 모았습니다(임원 지분 변동 같은 일상 공시는 뺐습니다). 제목을 누르면 DART 원문이 열립니다.</p>
  {chips}
  {body}
</section>"""


def market_orders(disc: pd.DataFrame, comps: dict[str, pd.DataFrame], last_date: pd.Timestamp, top: int = 10) -> str:
    """첫 화면: 최근 30일 수주 공시(매출액 대비 비율이 큰 순)."""
    sec_of, name_of = {}, {}
    for sec, st in comps.items():
        for _, r in st.iterrows():
            sec_of.setdefault(r["ticker"], sec)
            name_of[r["ticker"]] = r["name"]
    d = recent(disc, last_date, ORDER_DAYS, list(name_of))
    if not d.empty:
        d = d[[is_order(r, last_date) for _, r in d.iterrows()]]
    if d.empty:
        items = '<li class="muted">최근 30일 수주 공시가 없습니다.</li>'
    else:
        d = d.sort_values(["sales_ratio", "contract_amt"], ascending=False, na_position="last").head(top)
        items = "".join(_disc_item(r, name_of[r["ticker"]], sec_of[r["ticker"]]) for _, r in d.iterrows())
    return f'<div><h3>📝 최근 {ORDER_DAYS}일 수주 공시 (매출액 대비 비율 큰 순)</h3><ul class="disc">{items}</ul></div>'


def comment_box(lines: list[str], title: str = "한눈에 보기") -> str:
    if not lines:
        return ""
    return (f'<div class="comment"><b>💬 {title}</b><ul>' + "".join(f"<li>{esc(x)}</li>" for x in lines)
            + '</ul><div class="muted">숫자를 바탕으로 자동으로 만든 요약입니다. 원인 분석이나 투자 권유가 아닙니다.</div></div>')


# ---------------------------------------------------------------- 실적 프리뷰(README 결정 29)

METRIC_LABEL = {"op": "영업이익", "ni": "순이익"}
WEEKDAY = "월화수목금토일"
UPCOMING_DAYS = 14
RECENT_DAYS = 14
SCREEN_NOTE = ("<b>스크리닝 결과</b>: 기준값은 config/screening.yaml 에서 바꿀 수 있습니다. PER은 최근 4개 분기 지배주주 순이익, "
               "PBR은 시가총액(보통주+우선주) ÷ 최근 보고서의 지배주주 자본, ROE·적자·이익 성장·영업이익률은 DART 사업보고서 연간 값입니다. "
               "PEG의 이익 증가율은 증권사 예상(올해 순이익 ÷ 작년)이 있으면 그것을, 없으면 최근 3년 연평균 증가율을 씁니다. "
               "그린블라트 EBIT은 최근 4개 분기 영업이익, EV = 시가총액 + 이자부 부채(차입금·사채·리스부채 계정 합, 근사값) − 현금, "
               "ROIC = EBIT ÷ (유동자산 − 유동부채 + 유형자산)입니다. 피오트로스키 '장기부채 비율'은 비유동부채 ÷ 자산으로 근사합니다. "
               "데이터가 모자라 판정할 수 없는 기준은 '데이터 부족'으로 표시하고 순위 계산(통과율)에서 뺍니다. 투자 권유가 아닌 기준 점검 결과입니다.")
PREVIEW_NOTE = ("<b>실적 프리뷰</b>: 분기 컨센서스·추정치 변화·서프라이즈·투자의견·목표주가는 WiseReport(네이버 증권 종목분석 화면의 "
                "FnGuide 데이터)에서 받습니다. 서프라이즈 = (처음 발표된 실적 − 발표 직전 컨센서스) ÷ |컨센서스|, ±5%를 넘으면 상회·하회. "
                "발표 예정일의 <b>확정</b>은 DART 기업설명회(IR) 공시 중 실적 발표 목적인 것의 행사일, <b>추정</b>은 작년 같은 분기 발표일 + 52주"
                "(근거가 없거나 너무 늦으면 정기보고서 제출기한)입니다. 증권사 분석이 없는 중소형주는 컨센서스가 없습니다(–).")


def q_label(q: str | None) -> str:
    """'2026Q4' → '26년 4분기'."""
    if not isinstance(q, str) or "Q" not in q:
        return "–"
    return f"{q[2:4]}년 {q[-1]}분기"


def date_label(d) -> str:
    if d is None or pd.isna(d):
        return "–"
    d = pd.Timestamp(d)
    return f"{d:%m-%d}({WEEKDAY[d.weekday()]})"


def kind_tag(kind: str | None, basis: str | None) -> str:
    if not kind:
        return ""
    cls = "conf" if kind == "확정" else "est"
    return f' <span class="tag {cls}" title="{esc(basis or "")}">{esc(kind)}</span>'


def surprise_tag(p: float, cls: str | None, q: str | None = None) -> str:
    """서프라이즈 표시: 상회(빨강)·부합(회색)·하회(파랑). 기준 ±5%."""
    pre = f"{q_label(q)} " if q else ""
    if not cls:
        return f'<span class="tag cat">{pre}집계 전</span>' if q is None else f'<span class="tag cat">{pre}–</span>'
    return (f'<span class="tag {cls}" title="발표 직전 컨센서스 대비">{pre}{preview.SURPRISE_LABEL[cls]} '
            f'{p * 100:+.1f}%</span>')


def trend_cell(c: float) -> str:
    d = preview.direction(c)
    if d is None:
        return '<td class="muted">–</td>'
    arrow = {"up": "▲", "down": "▼", "flat": "→"}[d]
    cls = {"up": "up", "down": "down", "flat": "muted"}[d]
    return f'<td class="{cls}"{_num(c)}>{arrow} {pct(c)}</td>'


def growth_text(g: float, txt: str | None) -> str:
    """예상 성장률: 숫자면 한국식 색(상승 빨강·하락 파랑), 적자가 끼면 말로."""
    if txt:
        cls = "up" if txt == "흑자 전환" else "down" if txt == "적자 전환" else "muted"
        return f'<span class="{cls}">{esc(txt)}</span>'
    if g is None or pd.isna(g):
        return '<span class="muted">–</span>'
    return f'<span class="{updown(g)}">{pct(g, signed=True)}</span>'


def growth_cell(g: float, txt: str | None) -> str:
    sort = g if pd.notna(g) else (9 if txt == "흑자 전환" else -9 if txt == "적자 전환" else None)
    return f'<td{_num(sort)}>{growth_text(g, txt)}</td>'


def _who(t: str, names: dict, sec_of: dict | None) -> str:
    sec = (sec_of or {}).get(t)
    where = f' <a class="muted" href="{sector_href(sec)}">{esc(sec)}</a>' if sec else ""
    name = esc(names.get(t, t))
    label = f'<a class="co" href="{sector_href(sec)}#co-{esc(t)}">{name}</a>' if sec else f"<b>{name}</b>"
    return f'<td data-v="{name}">{label}{where}</td>'


def earnings_calendar_section(prev: pd.DataFrame, recent_df: pd.DataFrame, names: dict, sec_of: dict, today) -> str:
    """첫 화면: 2주 안에 발표 예정인 기업(컨센서스·추정치 변화), 최근 2주 발표 기업(서프라이즈)."""
    up = preview.upcoming(prev, today, UPCOMING_DAYS)
    lead = ""
    if up.empty:
        up = preview.next_upcoming(prev, today)
        lead = (f'<p class="sub">앞으로 {UPCOMING_DAYS}일 안에 발표 예정인 기업이 없습니다. 가장 가까운 예정 {len(up)}곳을 보여 줍니다.</p>'
                if not up.empty else "")
    rows = []
    for _, r in up.iterrows():
        rows.append(f'<tr><td data-v="{pd.Timestamp(r["date"]):%Y%m%d}">{date_label(r["date"])}{kind_tag(r["kind"], r["basis"])}</td>'
                    f'{_who(r["ticker"], names, sec_of)}<td>{q_label(r["next_q"])}</td>'
                    f'<td{_num(r["est"])}>{won(r["est"])} <span class="muted">{METRIC_LABEL[r["metric"]]}</span></td>'
                    f'{growth_cell(r["g_qoq"], r["g_qoq_txt"])}{growth_cell(r["g_yoy"], r["g_yoy_txt"])}'
                    f'{trend_cell(r["chg_1m"])}</tr>')
    up_html = (lead + '<div class="tscroll"><table class="t sortable" id="cal-up"><thead><tr>'
               '<th data-col="0" class="sort">예정일</th><th data-col="1" class="sort">기업</th><th>분기</th>'
               '<th data-col="3" class="sort">컨센서스</th><th data-col="4" class="sort">전분기 대비<br><small>예상 성장률</small></th>'
               '<th data-col="5" class="sort">전년 같은 분기 대비<br><small>예상 성장률</small></th>'
               '<th data-col="6" class="sort">추정치 1개월 변화</th></tr></thead><tbody>'
               + "".join(rows) + "</tbody></table></div>") if rows else '<div class="empty">발표 예정 정보가 아직 없습니다.</div>'
    rr = []
    for _, r in recent_df.iterrows():
        rr.append(f'<tr><td data-v="{pd.Timestamp(r["announced"]):%Y%m%d}">{date_label(r["announced"])}</td>'
                  f'{_who(r["ticker"], names, sec_of)}<td>{q_label(r["quarter"])}</td>'
                  f'<td{_num(r["actual"])}>{won(r["actual"])} <span class="muted">{METRIC_LABEL[r["metric"]]}</span></td>'
                  f'<td{_num(r["est"])}>{won(r["est"])}</td>'
                  f'<td{_num(r["pct"])}>{surprise_tag(r["pct"], r["cls"])}</td></tr>')
    rec_html = ('<div class="tscroll"><table class="t sortable" id="cal-recent"><thead><tr>'
                '<th data-col="0" class="sort">발표일</th><th data-col="1" class="sort">기업</th><th>분기</th>'
                '<th data-col="3" class="sort">실적(잠정)</th><th data-col="4" class="sort">발표 직전 컨센서스</th>'
                '<th data-col="5" class="sort">서프라이즈</th></tr></thead><tbody>' + "".join(rr) + "</tbody></table></div>"
                ) if rr else f'<div class="empty">최근 {RECENT_DAYS}일 안에 실적을 발표한 기업이 없습니다.</div>'
    return f"""
<section class="card">
  <h2>실적 발표 일정</h2>
  <p class="sub"><span class="tag conf">확정</span>은 회사가 낸 실적 발표 IR 공시의 날짜, <span class="tag est">추정</span>은 작년 같은 분기 발표일(52주 뒤 같은 요일)로 짐작한 날짜입니다(마우스를 올리면 근거). 컨센서스는 영업이익(은행은 순이익) 기준입니다. <b>예상 성장률</b>은 컨센서스가 직전 분기(전분기 대비)와 작년 같은 분기(전년 대비) 실적보다 몇 % 많은지입니다. 계절 영향이 큰 업종은 전년 대비가 더 정확합니다.</p>
  <h3 class="mt">📅 {UPCOMING_DAYS}일 안에 발표 예정</h3>
  {up_html}
  <h3 class="mt">📊 최근 {RECENT_DAYS}일 발표 — 컨센서스 대비</h3>
  <p class="sub">실적이 발표 직전 컨센서스보다 5% 이상 높으면 <span class="tag beat">상회</span>, 5% 이상 낮으면 <span class="tag miss">하회</span>, 그 사이는 <span class="tag inline">부합</span>입니다.</p>
  {rec_html}
</section>"""


# ---------------------------------------------------------------- 구성 기업 한눈에(README 결정 34)

VIEWS = [("sum", "한눈에"), ("p", "주가"), ("v", "실적·밸류에이션"), ("e", "실적 프리뷰")]
GROUPS = [("p", "주가"), ("v", "실적·밸류에이션"), ("e", "실적 프리뷰")]
# (묶음, '한눈에' 보기에 나오는지, 제목)
COLS = [
    ("p", 1, "1년 주가"), ("p", 1, "종가"), ("p", 0, "1주"), ("p", 1, "1개월"), ("p", 0, "3개월"), ("p", 1, "1년"),
    ("v", 1, "시가총액"), ("v", 1, "PER<br><small>최근 4분기</small>"), ("v", 1, "예상 PER<br><small>{fy}</small>"),
    ("v", 0, "PER 변화<br><small>예상 ÷ 지금</small>"), ("v", 0, "순이익<br><small>최근 4분기</small>"),
    ("v", 0, "예상 순이익<br><small>{fy}</small>"), ("v", 1, "이익 증가율<br><small>{fy} 전년비</small>"),
    ("v", 0, "예상 순이익<br><small>{nq}</small>"), ("v", 0, "EPS<br><small>최근 4분기</small>"), ("v", 0, "예상 EPS<br><small>{fy}</small>"),
    ("e", 1, "다음 발표"), ("e", 1, "분기 컨센서스<br><small>{metric}</small>"), ("e", 0, "전분기 대비"), ("e", 1, "전년 대비"),
    ("e", 1, "추정치 변화<br><small>1개월</small>"), ("e", 0, "추정치 변화<br><small>3개월</small>"),
    ("e", 1, "서프라이즈<br><small>최근 분기부터</small>"), ("e", 0, "투자의견<br><small>최근 3개월</small>"), ("e", 0, "평균 목표주가"),
    ("e", 1, "상승여력<br><small>목표주가</small>"), ("e", 0, "목표가 변화<br><small>1개월 상향·하향</small>"), ("e", 0, "추정 기관"),
]
DASH = '<span class="muted">–</span>'


def _cell(body: str, v=None, cls: str = "") -> tuple[str, str, str]:
    """(칸 내용, 정렬 값 속성, 클래스)."""
    return body, v if isinstance(v, str) else _num(v), cls


def _price_cells(r) -> list[tuple]:
    def ret(k):
        return _cell(pct(r[k]), r[k], updown(r[k]))
    return [_cell(sparkline(r["spark"]), cls="spark"), _cell(f'{r["close"]:,.0f}원', r["close"]),
            ret("ret_1w"), ret("ret_1m"), ret("ret_3m"), ret("ret_1y")]


def _valuation_cells(r) -> list[tuple]:
    def per(v, ni):
        return _cell(per_text(v) if pd.notna(v) else '<span class="muted">적자</span>' if pd.notna(ni) else DASH, v)

    def eps(v):
        return _cell(DASH if pd.isna(v) else f"{v:,.0f}원", v)
    kind, _ = per_gap(r)
    gap = r["per_e"] / r["per"] - 1 if pd.notna(r["per"]) and pd.notna(r["per_e"]) else NAN
    g = r["ni_e_growth"]
    return [_cell(won(r["mktcap"]), r["mktcap"]), per(r["per"], r["ttm_ni"]), per(r["per_e"], r["eps_e"]),
            _cell(gap_tag(kind, gap) or (f'<span class="muted">{gap * 100:+.0f}%</span>' if pd.notna(gap) else DASH), gap),
            _cell(won(r["ttm_ni"]), r["ttm_ni"]), _cell(won(r["ni_e"]), r["ni_e"]), _cell(pct(g), g, updown(g)),
            _cell(won(r["nq_ni_e"]), r["nq_ni_e"]), eps(r["eps"]), eps(r["eps_e"])]


def _preview_cells(r) -> list[tuple]:
    """r: 실적 프리뷰 한 행. 없으면 전부 '–'."""
    n_cols = sum(g == "e" for g, _, _ in COLS)
    if r is None:
        return [_cell(DASH)] * n_cols

    def growth(g, txt):
        sort = g if pd.notna(g) else (9 if txt == "흑자 전환" else -9 if txt == "적자 전환" else None)
        return _cell(growth_text(g, txt), sort)

    def trend(c):
        d = preview.direction(c)
        if d is None:
            return _cell(DASH)
        return _cell(f'{dict(up="▲", down="▼", flat="→")[d]} {pct(c)}', c, dict(up="up", down="down", flat="muted")[d])
    day = "" if pd.isna(r["date"]) else f' data-v="{pd.Timestamp(r["date"]):%Y%m%d}"'
    est = (f'{won(r["est"])}<div class="muted">{q_label(r["est_q"])}'
           + (f'<span class="x"> · 매출 {won(r["est_rev"])}</span>' if pd.notna(r["est_rev"]) else "") + "</div>") if pd.notna(r["est"]) else DASH
    sur = "".join(f'<div{" class=x" if i else ""}>{surprise_tag(x["pct"], x["cls"], x["q"])}</div>' for i, x in enumerate(r["surprises"]))
    n_b = r.get("n_brokers")
    has = pd.notna(n_b) and n_b
    dist, tchg, cover = '<span class="muted">최근 3개월 의견 없음</span>', DASH, None
    if has:
        dist = (f'<span class="up">매수 {int(r["n_buy"])}</span> · 중립 {int(r["n_hold"])} · <span class="down">매도 {int(r["n_sell"])}</span>'
                + (f' · 기타 {int(r["n_other"])}' if r["n_other"] else ""))
        tchg = f'<span class="up">↑{int(r["n_raise"])}</span> <span class="down">↓{int(r["n_cut"])}</span>'
        cover = int(r["n_inst"]) if pd.notna(r.get("n_inst")) else int(n_b)
    tgt, up = r.get("target_mean"), r.get("upside")
    return [_cell(f'{date_label(r["date"])}{kind_tag(r["kind"], r["basis"])}<div class="muted">{q_label(r["next_q"])}</div>', day),
            _cell(est, r["est"]), growth(r["g_qoq"], r["g_qoq_txt"]), growth(r["g_yoy"], r["g_yoy_txt"]),
            trend(r["chg_1m"]), trend(r["chg_3m"]),
            _cell(sur or DASH, r["surprises"][0]["pct"] if r["surprises"] else None, "surp"),
            _cell(dist, r["n_buy"] if has else None),
            _cell(DASH if tgt is None or pd.isna(tgt) else f"{tgt:,.0f}원", tgt), _cell(pct(up), up, updown(up)),
            _cell(tchg, r["n_raise"] - r["n_cut"] if has else None), _cell(DASH if cover is None else f"{cover}곳", cover)]


def company_table(stats: pd.DataFrame, prev: pd.DataFrame | None = None, badges: dict | None = None, metric: str = "영업이익") -> str:
    """주가·실적·밸류에이션·실적 프리뷰를 기업당 한 줄로. 단추로 '한눈에'(핵심 열)와 묶음별 전체 열을 바꿔 본다."""
    if stats.empty:
        return '<div class="empty">기업 데이터가 없습니다.</div>'
    fy = next((f for f in stats["fy_e"] if f), None)
    nqs = sorted({q for q in stats["nq"] if q})
    fmt = {"fy": f"{str(fy)[2:]}E" if fy else "E", "metric": metric,
           "nq": f"{nqs[0][2:4]}년 {nqs[0][-1]}분기E" if len(nqs) == 1 else "다음 분기E"}
    p = prev.set_index("ticker") if prev is not None and not prev.empty else pd.DataFrame()
    first = {g: next(i for i, c in enumerate(COLS) if c[0] == g) for g, _ in GROUPS}

    def klass(i, extra=""):
        g, key, _ = COLS[i]
        return " ".join(x for x in (f"g{g}", "" if key else "x", "g1" if first[g] == i else "", extra) if x)

    top = "".join(f'<th class="grp g{g} g1" data-g="{g}" data-key="{sum(c[1] for c in COLS if c[0] == g)}" '
                  f'data-all="{sum(c[0] == g for c in COLS)}" colspan="{sum(c[1] for c in COLS if c[0] == g)}">{label}</th>'
                  for g, label in GROUPS)
    ths = '<th data-col="0" class="sort">기업</th>' + "".join(
        f'<th data-col="{i + 1}" class="{klass(i, "" if h == "1년 주가" else "sort")}">{h.format(**fmt)}</th>'
        for i, (_, _, h) in enumerate(COLS))
    rows = []
    for _, r in stats.iterrows():
        cells = _price_cells(r) + _valuation_cells(r) + _preview_cells(p.loc[r["ticker"]] if r["ticker"] in p.index else None)
        rows.append(f"<tr>{_name_cell(r, badges)}" + "".join(
            f'<td class="{klass(i, cls)}"{v}>{body}</td>' for i, (body, v, cls) in enumerate(cells)) + "</tr>")
    seg = "".join(f'<button type="button" data-view="{k}"{" class=on" if k == "sum" else ""}>{label}</button>' for k, label in VIEWS)
    return (f'<div class="controls"><div class="seg" id="co-view">{seg}</div></div>'
            f'<div class="tscroll"><table class="t sortable sticky1 cotable" id="companies" data-view="sum"><thead><tr><th></th>{top}</tr><tr>{ths}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>'
            + ('<div class="empty">실적 프리뷰 데이터가 아직 없습니다.</div>' if p.empty else ""))


# ---------------------------------------------------------------- 기업 정보 창: 사업 내용·매출 구성

MIX_TOP = 7


def load_companies(path: Path = COMPANIES_PATH) -> dict:
    """config/companies.yaml: 종목별 사업 설명과 매출 구성(DART 정기보고서에서 정리)."""
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}


def mix_value(v) -> float:
    """'1.2+3.4-0.5' 처럼 적은 값을 더한다."""
    return sum(float(x) for x in str(v).replace("-", "+-").split("+") if x.strip())


def mix_shares(mix: list) -> list[dict]:
    """매출 구성 → 합계 100% 비중. 큰 순서로, '기타'는 항상 맨 끝, 항목이 많으면 작은 것부터 '기타'로 묶는다."""
    vals = [(str(k), mix_value(v)) for k, v in mix or []]
    total = sum(v for _, v in vals)
    if total <= 0:
        return []
    main = sorted([x for x in vals if x[0] != "기타"], key=lambda x: -x[1])
    etc = sum(v for k, v in vals if k == "기타")
    if len(main) > MIX_TOP:
        etc += sum(v for _, v in main[MIX_TOP:])
        main = main[:MIX_TOP]
    return [{"k": k, "p": round(v / total * 100, 1)} for k, v in main + ([("기타", etc)] if etc else [])]


def company_cards(stats: pd.DataFrame, info: dict) -> dict:
    """기업 정보 창에 쓸 데이터(종목코드 → 내용)."""
    out = {}
    for _, r in stats.iterrows():
        c = info.get(r["ticker"]) or {}
        out[r["ticker"]] = {
            "name": r["name"], "desc": c.get("desc"), "mix": mix_shares(c.get("mix")), "note": c.get("note"), "adj": bool(c.get("adj")),
            "report": c.get("report"), "url": DART_VIEW.format(c["rcept_no"]) if c.get("rcept_no") else None,
            "facts": [["시가총액", won(r["mktcap"])], ["PER", per_text(r["per"])], ["예상 PER", per_text(r["per_e"])], ["1년 주가", pct(r["ret_1y"])]]}
    return out


COMPANY_DIALOG = ('<dialog id="co" aria-labelledby="co-name"><div class="co-head"><h2 id="co-name"></h2>'
                  '<button type="button" id="co-close" aria-label="닫기">✕</button></div><div id="co-body"></div></dialog>')
SECTOR_NAV = ('<nav class="jump" aria-label="이 페이지의 내용"><a href="#members">구성 기업</a><a href="#outlook">이익 전망</a>'
              '<a href="#disclosures">공시</a><a href="#charts">주가·실적 그래프</a>{screen}</nav>')


# ---------------------------------------------------------------- 상단 상태 표시

def status_block(status: dict, status_earn: dict, data_last: str | None, now: datetime, status_cns: dict | None = None,
                 status_disc: dict | None = None, status_prev: dict | None = None) -> str:
    """데이터 기준 시각(KST)과 마지막 수집 성공 여부."""
    def ok_text(st: dict) -> str:
        if not st:
            return '<span class="bad">⚠ 기록 없음</span>'
        if st.get("success"):
            return '<span class="ok">✓ 성공</span>'
        return '<span class="bad">⚠ 실패</span>'

    last = data_last or status.get("data_last_date")
    parts = [
        f"<span>데이터 기준 <b>{esc(last or '–')} 장 마감 종가</b> (KST)</span>",
        f"<span>주가 수집 {fmt_kst(status.get('finished_at') or status.get('started_at'))} {ok_text(status)}</span>",
        f"<span>실적 수집 {fmt_kst(status_earn.get('finished_at') or status_earn.get('started_at'))} {ok_text(status_earn)}</span>",
    ]
    if status_cns is not None:
        parts.append(f"<span>추정치 수집 {fmt_kst(status_cns.get('finished_at') or status_cns.get('started_at'))} {ok_text(status_cns)}</span>")
    if status_disc is not None:
        parts.append(f"<span>공시 수집 {fmt_kst(status_disc.get('finished_at') or status_disc.get('started_at'))} {ok_text(status_disc)}</span>")
    if status_prev is not None:
        parts.append(f"<span>실적 프리뷰 수집 {fmt_kst(status_prev.get('finished_at') or status_prev.get('started_at'))} {ok_text(status_prev)}</span>")
    parts.append(f"<span>화면 생성 {now.astimezone(KST):%Y-%m-%d %H:%M}</span>")
    alerts = []
    for label, st in (("주가", status), ("실적", status_earn), ("추정치", status_cns or {}), ("공시", status_disc or {}),
                      ("실적 프리뷰", status_prev or {})):
        probs = list(st.get("problems") or [])
        warns = list(st.get("ticker_warnings") or [])
        failed = list(st.get("tickers_failed") or [])
        if probs:
            alerts.append(f"{label} 수집 문제: " + " / ".join(esc(p) for p in probs[:3]))
        if failed:
            alerts.append(f"{label} 수집 실패 종목 {len(failed)}개: " + ", ".join(esc(t) for t in failed[:8]))
        if warns:
            alerts.append(f"{label} 수집 경고 {len(warns)}건 (일부 종목만 해당, 나머지는 정상 반영)")
    alert_html = "".join(f'<div class="alert">⚠ {a}</div>' for a in alerts)
    return f'<div class="status">{"".join(parts)}</div>{alert_html}'


# ---------------------------------------------------------------- 페이지 틀

def render(title: str, body: str, data: dict, call: str, depth: int, status_html: str, crumb: str = "",
           wide: bool = False) -> str:
    up = "../" * depth
    payload = json.dumps(clean(data), ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<link rel="stylesheet" href="{up}assets/style.css">
<script src="{up}assets/plotly.min.js"></script>
</head>
<body>
<div class="wrap{" wide" if wide else ""}">
<header class="top">{crumb}<h1>{esc(title)}</h1>{status_html}</header>
{body}
</div>
<script src="{up}assets/app.js"></script>
<script>window.DATA={payload};SM.{call}(window.DATA);</script>
</body>
</html>
"""


def notes(items: list[str]) -> str:
    return '<div class="notes"><b>참고</b><ul>' + "".join(f"<li>{i}</li>" for i in items) + "</ul></div>"


# ---------------------------------------------------------------- 첫 화면

def overview_data(daily: pd.DataFrame, flow: pd.DataFrame, order: list[str]) -> dict:
    sectors = []
    for name in order:
        d = daily[daily["sector"] == name].sort_values("date")
        if d.empty:
            continue
        sectors.append({"name": name, "x": dates(d["date"]), "cw": rounded(d["index_cw"]), "ew": rounded(d["index_ew"])})
    fl = []
    for name in order:
        r = flow[flow["sector"] == name]
        if r.empty:
            continue
        r = r.iloc[0]
        fl.append({"name": name, "url": sector_href(name),
                   "cw": {"1W": r["ret_1w"], "1M": r["ret_1m"], "3M": r["ret_3m"], "1Y": r.get("ret_1y")},
                   "ew": {"1W": r["ret_1w_ew"], "1M": r["ret_1m_ew"], "3M": r["ret_3m_ew"], "1Y": r.get("ret_1y_ew")}})
    last = daily["date"].max()
    return {"sectors": sectors, "flow": fl, "default_pick": [s["name"] for s in sectors[:4]],
            "last_date": last.strftime("%Y-%m-%d") if pd.notna(last) else None}


def surge_table(flow: pd.DataFrame) -> str:
    """거래대금 5일 평균 ÷ 20일 평균이 큰 순서. 1.5배 이상은 '급증'."""
    if flow.empty:
        return '<div class="empty">자금 흐름 데이터가 없습니다.</div>'
    f = flow.sort_values("value_traded_5d_vs_20d", ascending=False)
    n_surge = int((f["value_traded_5d_vs_20d"] >= SURGE_RATIO).sum())
    head = (f'<p class="sub">오늘 급증 업종: <b>{n_surge}개</b>'
            + ("" if n_surge else " — 기준(1.5배)을 넘은 업종은 없고, 비율이 높은 순으로 보여 줍니다")
            + "</p>")
    rows = []
    for _, r in f.iterrows():
        ratio = r["value_traded_5d_vs_20d"]
        badge = ' <span class="badge up">급증</span>' if pd.notna(ratio) and ratio >= SURGE_RATIO else ""
        rows.append(
            f'<tr><td><a href="{sector_href(r["sector"])}">{esc(r["sector"])}</a>{badge}</td>'
            f'<td><b>{"–" if pd.isna(ratio) else f"{ratio:.2f}배"}</b></td>'
            f'<td>{"–" if pd.isna(r["value_traded_1d_vs_20d"]) else f"{r["value_traded_1d_vs_20d"]:.2f}배"}</td>'
            f'<td class="{updown(r["ret_1w"])}">{pct(r["ret_1w"])}</td></tr>')
    return (head + '<div class="tscroll"><table class="t"><thead><tr><th>업종</th><th>최근 5일 ÷ 20일 평균</th>'
            '<th>오늘 ÷ 20일 평균</th><th>1주 수익률</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div>")


FLOW_SHORT, FLOW_BASE, FLOW_WEEKS = 5, 60, 12   # 비중 비교: 최근 5거래일 vs 최근 60거래일, 주간 추이 12주
FLOW_IN, FLOW_OUT = 1.2, 0.8                     # 비중이 평소의 1.2배 이상이면 '돈 몰림', 0.8배 이하면 '돈 빠짐'


def value_flow(prices: pd.DataFrame, comps: dict[str, pd.DataFrame], last_date: pd.Timestamp) -> tuple[pd.DataFrame, dict]:
    """업종별 거래대금 비중(관심 업종 합계 중). 지금 구성종목 기준이라 분기 재구성 때 생기는 가짜 변화가 없다.
    돌려주는 값: (업종별 요약 표, 주간 추이 {weeks, rows:[{name, share[], rel[]}]})."""
    days = sorted(prices.loc[prices["date"] <= last_date, "date"].unique())[-(FLOW_WEEKS * 5 + 10):]
    p = prices[prices["date"].isin(days)]
    vt = {}
    for name, c in comps.items():
        if c.empty:
            continue
        vt[name] = p[p["ticker"].isin(set(c["ticker"]))].groupby("date")["value_traded"].sum(min_count=1)
    if not vt:
        return pd.DataFrame(), {}
    v = pd.DataFrame(vt).reindex(pd.DatetimeIndex(days)).fillna(0.0)
    share = v.div(v.sum(axis=1).replace(0, np.nan), axis=0)
    rows = []
    for name in v.columns:
        s5 = v[name].tail(FLOW_SHORT).sum() / v.tail(FLOW_SHORT).sum(axis=1).sum()
        base = v[name].tail(FLOW_BASE).sum() / v.tail(FLOW_BASE).sum(axis=1).sum()
        rel = s5 / base if base else np.nan
        rows.append({"sector": name, "value_5d": v[name].tail(FLOW_SHORT).mean(), "share_5d": s5, "share_60d": base,
                     "share_chg": s5 - base, "share_rel": rel,
                     "label": "돈 몰림" if rel >= FLOW_IN else "돈 빠짐" if rel <= FLOW_OUT else "평소 수준"})
    tbl = pd.DataFrame(rows)
    # 주간(월~금) 비중과 그 업종의 12주 평균 대비 배수
    wk = v.groupby(v.index.to_period("W-FRI")).sum().tail(FLOW_WEEKS)
    wshare = wk.div(wk.sum(axis=1), axis=0)
    weekly = {"weeks": [f"{w.start_time:%m/%d}" for w in wshare.index],
              "rows": [{"name": n, "url": sector_href(n), "share": rounded(wshare[n], 4),
                        "rel": rounded(wshare[n] / wshare[n].mean(), 3) if wshare[n].mean() else []}
                       for n in wshare.columns]}
    return tbl, weekly


def flow_section(tbl: pd.DataFrame, flow: pd.DataFrame) -> str:
    """업종별 자금 흐름: 거래대금 비중 변화(산점도·표) + 주간 비중 히트맵 + 기존 거래대금 급증."""
    if tbl.empty:
        return '<section class="card"><h2>업종별 자금 흐름</h2><div class="empty">자금 흐름 데이터가 없습니다.</div></section>'
    f = flow.set_index("sector") if not flow.empty else pd.DataFrame()
    t = tbl.sort_values("share_chg", ascending=False)
    n_in, n_out = (t["label"] == "돈 몰림").sum(), (t["label"] == "돈 빠짐").sum()
    rows = []
    for _, r in t.iterrows():
        sec = r["sector"]
        ratio = f.at[sec, "value_traded_5d_vs_20d"] if sec in f.index else NAN
        r1w = f.at[sec, "ret_1w"] if sec in f.index else NAN
        surge = ' <span class="badge up">급증</span>' if pd.notna(ratio) and ratio >= SURGE_RATIO else ""
        lab = {"돈 몰림": '<span class="up">▲ 돈 몰림</span>', "돈 빠짐": '<span class="down">▼ 돈 빠짐</span>'}.get(
            r["label"], '<span class="muted">평소 수준</span>')
        rows.append(
            f'<tr><td data-v="{esc(sec)}"><a href="{sector_href(sec)}">{esc(sec)}</a>{surge}</td>'
            f'<td{_num(r["share_rel"])}>{lab}</td>'
            f'<td{_num(r["share_5d"])}><span class="sharebar" style="width:{r["share_5d"] * 120:.0f}px"></span>{r["share_5d"] * 100:.1f}%</td>'
            f'<td{_num(r["share_60d"])}>{r["share_60d"] * 100:.1f}%</td>'
            f'<td class="{updown(r["share_chg"])}"{_num(r["share_chg"])}>{r["share_chg"] * 100:+.1f}%p</td>'
            f'<td{_num(r["value_5d"])}>{won(r["value_5d"])}</td>'
            f'<td{_num(ratio)}>{"–" if pd.isna(ratio) else f"{ratio:.2f}배"}</td>'
            f'<td class="{updown(r1w)}"{_num(r1w)}>{pct(r1w)}</td></tr>')
    n_surge = int((flow["value_traded_5d_vs_20d"] >= SURGE_RATIO).sum()) if not flow.empty else 0
    return f"""
<section class="card">
  <h2>업종별 자금 흐름</h2>
  <p class="sub">관심 업종 {len(t)}개의 거래대금 합계 가운데 각 업종이 차지하는 <b>비중</b>이 평소(최근 {FLOW_BASE}거래일)보다 커졌는지로, 거래 자금이 어느 업종으로 몰리는지 봅니다.
  지금 몰리는 업종 <b>{n_in}개</b>, 빠지는 업종 <b>{n_out}개</b> · 거래대금 급증 업종: <b>{n_surge}개</b></p>
  <div class="flow-grid">
    <div><h3 class="mt">비중 변화 vs 1주 수익률</h3><div class="chart" id="flowmap"></div>
      <p class="sub">오른쪽일수록 돈이 몰리고, 위쪽일수록 많이 올랐습니다. 원 크기는 최근 5일 평균 거래대금입니다. 원을 누르면 업종 상세로 갑니다.</p></div>
    <div><h3 class="mt">주간 거래대금 비중 추이 (최근 {FLOW_WEEKS}주)</h3><div class="chart" id="flowweek"></div>
      <p class="sub">칸 숫자는 그 주의 비중, 색은 그 업종의 {FLOW_WEEKS}주 평균 대비입니다(빨강 = 평소보다 많이 몰림, 파랑 = 덜 몰림).</p></div>
  </div>
  <div class="tscroll"><table class="t sortable" id="flow"><thead><tr>
    <th data-col="0" class="sort">업종</th><th data-col="1" class="sort">자금 흐름</th>
    <th data-col="2" class="sort">거래대금 비중<br><small>최근 {FLOW_SHORT}일</small></th>
    <th data-col="3" class="sort">평소 비중<br><small>최근 {FLOW_BASE}일</small></th>
    <th data-col="4" class="sort">비중 변화</th><th data-col="5" class="sort">하루 평균 거래대금<br><small>최근 {FLOW_SHORT}일</small></th>
    <th data-col="6" class="sort">5일 ÷ 20일<br><small>거래대금 배수</small></th><th data-col="7" class="sort">1주 수익률</th>
  </tr></thead><tbody>{"".join(rows)}</tbody></table></div>
</section>"""


def sector_links(flow: pd.DataFrame, order: list[str], pers: dict[str, tuple[float, float, float]]) -> str:
    """업종 바로가기 카드: 1주 수익률, 업종 PER, 업종 예상 PER, 기업 평균 PER."""
    ret = flow.set_index("sector")["ret_1w"] if not flow.empty else pd.Series(dtype=float)
    cells = []
    for name in order:
        v = ret.get(name)
        sec_per, fwd_per, mean_per = pers.get(name, (NAN, NAN, NAN))
        cells.append(f'<a href="{sector_href(name)}"><b>{esc(name)}</b><div class="r {updown(v)}">1주 {pct(v)}</div>'
                     f'<div class="r">PER {per_text(sec_per)} → 예상 {per_text(fwd_per)}</div>'
                     f'<div class="r muted">기업 평균 {per_text(mean_per)}</div></a>')
    return '<div class="sectors">' + "".join(cells) + "</div>"


def build_overview(inp: dict, cfg: dict, status_html: str, pers: dict[str, tuple[float, float, float]],
                   highlights: str = "", calendar_html: str = "",
                   comps: dict[str, pd.DataFrame] | None = None) -> str:
    order = list(cfg["kr"]["sectors"])
    data = overview_data(inp["daily"], inp["flow"], order)
    flow_tbl, weekly = value_flow(inp["prices"], comps or {}, inp["daily"]["date"].max())
    r1w = inp["flow"].set_index("sector")["ret_1w"] if not inp["flow"].empty else pd.Series(dtype=float)
    data["vflow"] = [{"name": r["sector"], "url": sector_href(r["sector"]), "x": clean(r["share_chg"] * 100),
                      "y": clean(r1w.get(r["sector"]) * 100 if pd.notna(r1w.get(r["sector"])) else None),
                      "v": clean(r["value_5d"] / 1e8), "label": r["label"]} for _, r in flow_tbl.iterrows()]
    data["vweek"] = weekly
    flow_html = flow_section(flow_tbl, inp["flow"])
    list_sectors = [n for n, s in cfg["kr"]["sectors"].items() if s["method"] == "list"]
    body = f"""
<section class="card">
  <h2>업종지수 비교</h2>
  <p class="sub">고른 기간의 첫날을 100으로 맞춰 업종끼리 같은 출발선에서 비교합니다. 업종을 눌러 최대 4개까지 색으로 볼 수 있습니다.</p>
  <div class="controls"><div class="seg" id="period"></div><div class="seg" id="weight"></div></div>
  <div class="chips" id="chips"></div>
  <div class="chart" id="idx"></div>
  {comment_box(commentary.market_comment(inp["flow"]), "시장 한눈에 보기")}
</section>
<section class="card">
  <h2>업종 상세</h2>
  <p class="sub">PER은 최근 4개 분기 실적 기준, 예상은 증권사 추정치(올해 연간) 기준입니다. 예상 PER이 더 낮으면 시장이 이익 증가를 예상한다는 뜻입니다. 업종을 누르면 기업별 주가·밸류에이션·실적 프리뷰와 공시, 스크리닝 결과를 볼 수 있습니다.</p>
  {sector_links(inp["flow"], order, pers)}
</section>
{calendar_html}
{highlights}
<section class="card">
  <h2>업종별 수익률</h2>
  <p class="sub">빨강은 상승, 파랑은 하락입니다. 1년은 움직임이 훨씬 커서 색 진하기를 기간(열)마다 따로 맞췄습니다. 1개월 수익률이 높은 순서로 정렬했고, 칸을 누르면 업종 상세로 갑니다.</p>
  <div class="chart" id="heat"></div>
</section>
{flow_html}
{notes([
    "업종지수는 구성종목의 일간 수익률을 이어 붙여 만듭니다. <b>시총가중</b>은 큰 회사 영향이 크고, <b>동일가중</b>은 모든 회사를 같은 비중으로 봅니다.",
    "분류 방식 업종은 분기마다 그 시점의 WICS 분류에서 시가총액 상위 종목으로 다시 구성합니다.",
    f"<b>생존편향 주의:</b> 종목 목록 방식 업종({esc(', '.join(list_sectors))})은 지금 있는 종목으로 과거까지 계산하므로, "
    "그동안 사라진 회사가 빠져 과거 수익률이 실제보다 좋아 보일 수 있습니다.",
    "거래대금 급증 = 지금 구성종목의 최근 5일 평균 거래대금이 20일 평균의 1.5배 이상. 하루치만 보면 일회성 대량거래에 흔들려 5일 평균을 씁니다.",
    f"<b>자금 흐름</b> = 업종 거래대금 ÷ 관심 업종 거래대금 합계(지금 구성종목 기준). 최근 {FLOW_SHORT}일 비중이 최근 {FLOW_BASE}일 비중의 "
    f"{FLOW_IN}배 이상이면 '돈 몰림', {FLOW_OUT}배 이하면 '돈 빠짐'. 거래대금은 산 돈과 판 돈이 같으므로 '순유입'이 아니라 "
    "<b>거래가 얼마나 몰렸는지</b>를 뜻합니다. 돈이 몰리면서 내린 업종은 매도가 몰린 것일 수 있습니다. 두 업종에 함께 든 종목은 양쪽에 모두 셉니다.",
    "<b>변동성</b> = 업종지수 하루 수익률의 최근 20거래일 표준편차를 1년 기준으로 환산한 값. '최근 1년 중 상위 n%'는 지난 1년 동안의 같은 값들과 비교한 위치입니다.",
    "<b>PER</b>(업종 PER) = 업종 합산 시가총액(보통주+우선주) ÷ 합산 최근 4개 분기 지배주주 순이익. 큰 회사 영향이 큽니다. "
    "<b>예상</b> = 같은 시가총액 ÷ 증권사 추정 순이익 합(추정치가 있는 기업만). "
    "<b>기업 평균</b> = 구성 기업 PER의 단순평균(적자·실적 없는 기업 제외). 일부 기업의 PER이 매우 높으면 평균이 크게 올라갈 수 있습니다.",
    "<b>이익 전망 변화</b>: 예상 PER ÷ 지금 PER이 30% 넘게 낮으면 '이익 증가 기대', 30% 넘게 높으면 '이익 감소 우려'입니다. "
    "옆의 %는 <b>예상 이익 증가율</b> = 지금 PER ÷ 예상 PER − 1(늘면 +, 줄면 −)입니다. "
    f"지금 PER이 {LOW_BASE_PER}배를 넘으면 최근 이익이 아주 작아 증가율이 부풀려 보이므로 '저이익 기저'를 붙입니다. "
    "증권사 추정치가 틀릴 수 있고 일회성 이익이 섞일 수 있으니 기업 사정을 따로 확인하세요. 수주 공시는 DART 원문 기준이며, 금액은 공시 당시 환율로 계산된 값입니다.",
    "1주·1개월·3개월·1년은 각각 5·21·63·252거래일 전 대비 수익률입니다. 투자 권유가 아닌 참고용 자료입니다.",
    PREVIEW_NOTE,
])}
"""
    return render("업종별 주가 모니터 (국내)", body, data, "overview", 0, status_html)


# ---------------------------------------------------------------- 업종 상세

def current_members(cons: pd.DataFrame, sector: str) -> pd.DataFrame:
    c = cons[cons["sector"] == sector]
    if c.empty:
        return c
    return c[c["rebalance_date"] == c["rebalance_date"].max()]


def lag_rows(lag: pd.DataFrame, sector: str) -> list[dict]:
    out = []
    for _, r in lag[lag["sector"] == sector].sort_values("lag").iterrows():
        k = int(r["lag"])
        if k > 0:
            tick, desc = f"+{k}", f"주가가 이익 증가율보다 {k}분기 먼저"
        elif k < 0:
            tick, desc = f"{k}", f"주가가 이익 증가율보다 {-k}분기 늦게"
        else:
            tick, desc = "0", "같은 분기"
        out.append({"lag": k, "tick": tick, "desc": desc, "corr": r["corr"], "n": int(r["n"])})
    return out


def sector_data(name: str, inp: dict, adj: pd.DataFrame, last_date: pd.Timestamp,
                comp: pd.DataFrame) -> tuple[dict, dict]:
    """(그래프 데이터, 표·각주용 요약). 시총은 회사 전체(보통주+우선주)."""
    d = inp["daily"][inp["daily"]["sector"] == name].sort_values("date")
    mem = current_members(inp["cons"], name)
    m = comp[comp["mktcap"].notna()].sort_values("mktcap", ascending=False)
    total = m["mktcap"].sum()

    top5 = []
    for _, r in m.head(TOP_N).iterrows():
        p = adj[adj["ticker"] == r["ticker"]].sort_values("date")
        top5.append({"name": r["name"], "x": dates(p["date"]), "y": rounded(p["adj_close"], 2)})
    share = [{"name": r["name"], "share": r["mktcap"] / total if total else None, "cap_label": won(r["mktcap"])}
             for _, r in m.iterrows()]

    q = inp["quarterly"]
    q = q[q["sector"] == name].copy()
    first_q = d["date"].min().to_period("Q") if not d.empty else None
    bars = []
    if first_q is not None and not q.empty:
        q["p"] = pd.PeriodIndex(q["quarter"], freq="Q")
        for _, r in q[q["p"] >= first_q].iterrows():
            if pd.isna(r["profit"]):
                continue
            mid = r["p"].start_time + (r["p"].end_time - r["p"].start_time) / 2
            bars.append({"x": mid.strftime("%Y-%m-%d"), "label": str(r["p"]).replace("Q", "년 ") + "분기",
                         "v": round(r["profit"] / TRILLION, 3), "complete": bool(r["complete"])})
    metric = q["profit_metric"].iloc[0] if not q.empty else "op_income"
    metric_label = "분기 순이익" if metric == "net_income" else "분기 영업이익"

    data = {
        "last_date": last_date.strftime("%Y-%m-%d"),
        "top5": top5, "share": share,
        "combo": {"x": dates(d["date"]), "index": rounded(d["index_cw"], 2), "q": bars, "metric_label": metric_label},
        "per": {"x": dates(d["date"]), "y": rounded(d["per"], 2), "cov": rounded(d["per_coverage"], 3),
                "fwd": None, "fwd_label": None},
        "lag": lag_rows(inp["lag"], name),
    }
    info = {"members": len(mem), "total": total, "metric_label": metric_label, "quarters": q,
            "per": d["per"].iloc[-1] if not d.empty else None,
            "per_cov": d["per_coverage"].iloc[-1] if not d.empty else None}
    return data, info


def quarter_table(q: pd.DataFrame, metric_label: str) -> str:
    if q.empty:
        return '<div class="empty">분기 실적이 없습니다.</div>'
    rows = []
    for _, r in q.sort_values("quarter", ascending=False).head(8).iterrows():
        mark = "" if r["complete"] else " *"
        rows.append(f'<tr><td>{esc(r["quarter"])}{mark}</td><td>{won(r["revenue"])}</td>'
                    f'<td class="{updown(r["revenue_yoy"])}">{pct(r["revenue_yoy"])}</td>'
                    f'<td>{won(r["profit"])}</td><td class="{updown(r["profit_yoy"])}">{pct(r["profit_yoy"])}</td>'
                    f'<td class="{updown(r["index_return"])}">{pct(r["index_return"])}</td></tr>')
    return ('<div class="tscroll"><table class="t"><thead><tr><th>분기</th><th>매출</th><th>전년비</th>'
            f'<th>{metric_label.replace("분기 ", "")}</th><th>전년비</th><th>지수 수익률</th></tr></thead><tbody>'
            + "".join(rows) + "</tbody></table></div>"
            '<p class="sub">* 표시 분기는 아직 공시하지 않은 기업이 있어 합계가 덜 모인 값입니다. '
            "전년비는 두 해 모두 실적이 있는 같은 기업끼리 비교합니다.</p>")


def build_sector(name: str, sec: dict, inp: dict, adj: pd.DataFrame, last_date: pd.Timestamp,
                 status_html: str, top_n_default: int, comp: pd.DataFrame, prev: pd.DataFrame | None = None,
                 screen_res: dict | None = None, info_co: dict | None = None) -> str:
    data, info = sector_data(name, inp, adj, last_date, comp)
    data["companies"] = company_cards(comp, info_co or {})
    screening_html = screening_section(comp, screen_res or {})
    mean_per, median_per, n_per = avg_per(comp)
    fwd_per, fwd_cov = sector_forward_per(comp)
    fy = next((f for f in comp["fy_e"] if f), None)
    fy_s = f"{fy}년 예상" if fy else "예상"
    if pd.notna(fwd_per):
        data["per"]["fwd"], data["per"]["fwd_label"] = round(float(fwd_per), 2), f"예상 PER({fy_s}) {fwd_per:.1f}배"
    names = dict(zip(comp["ticker"], comp["name"]))
    disc = inp["disclosures"]
    badges = disclosure_badges(recent(disc, last_date, ORDER_DAYS, list(names)), last_date)
    od = recent(disc, last_date, ORDER_DAYS, list(names))
    od = od[[is_order(r, last_date) for _, r in od.iterrows()]] if not od.empty else od
    d_all = inp["daily"][inp["daily"]["sector"] == name].sort_values("date")
    per_med_3y = d_all[d_all["date"] > last_date - pd.Timedelta(days=365 * 3)]["per"].median()
    fl = inp["flow"].set_index("sector").loc[name].to_dict() if name in set(inp["flow"]["sector"]) else {}
    comment = commentary.sector_comment(fl, info["per"], per_med_3y, fwd_per, len(od),
                                        od["contract_amt"].sum(min_count=1) if not od.empty else NAN)
    flow = inp["flow"].set_index("sector")
    f = flow.loc[name] if name in flow.index else None
    stats = ""
    if f is not None:
        stats = (f'<p class="sub">1주 <b class="{updown(f["ret_1w"])}">{pct(f["ret_1w"])}</b> · '
                 f'1개월 <b class="{updown(f["ret_1m"])}">{pct(f["ret_1m"])}</b> · '
                 f'3개월 <b class="{updown(f["ret_3m"])}">{pct(f["ret_3m"])}</b> · '
                 f'구성 {info["members"]}개 · 합산 시총 {won(info["total"])}</p>')
    stats += (f'<div class="kpis">'
              f'<div><span>업종 PER</span><b>{per_text(info["per"])}</b><small>최근 4분기 실적 기준</small></div>'
              f'<div><span>업종 예상 PER</span><b>{per_text(fwd_per)}</b><small>{fy_s} · 시총 {fwd_cov:.0%} 반영</small></div>'
              f'<div><span>기업 평균 PER</span><b>{per_text(mean_per)}</b><small>{n_per}개 기업 단순평균</small></div>'
              f'<div><span>기업 PER 중앙값</span><b>{per_text(median_per)}</b><small>극단값 영향 적음</small></div></div>')
    ml = info["metric_label"]
    if sec["method"] == "list":
        method_note = ("이 업종은 <b>종목 목록 방식</b>입니다(config/sectors.yaml). 지금 목록으로 과거까지 계산하므로 "
                       "<b>생존편향</b>이 있습니다. 그동안 사라진 회사가 빠져 과거 수익률이 실제보다 좋아 보일 수 있습니다.")
    else:
        n = sec.get("top_n", top_n_default)
        method_note = (f"이 업종은 분기마다 그 시점의 WICS 분류({esc(', '.join(sec['wics']))})에서 시가총액 상위 {n}개로 다시 구성합니다. "
                       "주가 지수에는 생존편향이 없지만, 구성 이력(2021년 9월~) 이전 분기의 실적 합산은 가장 오래된 구성을 써서 "
                       "<b>생존편향</b>이 있습니다.")
    items = [method_note]
    if sec.get("note"):
        items.append(esc(sec["note"]))
    if ml == "분기 순이익":
        items.append("은행은 영업이익 개념이 맞지 않아 <b>지배주주 순이익</b>을 이익 지표로 씁니다.")
    items += [
        "업종 PER = 실적이 있는 종목의 합산 시가총액 ÷ 최근 4개 분기 지배주주 순이익 합계. 실적은 공시된 날부터 반영하며, 합산 이익이 0 이하이면 표시하지 않습니다."
        + (f" 오늘 PER에 반영된 시총 비중은 {info['per_cov']:.0%}입니다." if info["per_cov"] is not None and pd.notna(info["per_cov"]) else ""),
        "시차 분석: 업종지수 분기 수익률과 이익 전년비 증가율의 상관계수입니다. +2 막대가 높으면 \"주가가 이익 증가율보다 2분기 먼저 움직였다\"는 뜻입니다. "
        "<b>표본이 분기 수(최대 20개 정도)뿐이라 우연히 나온 값일 수 있으니</b> 숫자 하나로 결론 내리지 마세요.",
        "상위 기업 주가는 분할·무상증자를 반영한 수정주가이고, 고른 기간 첫날을 100으로 맞췄습니다. 시총 비중은 지금 구성종목 기준입니다.",
        "기업별 표: 수익률은 수정주가 기준(1주·1개월·3개월·1년 = 5·21·63·252거래일 전 대비). 시가총액은 <b>보통주+우선주</b> 합계(회사 전체)입니다. "
        "순이익은 최근 4개 분기 지배주주 순이익 합계로, 공시된 분기까지만 반영합니다. PER = 시가총액 ÷ 그 순이익(적자면 표시하지 않음). "
        "EPS = 그 순이익 ÷ (보통주+우선주) 주식수. 네이버·FnGuide와 같은 방식입니다.",
        "<b>예상치</b>는 네이버 증권(FnGuide 컨센서스: 최근 3개월 증권사 추정치 평균)에서 받은 값입니다. 예상 PER = 종가 ÷ 예상 EPS. "
        "예상 순이익은 비지배지분을 포함한 연결 당기순이익이라 지배주주 순이익과 조금 다를 수 있고, 예상 증가율은 같은 기준의 전년 실적과 비교합니다. "
        "업종 예상 PER은 추정치가 있는 기업만으로 계산합니다(시가총액 ÷ 예상 EPS×주식수의 합).",
        "<b>매출 구성</b>은 각 회사의 최근 정기보고서(DART)에서 정리한 값으로 config/companies.yaml 에 있습니다. 회사마다 나누는 기준이 달라 기업끼리 바로 비교하기는 어렵고, "
        "은행·금융지주는 매출 대신 이익 구성을 보여 줍니다.",
        PREVIEW_NOTE,
        SCREEN_NOTE,
        "<b>예상치의 한계:</b> 무료로 받을 수 있는 추정치는 '아직 실적이 다 나오지 않은 첫 회계연도' 1년치뿐입니다. 12월에는 올해 추정치가 "
        "이미 3개 분기 실적을 포함하고 있어 '미래'를 반영하는 정도가 약하고, 올해 사업보고서가 나온 뒤(보통 3월)부터 내년 추정치로 바뀝니다. "
        "증권사 분석이 없는 중소형주는 추정치가 없습니다(–).",
        "기업 평균 PER은 적자·실적 없는 기업을 뺀 단순평균입니다. 이익이 아주 작은 기업 하나가 평균을 크게 끌어올릴 수 있어 중앙값도 함께 보여 줍니다.",
    ]
    n_lag = max((r["n"] for r in data["lag"]), default=0)
    body = f"""
{stats}
{comment_box(comment)}
{SECTOR_NAV.format(screen='<a href="#screening">스크리닝</a>' if screening_html else "")}
<section class="card" id="members">
  <h2>구성 기업 한눈에</h2>
  <p class="sub">{esc(data["last_date"])} 종가 기준, 시가총액(보통주+우선주) 순서입니다. <b>기업을 누르면 사업 내용과 매출 구성</b>이 나오고, 단추로 묶음별 자세한 숫자를, 열 제목으로 정렬을 바꿀 수 있습니다. E는 증권사 추정치이고, 날짜의 확정/추정 표시에 마우스를 올리면 근거가 나옵니다.</p>
  {company_table(comp, prev, badges, "순이익" if ml == "분기 순이익" else "영업이익")}
</section>
{highlight_section(comp)}
{disclosure_section(disc, names, last_date)}
<section class="card" id="charts">
  <h2>시총 상위 {TOP_N}개 기업 주가 추이</h2>
  <div class="controls"><div class="seg" id="period"></div></div>
  <div class="chart" id="top5"></div>
</section>
<section class="card">
  <h2>구성 기업 시가총액 비중</h2>
  <p class="sub">{esc(data["last_date"])} 기준, 지금 업종에 들어 있는 기업</p>
  <div class="chart short" id="share"></div>
</section>
<section class="card">
  <h2>업종지수와 {ml}</h2>
  <p class="sub">선은 업종지수(시총가중, 왼쪽 눈금), 막대는 업종 합산 {ml.replace("분기 ", "")}(조원, 오른쪽 눈금). 옅은 막대는 아직 공시가 덜 모인 분기입니다. 두 눈금은 따로 맞춰져 있어 선과 막대의 높이를 직접 비교하면 안 됩니다.</p>
  <div class="chart" id="combo"></div>
</section>
<section class="card">
  <h2>업종 PER 추이</h2>
  <div class="chart short" id="per"></div>
</section>
<section class="card">
  <h2>시차 분석: 주가가 이익보다 먼저 움직였나</h2>
  <p class="sub">빨강 = 같은 방향으로 움직임(양의 상관), 파랑 = 반대 방향. <b>⚠ 표본 최대 {n_lag}개 — 우연히 나온 값일 수 있습니다.</b></p>
  <div class="chart short" id="lag"></div>
</section>
<section class="card">
  <h2>최근 분기 실적</h2>
  {quarter_table(info["quarters"], ml)}
</section>
{screening_html}
{notes(items)}
{COMPANY_DIALOG}
"""
    crumb = '<a class="crumb" href="../index.html">← 전체 업종</a>'
    return render(f"{name} 업종", body, data, "sector", 1, status_html, crumb, wide=True)


# ---------------------------------------------------------------- 실행

def build(site_dir: Path = SITE_DIR, data_dir: Path = DATA_DIR, cfg: dict | None = None,
          now: datetime | None = None) -> list[Path]:
    cfg = cfg or load_config()
    now = now or now_kst()
    inp = load_inputs(data_dir)
    if inp["daily"].empty or inp["prices"].empty or inp["cons"].empty:
        raise RuntimeError("업종지수·주가·구성종목 파일이 없습니다. 먼저 collect 와 metrics 를 실행하세요.")
    last_date = inp["daily"]["date"].max()
    status_html = status_block(inp["status"], inp["status_earn"], last_date.strftime("%Y-%m-%d"), now, inp["status_cns"],
                               inp["status_disc"], inp["status_prev"])

    assets = site_dir / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(plotly.__file__).parent / "package_data" / "plotly.min.js", assets / "plotly.min.js")
    for f in ("app.js", "style.css"):
        shutil.copyfile(WEB_DIR / f, assets / f)

    # 지금 구성종목만 수정주가·기업별 지표 계산
    need = set(inp["cons"][inp["cons"]["rebalance_date"] == inp["cons"]["rebalance_date"].max()]["ticker"])
    adj = adjust.add_adjusted(inp["prices"][inp["prices"]["ticker"].isin(need)])
    ttm = latest_ttm(inp["earnings"], last_date)
    caps = metrics.company_caps(inp["prices"][inp["prices"]["date"] == last_date], inp["prefs"])
    reported = last_reported_quarter(inp["earnings"], last_date)
    comps = {name: company_stats(current_members(inp["cons"], name), adj, ttm, last_date, caps, inp["consensus"], reported)
             for name in cfg["kr"]["sectors"]}
    last_per = inp["daily"].sort_values("date").groupby("sector")["per"].last()
    pers = {name: (last_per.get(name, NAN), sector_forward_per(c)[0], avg_per(c)[0]) for name, c in comps.items()}

    # 실적 프리뷰: 은행처럼 순이익을 이익 지표로 쓰는 업종의 종목은 순이익 기준(README 결정 4·29)
    metric_of, names, sec_of, close_of = {}, {}, {}, {}
    for name, c in comps.items():
        ni = cfg["kr"]["sectors"][name].get("profit") == "net_income"
        for _, r in c.iterrows():
            if ni:
                metric_of[r["ticker"]] = "ni"
            names[r["ticker"]] = r["name"]
            sec_of.setdefault(r["ticker"], name)
            close_of[r["ticker"]] = r["close"]
    today = pd.Timestamp(now.astimezone(KST).date())
    prev = preview.company_preview(sorted(names), inp["preview"], metric_of, close_of, inp["earnings"])
    cal_html = earnings_calendar_section(prev, preview.recent_results(inp["preview"], metric_of, list(names), today, RECENT_DAYS),
                                         names, sec_of, today)

    # 스크리닝: 종목당 한 번 계산(여러 업종에 있는 종목도 같은 결과). 금융 업종에 들어 있으면 금융 기준
    scfg = screening.load_config()
    fin_secs = set(scfg["financial"]["sectors"])
    sector_of = {}
    for name, c in comps.items():
        for t in c["ticker"]:
            if name in fin_secs or t not in sector_of:
                sector_of[t] = name
    all_stats = pd.concat(list(comps.values()), ignore_index=True) if comps else pd.DataFrame()
    screen_res = screening.screen(all_stats, sector_of, inp["raw"], inp["fund"], inp["earnings"], inp["prices"],
                                  inp["prefs"], last_date, scfg) if not all_stats.empty else {}
    if screen_res:
        screening.to_frame(screen_res, last_date).to_parquet(data_dir / "screening_kr.parquet", index=False)

    written = []
    out = site_dir / "index.html"
    hl = market_highlights(comps, orders_html=market_orders(inp["disclosures"], comps, last_date))
    out.write_text(build_overview(inp, cfg, status_html, pers, hl, cal_html, comps),
                   encoding="utf-8")
    written.append(out)

    info_co = load_companies()
    missing = [f"{names[t]}({t})" for t in sorted(names) if t not in info_co]
    if missing:
        logging.getLogger("dashboard").warning("사업 정보가 없는 기업 %d곳(config/companies.yaml 에 추가): %s", len(missing), ", ".join(missing))
    sec_dir = site_dir / "sector"
    if sec_dir.exists():
        shutil.rmtree(sec_dir)  # 설정에서 빠진 업종 페이지가 남지 않게
    sec_dir.mkdir(parents=True)
    for name, sec in cfg["kr"]["sectors"].items():
        out = sec_dir / page_name(name)
        out.write_text(build_sector(name, sec, inp, adj, last_date, status_html, cfg["settings"]["default_top_n"],
                                    comps[name], prev, screen_res, info_co),
                       encoding="utf-8")
        written.append(out)
    return written


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="대시보드(site/) 생성")
    p.add_argument("--out", type=Path, default=SITE_DIR, help="출력 폴더 (기본: site/)")
    args = p.parse_args(argv)
    log = setup_logging("dashboard")
    try:
        files = build(args.out)
    except Exception:
        log.exception("대시보드 생성 실패")
        return 1
    log.info("대시보드 %d개 페이지 생성: %s", len(files), args.out / "index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
