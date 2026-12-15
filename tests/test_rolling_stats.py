"""Tests for rolling_stats — real-time strategy ranking from ledgers."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from src.analysis.rolling_stats import strategy_stats


def _write_jsonl(path: Path, records: list[dict]):
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def test_rolling_stats_empty(tmp_path, monkeypatch):
    # Aislar REALTIME_DIR
    rt = tmp_path / "realtime"
    rt.mkdir(parents=True)
    (rt / "trades.jsonl").write_text("")
    (rt / "manual_trades.jsonl").write_text("")
    (rt / "contracts.jsonl").write_text("")

    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import src.analysis.rolling_stats as rs
    monkeypatch.setattr(rs, "REALTIME_DIR", rt)

    res = rs.strategy_stats()
    assert res["ranking"] == []
    assert res["detail"] == []


def test_rolling_stats_with_settled_contracts(tmp_path, monkeypatch):
    rt = tmp_path / "realtime"
    rt.mkdir(parents=True)
    _write_jsonl(rt / "trades.jsonl", [])
    _write_jsonl(rt / "manual_trades.jsonl", [])
    _write_jsonl(rt / "contracts.jsonl", [
        {"settled": True, "contract_id": 1, "strategy_ref": "volatility", "symbol": "R_100",
         "won": True, "pnl": 0.89, "stake": 1.0, "settled_ts": "2024-01-01T10:00:00+00:00"},
        {"settled": True, "contract_id": 2, "strategy_ref": "volatility", "symbol": "R_100",
         "won": True, "pnl": 0.89, "stake": 1.0, "settled_ts": "2024-01-01T11:00:00+00:00"},
        {"settled": True, "contract_id": 3, "strategy_ref": "breakout", "symbol": "RB100",
         "won": False, "pnl": -1.0, "stake": 1.0, "settled_ts": "2024-01-01T12:00:00+00:00"},
    ])

    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import src.analysis.rolling_stats as rs
    monkeypatch.setattr(rs, "REALTIME_DIR", rt)

    res = rs.strategy_stats()
    vol = next((r for r in res["ranking"] if r["strategy"] == "volatility"), None)
    assert vol is not None
    assert vol["win_rate"] == 1.0
    assert vol["expectancy"] > 0
    assert vol["edge_vs_breakeven"] > 0
    bo = next((r for r in res["ranking"] if r["strategy"] == "breakout"), None)
    assert bo is not None
    assert bo["win_rate"] == 0.0


def test_pending_manual_trades_not_counted(tmp_path, monkeypatch):
    rt = tmp_path / "realtime"
    rt.mkdir(parents=True)
    _write_jsonl(rt / "trades.jsonl", [])
    _write_jsonl(rt / "manual_trades.jsonl", [
        {"ts": "2024-01-01T10:00:00+00:00", "stake": 1.0, "strategy": "manual", "symbol": "R_100"},
    ])
    _write_jsonl(rt / "contracts.jsonl", [])

    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import src.analysis.rolling_stats as rs
    monkeypatch.setattr(rs, "REALTIME_DIR", rt)

    res = rs.strategy_stats()
    for r in res["ranking"]:
        assert r["n_settled"] == 0
        assert r["pending"] >= 1
