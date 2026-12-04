"""매일 자동 실행(4단계): python -m sector_monitor.daily

순서: 주가 증분 수집 → 실적(새 정기공시가 있는 종목만) → 증권사 추정치 → 주요 공시 → 실적 프리뷰 → 지표 계산 → 대시보드 생성.
실적 프리뷰는 공시(IR·잠정실적) 다음에 돌려야 발표 예정일에 그날 공시가 반영된다.
한 단계가 실패해도 다음 단계는 계속 진행한다(받은 데이터는 저장하고 화면도 만든다 — README 결정 8).
끝에 하나라도 실패한 단계가 있으면 종료 코드 1 → GitHub Actions가 실패로 끝나 알림 메일이 간다.
일부 종목만 실패한 경우는 각 단계가 성공(0)으로 돌려주고 경고만 남기므로 실패로 치지 않는다.
"""
from __future__ import annotations

import os
import sys
import time

from . import collect, consensus, dashboard, disclosures, earnings, metrics, preview
from .settings import load_config, now_kst

# (이름, 실행 함수). 실행 함수는 종료 코드(0 = 성공)를 돌려준다.
STEPS = [
    ("주가 수집", lambda cfg: collect.run_kr(cfg)),
    ("실적 수집", lambda cfg: earnings.run_kr(cfg)),
    ("추정치 수집", lambda cfg: consensus.run()),
    ("공시 수집", lambda cfg: disclosures.run()),
    ("실적 프리뷰 수집", lambda cfg: preview.run()),
    ("지표 계산", lambda cfg: metrics.run_kr(cfg)),
    ("대시보드 생성", lambda cfg: dashboard.main([])),
]


def run(steps=STEPS) -> tuple[int, list[tuple[str, str, float]]]:
    cfg = load_config()
    results = []
    for name, fn in steps:
        t0 = time.monotonic()
        try:
            code = fn(cfg)
            outcome = "성공" if code == 0 else "실패"
        except Exception as e:  # 각 단계는 스스로 오류를 잡지만, 혹시 새어 나온 예외도 다음 단계를 막지 않게
            outcome = f"실패({type(e).__name__})"
        results.append((name, outcome, time.monotonic() - t0))
        print(f"[{now_kst():%H:%M:%S}] {name}: {outcome} ({results[-1][2]:.0f}초)", flush=True)
    failed = [r for r in results if r[1] != "성공"]
    return (1 if failed else 0), results


def write_summary(results, path: str | None) -> None:
    """GitHub Actions 실행 화면에 표로 보이게(GITHUB_STEP_SUMMARY)."""
    if not path:
        return
    lines = ["| 단계 | 결과 | 걸린 시간 |", "|---|---|---|"]
    lines += [f"| {n} | {'✅' if o == '성공' else '❌'} {o} | {s:.0f}초 |" for n, o, s in results]
    lines.append("\n자세한 문제 목록은 data/status_*.json 과 대시보드 상단에 있습니다.")
    with open(path, "a", encoding="utf-8") as f:
        f.write("## 업종 모니터 일일 실행\n\n" + "\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    code, results = run()
    write_summary(results, os.getenv("GITHUB_STEP_SUMMARY"))
    if code:
        print("실패한 단계가 있습니다: " + ", ".join(n for n, o, _ in results if o != "성공"), file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
