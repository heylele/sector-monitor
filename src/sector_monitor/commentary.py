"""자동 코멘트(규칙 기반): 수익률·변동성·거래대금·밸류에이션·공시 숫자를 쉬운 문장으로 바꾼다.

원인(왜 올랐는지)은 추측하지 않고, 숫자가 보여 주는 상태만 말한다. 문장 기준값은 아래 상수에 모아 둔다.
"""
from __future__ import annotations

import math

import pandas as pd

BIG_MOVE = 0.05        # 1주 ±5% 이상이면 '크게' 움직인 것으로 본다
TREND_3M = 0.10        # 3개월 ±10% 이상이면 추세가 있는 것으로 본다
DEEP_DD = -0.20        # 1년 고점 대비 -20% 이하면 언급
VOL_HIGH, VOL_LOW = 0.80, 0.20   # 변동성 1년 내 순위(0~1)
SURGE, BUSY, QUIET = 1.5, 1.2, 0.8   # 거래대금 5일 ÷ 20일
PER_BAND = 0.20        # PER이 3년 중간값보다 ±20% 이상이면 언급
FWD_BAND = 0.15        # 예상 PER이 지금보다 ±15% 이상 다르면 언급


def ok(v) -> bool:
    return v is not None and not (isinstance(v, float) and math.isnan(v)) and not pd.isna(v)


def p(v: float) -> str:
    return f"{v * 100:+.1f}%"


def trend(r1w, r1m, r3m) -> str | None:
    if not all(ok(v) for v in (r1w, r1m, r3m)):
        return None
    if r1w >= BIG_MOVE and r3m <= -TREND_3M:
        return f"최근 1주 {p(r1w)} 반등했지만, 3개월 기준으로는 {p(r3m)}로 아직 조정 구간입니다."
    if r1w <= -BIG_MOVE and r3m >= TREND_3M:
        return f"3개월 동안 {p(r3m)} 오른 뒤 최근 1주는 {p(r1w)} 쉬어 가는 모습입니다."
    if r1w > 0 and r1m > 0 and r3m > 0:
        return f"1주({p(r1w)})·1개월({p(r1m)})·3개월({p(r3m)}) 모두 올라 상승 흐름이 이어지고 있습니다."
    if r1w < 0 and r1m < 0 and r3m < 0:
        return f"1주({p(r1w)})·1개월({p(r1m)})·3개월({p(r3m)}) 모두 내려 약세가 이어지고 있습니다."
    return f"1주 {p(r1w)}, 1개월 {p(r1m)}, 3개월 {p(r3m)}로 기간별 방향이 엇갈립니다."


def drawdown(dd, r1y) -> str | None:
    parts = []
    if ok(r1y):
        parts.append(f"1년 수익률은 {p(r1y)}")
    if ok(dd) and dd <= DEEP_DD:
        parts.append(f"1년 중 가장 높았던 때보다 {abs(dd) * 100:.0f}% 낮은 수준")
    return ("이고, ".join(parts) + "입니다.") if parts else None


def volatility(vol, med, rank) -> str | None:
    if not all(ok(v) for v in (vol, med, rank)):
        return None
    if rank >= VOL_HIGH:
        return (f"최근 20일 변동성(연 {vol:.0%})이 최근 1년 중 상위 {max(1, round((1 - rank) * 100))}% 수준으로 커서, "
                f"하루 등락이 평소(연 {med:.0%})보다 큽니다.")
    if rank <= VOL_LOW:
        return f"변동성(연 {vol:.0%})은 최근 1년 중 낮은 편으로, 평소(연 {med:.0%})보다 잠잠합니다."
    return f"변동성(연 {vol:.0%})은 최근 1년 평소 수준(연 {med:.0%})입니다."


def volume(ratio) -> str | None:
    if not ok(ratio):
        return None
    if ratio >= SURGE:
        return f"거래대금이 20일 평균의 {ratio:.1f}배로 급증해 자금이 몰리고 있습니다."
    if ratio >= BUSY:
        return f"최근 5일 거래대금이 20일 평균보다 {(ratio - 1) * 100:.0f}% 많아 관심이 늘었습니다."
    if ratio <= QUIET:
        return f"최근 5일 거래대금이 20일 평균보다 {(1 - ratio) * 100:.0f}% 적어 관심이 줄었습니다."
    return None


