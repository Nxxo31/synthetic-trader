"""Deriv MCP Server — Model Context Protocol stdio server for the synthetic trader.

Exposes the trading bot's capabilities as MCP tools so AI agents (and any MCP
client) can inspect markets, run backtests and place PAPER trades on Deriv.

Transport: newline-delimited JSON-RPC 2.0 over stdio (MCP standard).
Dependencies: none beyond the project's own (pandas, pyarrow, fastapi tree).

Two operation modes:
  * PUBLIC (no DERIV_API_TOKEN): market data tools work via Deriv's public
    WebSocket (ticks, candles, symbols). Trading tools return a clear error.
  * TRADING (token configured): balance, proposal, buy/sell on the DEMO
    account only — DEMO_MODE is enforced, there is no code path to real money
    in this server. Risk checks: stake cap (2% of balance) and daily loss
    circuit breaker (5%).

Run:  python mcp_deriv/server.py
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from typing import Any

# Make project imports work when launched from any cwd
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.connection.deriv_client import DerivClient, DerivConfig, DerivAPIError  # noqa: E402
from src.trading.kill_switch import is_killed, set_kill, clear_kill  # noqa: E402

SERVER_INFO = {"name": "deriv-trader", "version": "1.0.0"}
PROTOCOL_VERSION = "2024-11-05"

MAX_STAKE_PCT = 0.02          # 2% of balance per trade (AGENTS.md risk rule)
DAILY_LOSS_LIMIT_PCT = 0.05   # 5% daily loss circuit breaker


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _token_configured() -> bool:
    try:
        DerivConfig.from_yaml(str(PROJECT_ROOT / "config" / "deriv.yaml"))
        return True
    except Exception:
        return False


def _text_result(payload: Any) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, default=str)}]}


def _tool_error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _require_trading() -> DerivConfig:
    """Return config or raise RuntimeError with an actionable message."""
    try:
        return DerivConfig.from_yaml(str(PROJECT_ROOT / "config" / "deriv.yaml"))
    except Exception as e:
        raise RuntimeError(
            "DERIV_API_TOKEN no configurado. Trading autenticado deshabilitado. "
            "Crea .env con DERIV_API_TOKEN y DERIV_APP_ID (ver .env.template). "
            f"Detalle: {e}"
        ) from e


def _fallback_config() -> DerivConfig:
    """Public-only config for when the project YAML/env is unavailable.

    Finding #7: instantiating DerivClient via ``__new__`` skips __init__ and
    crashes connect_public(). Public market data needs no credentials — build
    a proper config with the repo's known public endpoints instead.
    """
    return DerivConfig(
        api_base_url="https://api.derivws.com",
        app_id="",
        api_token="",
        demo_account="",
        real_account="",
        is_demo=True,
        otp_lifetime=120,
        ws_demo_path="/trading/v1/options/ws/demo",
        ws_real_path="/trading/v1/options/ws/real",
        ws_public_path="/trading/v1/options/ws/public",
        otp_path="/trading/v1/options/accounts",
    )


async def _public_client() -> DerivClient:
    """Fresh public-WS client per call (stateless tools)."""
    try:
        cfg = DerivConfig.from_yaml(str(PROJECT_ROOT / "config" / "deriv.yaml"))
    except Exception:
        cfg = _fallback_config()
    client = DerivClient(cfg)
    await client.connect_public()
    return client


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

async def tool_status(_: dict) -> dict:
    killed = is_killed()
    return {
        "server": SERVER_INFO,
        "token_configured": _token_configured(),
        "mode": "trading" if _token_configured() else "public_data_only",
        "kill_switch": killed,
        "risk_rules": {
            "max_stake_pct": MAX_STAKE_PCT,
            "daily_loss_limit_pct": DAILY_LOSS_LIMIT_PCT,
            "demo_only": True,
        },
    }


async def tool_list_strategies(_: dict) -> dict:
    from src.trading.strategy_factory import available_strategies
    return {"strategies": available_strategies()}


async def tool_get_symbols(_: dict) -> dict:
    client = await _public_client()
    try:
        resp = await client.active_symbols()
        symbols = [
            {
                "symbol": s.get("symbol"),
                "display_name": s.get("display_name"),
                "market": s.get("market"),
                "submarket": s.get("submarket"),
                "exchange_is_open": s.get("exchange_is_open"),
            }
            for s in resp.get("active_symbols", [])
        ]
        return {"count": len(symbols), "symbols": symbols}
    finally:
        # disconnect() must never mask the tool's original result/error
        with contextlib.suppress(Exception):
            await client.disconnect()


async def tool_get_candles(params: dict) -> dict:
    symbol = params.get("symbol", "R_100")
    granularity = int(params.get("granularity", 60))
    count = int(params.get("count", 200))
    client = await _public_client()
    try:
        resp = await client.ticks_history(
            symbol=symbol, count=count, style="candles", granularity=granularity
        )
        candles = resp.get("candles", [])
        if params.get("save_to_cache"):
            import pandas as pd

            df = pd.DataFrame(candles)
            if not df.empty:
                df["epoch"] = pd.to_numeric(df["epoch"])
                df["datetime"] = pd.to_datetime(df["epoch"], unit="s")
                out_dir = PROJECT_ROOT / "data" / "candles"
                out_dir.mkdir(parents=True, exist_ok=True)
                out_file = out_dir / f"{symbol}_candles_{granularity}s.parquet"
                df.to_parquet(out_file, index=False)
        return {"symbol": symbol, "granularity": granularity, "count": len(candles), "candles": candles}
    finally:
        # disconnect() must never mask the tool's original result/error
        with contextlib.suppress(Exception):
            await client.disconnect()


async def tool_get_ticks(params: dict) -> dict:
    symbol = params.get("symbol", "R_100")
    count = int(params.get("count", 300))
    client = await _public_client()
    try:
        resp = await client.ticks_history(symbol=symbol, count=count, style="ticks")
        history = resp.get("history", {})
        return {
            "symbol": symbol,
            "count": len(history.get("prices", [])),
            "times": history.get("times", []),
            "prices": history.get("prices", []),
        }
    finally:
        # disconnect() must never mask the tool's original result/error
        with contextlib.suppress(Exception):
            await client.disconnect()


async def tool_get_balance(_: dict) -> dict:
    from src.trading.paper_execution import _extract_balance
    cfg = _require_trading()
    client = DerivClient(cfg)
    await client.connect()
    try:
        resp = await client.balance()
        nested = resp.get("balance") if isinstance(resp.get("balance"), dict) else {}
        return {"balance": _extract_balance(resp),
                "currency": nested.get("currency") if nested else resp.get("currency"),
                "account": cfg.account_id, "demo": cfg.is_demo}
    finally:
        # disconnect() must never mask the tool's original result/error
        with contextlib.suppress(Exception):
            await client.disconnect()


async def tool_get_portfolio(_: dict) -> dict:
    cfg = _require_trading()
    client = DerivClient(cfg)
    await client.connect()
    try:
        resp = await client.portfolio()
        return {"open_contracts": resp.get("portfolio", {}).get("contracts", [])}
    finally:
        # disconnect() must never mask the tool's original result/error
        with contextlib.suppress(Exception):
            await client.disconnect()


async def tool_profit_table(params: dict) -> dict:
    cfg = _require_trading()
    client = DerivClient(cfg)
    await client.connect()
    try:
        resp = await client.profit_table(limit=int(params.get("limit", 50)))
        return {"profit_table": resp.get("profit_table", {}).get("transactions", [])}
    finally:
        # disconnect() must never mask the tool's original result/error
        with contextlib.suppress(Exception):
            await client.disconnect()


async def tool_proposal(params: dict) -> dict:
    cfg = _require_trading()
    client = DerivClient(cfg)
    await client.connect()
    try:
        resp = await client.proposal(params.get("proposal_params", {}))
        return {"proposal": resp.get("proposal", {})}
    finally:
        # disconnect() must never mask the tool's original result/error
        with contextlib.suppress(Exception):
            await client.disconnect()


async def tool_place_paper_trade(params: dict) -> dict:
    """Place a PAPER (demo) trade via the shared execution path.

    All risk rules (kill switch, DEMO_MODE, stake cap, daily loss breaker)
    live in :mod:`src.trading.paper_execution` — single source of truth
    shared with the FastAPI API.
    """
    from src.trading.paper_execution import execute_paper_trade, TradeRefused

    symbol = params.get("symbol", "R_100")
    try:
        return await execute_paper_trade(
            symbol=symbol,
            contract_type=params.get("contract_type", "CALL"),
            stake=float(params.get("stake", 1.0)),
            duration=int(params.get("duration", 60)),
            duration_unit=params.get("duration_unit", "s"),
        )
    except TradeRefused as e:
        return _tool_error(str(e))


async def tool_run_backtest(params: dict) -> dict:
    import pandas as pd

    from src.backtest.engine import BacktestEngine
    from src.risk.manager import RiskConfig
    from src.trading.strategy_factory import create_strategy

    strategy_name = params.get("strategy")
    if not strategy_name:
        return _tool_error("Falta 'strategy'. Usa deriv_list_strategies.")
    symbol = params.get("symbol", "R_100")
    granularity = int(params.get("granularity", 60))
    count = int(params.get("count", 5000))

    cache = PROJECT_ROOT / "data" / "candles" / f"{symbol}_candles_{granularity}s.parquet"
    if not cache.exists():
        return _tool_error(
            f"Sin datos en cache: {cache.name}. Ejecuta deriv_get_candles con "
            "save_to_cache=true primero, luego reintenta el backtest."
        )
    df = pd.read_parquet(cache)
    if len(df) > count:
        df = df.tail(count).reset_index(drop=True)
    if len(df) < 100:
        return _tool_error(f"Datos insuficientes ({len(df)} velas, min 100).")

    engine = BacktestEngine(
        strategy=create_strategy(strategy_name, symbol=symbol),
        risk_config=RiskConfig(),
        spread_pips=float(params.get("spread_pips", 0.3)),
        slippage_pips=float(params.get("slippage_pips", 0.15)),
        use_dynamic_kelly=bool(params.get("use_dynamic_kelly", True)),
        use_circuit_breaker=bool(params.get("use_circuit_breaker", True)),
        candle_granularity_s=granularity,
    )
    result = engine.run(df, initial_capital=float(params.get("initial_capital", 10000)))
    return result.to_dict()


async def tool_bot_status(_: dict) -> dict:
    state_file = Path(os.environ.get("REALTIME_STATE_FILE", PROJECT_ROOT / "realtime" / "paper_state.json"))
    status: dict = {"kill_switch": is_killed(), "token_configured": _token_configured()}
    if state_file.exists():
        try:
            text = state_file.read_text(encoding="utf-8").strip()
            status["paper_state"] = json.loads(text) if text else None
        except json.JSONDecodeError:
            status["paper_state"] = None
            status["note"] = "paper_state.json corrupto o vacío"
    else:
        status["paper_state"] = None
        status["note"] = "Sin estado del paper runner (no iniciado en este host)."
    return status


async def tool_kill_switch(params: dict) -> dict:
    # Finding #6: 'status' (the schema default) must NOT activate the switch.
    action = params.get("action", "status")
    if action == "clear":
        return clear_kill()
    if action == "activate":
        return set_kill(
            reason=params.get("reason", "mcp manual"),
            source="mcp",
        )
    return is_killed()


# ---------------------------------------------------------------------------
# Tool registry (name → (schema, handler))
# ---------------------------------------------------------------------------

TOOLS: dict[str, tuple[dict, Any]] = {
    "deriv_status": ({"type": "object", "properties": {}}, tool_status),
    "deriv_list_strategies": ({"type": "object", "properties": {}}, tool_list_strategies),
    "deriv_get_symbols": ({"type": "object", "properties": {}}, tool_get_symbols),
    "deriv_get_candles": ({
        "type": "object",
        "properties": {
            "symbol": {"type": "string"},
            "granularity": {"type": "integer", "enum": [60, 300, 900, 1800, 3600, 14400, 86400]},
            "count": {"type": "integer"},
            "save_to_cache": {"type": "boolean", "description": "Guarda parquet para backtest"},
        },
    }, tool_get_candles),
    "deriv_get_ticks": ({
        "type": "object",
        "properties": {"symbol": {"type": "string"}, "count": {"type": "integer"}},
    }, tool_get_ticks),
    "deriv_get_balance": ({"type": "object", "properties": {}}, tool_get_balance),
    "deriv_get_portfolio": ({"type": "object", "properties": {}}, tool_get_portfolio),
    "deriv_profit_table": ({
        "type": "object",
        "properties": {"limit": {"type": "integer"}},
    }, tool_profit_table),
    "deriv_proposal": ({
        "type": "object",
        "properties": {"proposal_params": {"type": "object"}},
    }, tool_proposal),
    "deriv_place_paper_trade": ({
        "type": "object",
        "properties": {
            "symbol": {"type": "string"},
            "contract_type": {"type": "string", "enum": ["CALL", "PUT"]},
            "stake": {"type": "number"},
            "duration": {"type": "integer"},
            "duration_unit": {"type": "string", "enum": ["s", "m", "h", "d"]},
        },
        "required": ["symbol", "contract_type", "stake", "duration"],
    }, tool_place_paper_trade),
    "deriv_run_backtest": ({
        "type": "object",
        "properties": {
            "strategy": {"type": "string"},
            "symbol": {"type": "string"},
            "granularity": {"type": "integer"},
            "count": {"type": "integer"},
            "initial_capital": {"type": "number"},
        },
        "required": ["strategy"],
    }, tool_run_backtest),
    "deriv_bot_status": ({"type": "object", "properties": {}}, tool_bot_status),
    "deriv_kill_switch": ({
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["status", "activate", "clear"]},
            "reason": {"type": "string"},
        },
    }, tool_kill_switch),
}


def _tools_manifest() -> list[dict]:
    manifest = []
    descriptions = {
        "deriv_status": "Estado del servidor: token, modo, kill switch, reglas de riesgo",
        "deriv_list_strategies": "Estrategias registradas en el factory",
        "deriv_get_symbols": "Símbolos activos en Deriv (público, sin auth)",
        "deriv_get_candles": "Velas históricas (público). save_to_cache=true prepara backtest",
        "deriv_get_ticks": "Ticks históricos (público, sin auth)",
        "deriv_get_balance": "Balance de la cuenta (requiere token; solo demo)",
        "deriv_get_portfolio": "Contratos abiertos (requiere token; solo demo)",
        "deriv_profit_table": "Historial de P&L (requiere token; solo demo)",
        "deriv_proposal": "Propuesta de precio para un contrato (requiere token)",
        "deriv_place_paper_trade": "Coloca trade PAPER en cuenta demo (kill switch + risk caps activos)",
        "deriv_run_backtest": "Ejecuta backtest con datos en cache",
        "deriv_bot_status": "Estado del paper runner + kill switch",
        "deriv_kill_switch": "Kill switch: status | activate | clear",
    }
    for name, (schema, _fn) in TOOLS.items():
        manifest.append({
            "name": name,
            "description": descriptions.get(name, name),
            "inputSchema": schema,
        })
    return manifest


# ---------------------------------------------------------------------------
# JSON-RPC dispatch
# ---------------------------------------------------------------------------

def dispatch(msg: dict | list[dict] | Any) -> dict | list[dict] | None:
    """Public entry: one JSON-RPC message (object or batch array).

    Robustness (findings #8/#19): non-dict messages, arrays (batch), scalars
    and client→server responses (no ``method``) are handled without killing
    the stdio loop; notifications never produce a response.
    """
    if isinstance(msg, list):
        responses = [r for m in msg if isinstance(m, dict) and (r := _dispatch_single(m)) is not None]
        return responses if responses else None
    return _dispatch_single(msg)


def _dispatch_single(msg: Any) -> dict | None:
    """Handle a single (non-batch) JSON-RPC message."""
    if not isinstance(msg, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: not an object"},
        }

    method = msg.get("method")
    req_id = msg.get("id")

    # JSON-RPC 2.0: a message without "id" is a notification (no response),
    # as are notifications/* and client→server responses (no method).
    if not method or method.startswith("notifications/") or "id" not in msg:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tools_manifest()}}

    if method == "tools/call":
        params = msg.get("params", {})
        if not isinstance(params, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid params: not an object"},
            }
        name = params.get("name", "")
        args = params.get("arguments", {}) or {}
        entry = TOOLS.get(name)
        if not entry:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: {name}"},
            }
        _schema, handler = entry
        try:
            result = asyncio.run(handler(args))
            # MCP spec: every tool result is {content: [...], isError?}.
            # Handlers may return raw payloads — wrap uniformly here.
            if "content" not in result:
                result = _text_result(result)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except (RuntimeError, DerivAPIError) as e:
            return {"jsonrpc": "2.0", "id": req_id, "result": _tool_error(str(e))}
        except Exception as e:  # unexpected — report, keep server alive
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": _tool_error(f"{type(e).__name__}: {e}"),
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    """stdio loop: one JSON message per line."""
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue  # tolerate noise, stay alive
        try:
            response = dispatch(msg)
        except Exception as e:  # a buggy tool must never kill the stdio loop
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32603, "message": f"Internal error: {e}"},
            }
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
