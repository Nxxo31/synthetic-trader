"""Tests for the Deriv MCP server, kill switch and paper trading console API.

Offline-safe: no network. Tools that require the Deriv WebSocket are covered
by handshake/dispatch-level tests (unknown tool, error contract), and the
pre-trade risk gates are tested directly via paper_execution.preflight_checks.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import AsyncIterator

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp_deriv import server as mcp_server  # noqa: E402
from src.trading import kill_switch  # noqa: E402
from src.trading.paper_execution import TradeRefused, preflight_checks  # noqa: E402


# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------

def test_kill_switch_cycle(tmp_path, monkeypatch):
    monkeypatch.setattr(kill_switch, "KILL_FLAG_FILE", tmp_path / "kill.json")
    assert kill_switch.is_killed()["active"] is False

    payload = kill_switch.set_kill(reason="test", source="pytest")
    assert payload["active"] is True
    assert payload["reason"] == "test"
    assert kill_switch.is_killed()["active"] is True
    assert kill_switch.is_killed()["reason"] == "test"

    kill_switch.clear_kill()
    assert kill_switch.is_killed()["active"] is False


def test_kill_switch_corrupt_file_fails_safe(tmp_path, monkeypatch):
    flag = tmp_path / "kill.json"
    flag.write_text("{corrupt", encoding="utf-8")
    monkeypatch.setattr(kill_switch, "KILL_FLAG_FILE", flag)
    assert kill_switch.is_killed()["active"] is True  # fail safe


# ---------------------------------------------------------------------------
# Paper execution preflight gates
# ---------------------------------------------------------------------------

def test_preflight_refuses_when_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(kill_switch, "KILL_FLAG_FILE", tmp_path / "kill.json")
    monkeypatch.setattr("src.trading.paper_execution.is_killed", lambda: {"active": True, "reason": "x"})
    with pytest.raises(TradeRefused, match="Kill switch"):
        preflight_checks(stake=1.0)


def test_preflight_refuses_invalid_contract():
    # contract validation lives in execute_paper_trade; here we test stake gate
    with pytest.raises(TradeRefused):
        preflight_checks(stake=0.0)


# ---------------------------------------------------------------------------
# MCP protocol dispatch
# ---------------------------------------------------------------------------

def _rpc(method: str, msg_id: int = 1, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}


def test_mcp_initialize_handshake():
    resp = mcp_server.dispatch(_rpc("initialize"))
    assert resp["result"]["protocolVersion"] == mcp_server.PROTOCOL_VERSION
    assert resp["result"]["serverInfo"]["name"] == "deriv-trader"
    assert "tools" in resp["result"]["capabilities"]


def test_mcp_notifications_return_none():
    assert mcp_server.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_mcp_tools_list_has_expected_tools():
    resp = mcp_server.dispatch(_rpc("tools/list"))
    names = {t["name"] for t in resp["result"]["tools"]}
    assert {
        "deriv_status", "deriv_list_strategies", "deriv_get_symbols", "deriv_get_candles",
        "deriv_get_ticks", "deriv_get_balance", "deriv_get_portfolio", "deriv_profit_table",
        "deriv_proposal", "deriv_place_paper_trade", "deriv_run_backtest",
        "deriv_bot_status", "deriv_kill_switch",
    } <= names
    # Every tool carries a JSON schema
    for tool in resp["result"]["tools"]:
        assert tool["inputSchema"]["type"] == "object"


def test_mcp_unknown_tool_is_error():
    resp = mcp_server.dispatch(
        _rpc("tools/call", params={"name": "nope", "arguments": {}})
    )
    assert resp["error"]["code"] == -32602


def test_mcp_unknown_method_is_error():
    resp = mcp_server.dispatch(_rpc("bogus/method"))
    assert resp["error"]["code"] == -32601


def _tool_payload(resp: dict) -> dict:
    """Unwrap a tools/call response into its JSON payload."""
    result = resp["result"]
    assert "content" in result, f"tool call failed: {result}"
    return json.loads(result["content"][0]["text"])


def test_mcp_status_tool_reports_mode():
    data = _tool_payload(mcp_server.dispatch(
        _rpc("tools/call", params={"name": "deriv_status", "arguments": {}})
    ))
    assert data["mode"] in ("trading", "public_data_only")
    assert data["risk_rules"]["demo_only"] is True
    assert "token_configured" in data


def test_mcp_list_strategies_returns_registry():
    data = _tool_payload(mcp_server.dispatch(
        _rpc("tools/call", params={"name": "deriv_list_strategies", "arguments": {}})
    ))
    assert "strategies" in data and len(data["strategies"]) > 0


def test_mcp_bot_status_shape():
    data = _tool_payload(mcp_server.dispatch(
        _rpc("tools/call", params={"name": "deriv_bot_status", "arguments": {}})
    ))
    assert "kill_switch" in data and "paper_state" in data


def test_mcp_paper_trade_refused_by_kill_switch(tmp_path, monkeypatch):
    """Kill switch activo → tool call returns isError with the reason."""
    monkeypatch.setattr("src.trading.paper_execution.is_killed",
                        lambda: {"active": True, "reason": "pytest-halt"})
    resp = mcp_server.dispatch(_rpc("tools/call", params={
        "name": "deriv_place_paper_trade",
        "arguments": {"symbol": "R_100", "contract_type": "CALL", "stake": 1.0, "duration": 60},
    }))
    result = resp["result"]
    assert result.get("isError") is True
    assert "Kill switch" in result["content"][0]["text"]


# ---------------------------------------------------------------------------
# Review-fix regression tests (2026-12-14 code review)
# ---------------------------------------------------------------------------

def test_mcp_kill_switch_status_does_not_activate(tmp_path, monkeypatch):
    """Finding #6: consultar el estado (action default 'status') NUNCA activa."""
    monkeypatch.setattr(kill_switch, "KILL_FLAG_FILE", tmp_path / "kill.json")
    resp = _tool_payload(mcp_server.dispatch(_rpc("tools/call", params={
        "name": "deriv_kill_switch", "arguments": {},
    })))
    assert resp["active"] is False
    assert kill_switch.is_killed()["active"] is False