def valuation(per, per_med_3y, fwd) -> str | None:
    out = []
    if ok(per) and ok(per_med_3y) and per_med_3y > 0:
        d = per / per_med_3y - 1
        if d <= -PER_BAND:
            out.append(f"업종 PER {per:.1f}배는 최근 3년 중간값({per_med_3y:.1f}배)보다 낮습니다")
        elif d >= PER_BAND:
            out.append(f"업종 PER {per:.1f}배는 최근 3년 중간값({per_med_3y:.1f}배)보다 높습니다")
        else:
            out.append(f"업종 PER {per:.1f}배는 최근 3년 중간값({per_med_3y:.1f}배)과 비슷합니다")
    if ok(per) and ok(fwd) and per > 0:
        g = fwd / per - 1
        if g <= -FWD_BAND:
            out.append(f"증권사 추정치 기준 예상 PER은 {fwd:.1f}배로 낮아, 이익이 늘 것으로 예상됩니다")
        elif g >= FWD_BAND:
            out.append(f"증권사 추정치 기준 예상 PER은 {fwd:.1f}배로 높아, 이익이 줄 것으로 예상됩니다")
    return (". ".join(out) + ".") if out else None


def orders(n: int, total: float) -> str | None:
    if not n:
        return None
    amt = f" (합계 {total / 1e12:,.1f}조원)" if ok(total) and total >= 1e12 else (
        f" (합계 {total / 1e8:,.0f}억원)" if ok(total) and total > 0 else "")
    return f"최근 30일 동안 수주 공시가 {n}건 있었습니다{amt}."


def sector_comment(flow: dict, per: float, per_med_3y: float, fwd: float, n_orders: int = 0,
                   orders_amt: float = float("nan")) -> list[str]:
    f = flow or {}
    lines = [
        trend(f.get("ret_1w"), f.get("ret_1m"), f.get("ret_3m")),
        drawdown(f.get("drawdown_1y"), f.get("ret_1y")),
        volatility(f.get("vol_20d"), f.get("vol_1y_median"), f.get("vol_rank_1y")),
        volume(f.get("value_traded_5d_vs_20d")),
        valuation(per, per_med_3y, fwd),
        orders(n_orders, orders_amt),
    ]
    return [x for x in lines if x]


def market_comment(flow: pd.DataFrame) -> list[str]:
    if flow.empty:
        return []
    f = flow.dropna(subset=["ret_1w"]).sort_values("ret_1w", ascending=False)
    n, up = len(f), int((f["ret_1w"] > 0).sum())
    lines = []
    if n:
        best = " · ".join(f"{r.sector}({p(r.ret_1w)})" for r in f.head(2).itertuples())
        worst = f.iloc[-1]
        lines.append(f"최근 1주 {n}개 업종 중 {up}개가 올랐습니다. 가장 강한 업종은 {best}, 가장 약한 업종은 "
                     f"{worst['sector']}({p(worst['ret_1w'])})입니다.")
    if "ret_3m" in flow:
        down3 = int((flow["ret_3m"] < 0).sum())
        if down3 >= max(1, round(len(flow) * 0.8)):
            lines.append(f"3개월 기준으로는 {down3}개 업종이 내려(평균 {p(flow['ret_3m'].mean())}), "
                         "시장 전반이 크게 조정을 받은 뒤입니다. 최근 반등이 이어지는지 함께 보세요.")
        elif (flow["ret_3m"] > 0).sum() >= round(len(flow) * 0.8):
            lines.append(f"3개월 기준으로는 대부분 업종이 올라(평균 {p(flow['ret_3m'].mean())}) 시장 전반이 강합니다.")
    if "vol_rank_1y" in flow:
        hot = flow[flow["vol_rank_1y"] >= VOL_HIGH].sort_values("vol_rank_1y", ascending=False)
        if not hot.empty:
            names = ", ".join(f"{r.sector}(연 {r.vol_20d:.0%})" for r in hot.itertuples())
            lines.append(f"변동성이 최근 1년 중 특히 커진 업종: {names}. 하루 등락이 커서 짧은 기간 수익률은 크게 흔들릴 수 있습니다.")
        else:
            lines.append("변동성이 최근 1년 중 특히 커진 업종은 없습니다.")
    surge = flow[flow["value_traded_5d_vs_20d"] >= SURGE]
    if not surge.empty:
        lines.append("거래대금 급증 업종: " + ", ".join(f"{r.sector}({r.value_traded_5d_vs_20d:.1f}배)" for r in surge.itertuples()) + ".")
    return lines
