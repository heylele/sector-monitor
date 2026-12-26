"""모든 테스트 공통: 테스트가 실제 data/ 파일을 바꾸지 못하게 지킨다.

테스트 실행 전후로 data/ 아래 파일의 수정 시각·크기를 비교해, 하나라도 다시 쓰이거나 생기거나 지워지면
어느 파일인지 알려 주며 실패한다. (2026-12-27: 수집 테스트가 data/preferred_kr.parquet를 덮어쓴 일이 있었음)
"""
from __future__ import annotations

import pytest

from sector_monitor.settings import DATA_DIR


def _snapshot() -> dict[str, tuple[int, int]]:
    if not DATA_DIR.exists():
        return {}
    # 내용이 같아도 다시 쓰면 수정 시각이 바뀌므로 잡아낸다
    return {str(p.relative_to(DATA_DIR)): (p.stat().st_mtime_ns, p.stat().st_size)
            for p in DATA_DIR.rglob("*") if p.is_file()}


@pytest.fixture(autouse=True)
def _data_dir_untouched():
    before = _snapshot()
    yield
    after = _snapshot()
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    assert not changed, f"테스트가 실제 data/ 파일을 바꿨습니다: {changed}"