def test_mcp_dispatch_survives_garbage():
    """Finding #8: scalars/batches/params raros no matan el dispatch."""
    assert mcp_server.dispatch(42)["error"]["code"] == -32600
    assert mcp_server.dispatch({"jsonrpc": "2.0", "method": "tools/list"}) is None  # notif
    batch = mcp_server.dispatch([
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/x"},  # dropped
    ])
    assert isinstance(batch, list) and len(batch) == 1 and batch[0]["id"] == 1


def test_preflight_refuses_real_account_mislabeled_as_demo(tmp_path, monkeypatch):
    """Finding #2: is_demo=true apuntando a cuenta ROT (real) debe rechazarse."""
    import src.trading.paper_execution as pe

    class _FakeCfg:
        is_demo = True
        demo_account = "ROT92215439"  # real account mislabeled as demo
        real_account = "ROT92215439"

        @property
        def account_id(self):
            return self.demo_account

    monkeypatch.setattr(pe.DerivConfig, "from_yaml", classmethod(lambda cls, path: _FakeCfg()))
    monkeypatch.setattr("src.trading.paper_execution.is_killed", lambda: {"active": False})
    with pytest.raises(TradeRefused, match="no es demo"):
        pe.preflight_checks(stake=1.0)


def test_preflight_counts_manual_exposure_in_daily_cap(tmp_path, monkeypatch):
    """Finding #4: los trades manuales del día consumen el presupuesto diario."""
    import src.trading.paper_execution as pe

    ledger = tmp_path / "manual_trades.jsonl"
    today = pe._today_utc()
    ledger.write_text(
        json.dumps({"ts": f"{today}T10:00:00+00:00", "stake": 400.0}) + "\n"
        + json.dumps({"ts": f"{today}T11:00:00+00:00", "stake": 50.0}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pe, "MANUAL_TRADES_FILE", ledger)

    class _FakeCfg:
        is_demo = True
        account_id = "DOT93744719"

    monkeypatch.setattr(pe.DerivConfig, "from_yaml", classmethod(lambda cls, path: _FakeCfg()))
    monkeypatch.setattr("src.trading.paper_execution.is_killed", lambda: {"active": False})

    # 400 + 50 + 60 = 510 > 500 (5% de 10k) → rechazado
    with pytest.raises(TradeRefused, match="Exposición manual"):
        pe.preflight_checks(stake=60.0)
    # 400 + 50 + 49 = 499 < 500 → pasa
    assert pe.preflight_checks(stake=49.0)["config"] is not None


def test_daily_pnl_uses_today_trades_not_lifetime(tmp_path, monkeypatch):
    """Finding #3: el breaker lee trades.jsonl filtrado por fecha, no pnl lifetime."""
    import src.trading.paper_execution as pe

    trades = tmp_path / "trades.jsonl"
    today = pe._today_utc()
    trades.write_text(
        json.dumps({"timestamp": f"{today}T10:00:00+00:00", "pnl": -400.0}) + "\n"
        + json.dumps({"timestamp": f"{today}T11:00:00+00:00", "pnl": -150.0}) + "\n"
        + json.dumps({"timestamp": "2020-01-01T00:00:00+00:00", "pnl": -9000.0}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pe, "TRADES_FILE", trades)
    # El -9000 lifetime NO cuenta; hoy solo -550 > -500 → aún no dispara el breaker
    assert pe._today_realized_pnl() == -550.0
    assert pe._daily_loss_used() == -550.0


async def test_api_control_token_gate(api_client: httpx.AsyncClient, monkeypatch):
    """Finding #1: con TRADER_CONTROL_TOKEN seteado, POST mutante sin header → 401."""
    monkeypatch.setenv("TRADER_CONTROL_TOKEN", "s3cret")
    r = await api_client.post("/api/bot/kill", params={"reason": "x"})
    assert r.status_code == 401
    r2 = await api_client.post(
        "/api/bot/kill", params={"reason": "x"}, headers={"X-Trader-Token": "s3cret"}
    )
    assert r2.status_code == 200
    await api_client.post("/api/bot/clear-kill", headers={"X-Trader-Token": "s3cret"})


# ---------------------------------------------------------------------------
# API endpoints (httpx.AsyncClient over ASGI transport — suite pattern)
# ---------------------------------------------------------------------------

@pytest.fixture
def isolated_realtime(tmp_path: Path, monkeypatch) -> Path:
    """Redirect the server's realtime state files to a temp dir."""
    import src.api.server as api_server
    import src.trading.paper_execution as pe

    rt = tmp_path / "realtime"
    rt.mkdir(exist_ok=True)
    monkeypatch.setattr(api_server, "REALTIME_STATE_FILE", rt / "paper_state.json")
    monkeypatch.setattr(pe, "PAPER_STATE_FILE", rt / "paper_state.json")
    return rt


@pytest.fixture
async def api_client(isolated_realtime: Path) -> AsyncIterator[httpx.AsyncClient]:
    from src.api.server import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_api_deriv_status(api_client: httpx.AsyncClient):
    r = await api_client.get("/api/deriv/status")
    assert r.status_code == 200
    data = r.json()
    assert "token_configured" in data
    assert data["risk_rules"]["demo_only"] is True


async def test_api_bot_control_shape(api_client: httpx.AsyncClient):
    r = await api_client.get("/api/bot/control")
    assert r.status_code == 200
    data = r.json()
    assert "kill_switch" in data and "paper_state" in data


async def test_api_bot_kill_and_clear(api_client: httpx.AsyncClient):
    r = await api_client.post("/api/bot/kill", params={"reason": "pytest"})
    assert r.status_code == 200
    assert r.json()["active"] is True

    r2 = await api_client.post("/api/bot/clear-kill")
    assert r2.status_code == 200
    assert r2.json()["active"] is False


async def test_api_trade_paper_rejects_bad_contract(api_client: httpx.AsyncClient):
    r = await api_client.post(
        "/api/trade/paper",
        json={"symbol": "R_100", "contract_type": "SIDEWAYS", "stake": 1.0, "duration": 60},
    )
    assert r.status_code == 400


async def test_api_trade_paper_refused_has_detail(api_client: httpx.AsyncClient):
    """Kill switch activo → 403 con detalle (camino offline, sin broker)."""
    kill_switch.set_kill(reason="pytest", source="pytest")
    try:
        r = await api_client.post(
            "/api/trade/paper",
            json={"symbol": "R_100", "contract_type": "CALL", "stake": 1.0, "duration": 60},
        )
        assert r.status_code == 403
        assert "Kill switch" in r.json()["detail"]
    finally:
        kill_switch.clear_kill()
