"""4단계 테스트: 매일 실행 순서·실패 처리, 실적 '새 공시만' 확인, 워크플로우 설정 (인터넷 없이)."""
from datetime import date
from pathlib import Path

import pandas as pd
import yaml

from sector_monitor import daily, earnings

ROOT = Path(__file__).resolve().parents[1]


def _steps(log, fail_at=None, raise_at=None):
    def mk(name):
        def fn(cfg):
            log.append(name)
            if name == raise_at:
                raise RuntimeError("boom")
            return 1 if name == fail_at else 0
        return fn
    return [(n, mk(n)) for n in ("수집", "계산", "대시보드")]


def test_daily_all_ok():
    log = []
    code, res = daily.run(_steps(log))
    assert code == 0 and log == ["수집", "계산", "대시보드"]


def test_daily_failure_still_runs_later_steps():
    log = []
    code, res = daily.run(_steps(log, fail_at="수집"))
    assert code == 1 and log == ["수집", "계산", "대시보드"]      # 실패해도 화면은 만든다
    log = []
    code, res = daily.run(_steps(log, raise_at="계산"))
    assert code == 1 and log == ["수집", "계산", "대시보드"] and res[1][1].startswith("실패(")


def test_daily_summary(tmp_path):
    p = tmp_path / "summary.md"
    daily.write_summary([("주가 수집", "성공", 3.0), ("공시 수집", "실패", 1.0)], str(p))
    text = p.read_text(encoding="utf-8")
    assert "✅ 성공" in text and "❌ 실패" in text


def test_earnings_plan_rechecks_only_new_filers():
    corp = pd.DataFrame({"ticker": ["A", "B"], "corp_code": ["001", "002"], "acc_mt": [12, 12]})
    checked = pd.Timestamp("2026-11-25")
    raw = pd.DataFrame([{"ticker": t, "bsns_year": 2026, "reprt_code": "11014", "status": "nodata", "checked_at": checked}
                        for t in ("A", "B")])
    today = date(2026, 12, 3)
    needed = {"A": (2026, 2026), "B": (2026, 2026)}
    q3 = lambda plan: sorted(t for t, y, c in plan if c == "11014")
    assert q3(earnings.kr_plan(needed, corp, raw, today)) == ["A", "B"]             # 목록 조회 실패 → 전부 확인
    assert q3(earnings.kr_plan(needed, corp, raw, today, filed={"002"})) == ["B"]   # 새 정기공시 낸 B만
    raw_a = raw[raw["ticker"] == "B"]                                                # A는 처음 받는 보고서
    assert "A" in q3(earnings.kr_plan(needed, corp, raw_a, today, filed=set()))


def test_workflow_schedule_and_secrets():
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "daily.yml").read_text(encoding="utf-8"))
    on = wf[True] if True in wf else wf["on"]       # YAML 1.1에서 'on'은 True로 읽힘
    assert on["schedule"][0]["cron"] == "30 7 * * 1-5"
    assert "workflow_dispatch" in on
    steps = wf["jobs"]["update"]["steps"]
    run = next(s for s in steps if s.get("id") == "run")
    assert run["continue-on-error"] is True
    assert set(run["env"]) == {"DART_API_KEY", "KRX_ID", "KRX_PW"}
    assert all("${{ secrets." in v for v in run["env"].values())
    assert steps[-1]["if"] == "steps.run.outcome == 'failure'"   # 마지막에 실패로 끝내 알림
    names = [s.get("name", "") for s in steps]
    assert names.index("data/ 변경분 커밋") < names.index("Cloudflare Pages 배포") < len(names) - 1
    deploy = next(s for s in steps if s.get("name") == "Cloudflare Pages 배포")
    assert set(deploy["env"]) == {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"}
    assert "pages deploy site --project-name=sector-monitor" in deploy["run"]
    text = yaml.safe_dump(wf)
    assert "deploy-pages" not in text and "github-pages" not in text   # GitHub Pages 배포는 쓰지 않음
    assert "pages" not in wf["permissions"]


def test_env_file_is_ignored():
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in lines
