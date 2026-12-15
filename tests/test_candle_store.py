"""Tests for CandleStore — continuous Parquet accumulation."""
from __future__ import annotations

import tempfile
from pathlib import Path

import pandas as pd
import pytest

from src.data.store import CandleStore, REQUIRED_COLS


def _df(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    df["epoch"] = pd.to_numeric(df["epoch"])
    return df


def test_store_append_dedupe(tmp_path: Path):
    store = CandleStore(tmp_path)
    df1 = _df([{"epoch": 1000, "open": 1, "high": 1.1, "low": 0.9, "close": 1.05}])
    store.append("R_100", 60, df1)
    # same epoch → no dup
    df2 = _df([{"epoch": 1000, "open": 1, "high": 1.1, "low": 0.9, "close": 1.05}])
    store.append("R_100", 60, df2)
    loaded = store.load("R_100", 60)
    assert len(loaded) == 1


def test_store_append_new_epoch(tmp_path: Path):
    store = CandleStore(tmp_path)
    base = _df([{"epoch": 1000, "open": 1, "high": 1.1, "low": 0.9, "close": 1.05}])
    store.append("R_100", 60, base)
    # new epoch
    df3 = _df([{"epoch": 1060, "open": 1.05, "high": 1.15, "low": 1.0, "close": 1.10}])
    store.append("R_100", 60, df3)
    loaded = store.load("R_100", 60)
    assert len(loaded) == 2
    assert loaded["epoch"].tolist() == [1000, 1060]


def test_store_load_missing(tmp_path: Path):
    store = CandleStore(tmp_path)
    df = store.load("R_100", 60)
    assert df.empty
    assert set(df.columns) == REQUIRED_COLS


def test_store_missing_required_cols_raises(tmp_path: Path):
    store = CandleStore(tmp_path)
    bad = pd.DataFrame({"epoch": [1000], "open": [1]})
    with pytest.raises(ValueError, match="columnas requeridas"):
        store.append("R_100", 60, bad)


def test_store_stats(tmp_path: Path):
    store = CandleStore(tmp_path)
    df = _df([
        {"epoch": 1000, "open": 1, "high": 1.1, "low": 0.9, "close": 1.05},
        {"epoch": 1060, "open": 1.05, "high": 1.15, "low": 1.0, "close": 1.10},
    ])
    store.append("R_100", 60, df)
    s = store.stats("R_100", 60)
    assert s["rows"] == 2
    assert s["first_epoch"] == 1000
    assert s["last_epoch"] == 1060
    assert s["last_close"] == 1.10
