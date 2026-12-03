"""Parquet 저장소: 읽기, 병합 저장(중복 제거), 종목별 마지막 저장일."""
from __future__ import annotations

from pathlib import Path

import pandas as pd


def read(path: Path, columns: list[str] | None = None) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=columns or [])
    return pd.read_parquet(path)


def upsert(path: Path, new: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    """기존 파일과 합치고 같은 키(예: date+ticker)는 새 값으로 덮어쓴다."""
    if new.empty:
        return read(path)
    old = read(path)
    merged = new if old.empty else pd.concat([old, new], ignore_index=True)
    merged = merged.drop_duplicates(subset=keys, keep="last").sort_values(keys).reset_index(drop=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    merged.to_parquet(tmp, index=False)
    tmp.replace(path)  # 쓰는 도중 실패해도 기존 파일이 깨지지 않게
    return merged


def last_dates(df: pd.DataFrame) -> dict[str, pd.Timestamp]:
    """종목별 마지막 저장일."""
    if df.empty:
        return {}
    return df.groupby("ticker")["date"].max().to_dict()
