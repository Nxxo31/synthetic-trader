"""Paper trade execution — single shared path for MCP server and FastAPI API.

Every external trade request (MCP tool or dashboard button) funnels through
:func:`execute_paper_trade` so risk rules exist in exactly one place:

  1. Kill switch check (external halt beats everything)
  2. DEMO_MODE enforcement: config.is_demo must be true AND the resolved
     account must be a Deriv DEMO account (``DOT…`` prefix) — a mislabeled
     YAML (is_demo=true pointing at the real ROT account) is refused.
  3. Daily loss circuit breaker: 5% computed from TODAY's realized PnL
     (trades.jsonl filtered by date) plus today's manual-trade exposure
     (manual_trades.jsonl) — lifetime ``paper_state.pnl`` is NOT used
     (review 2026-12-14 findings #3/#4).
  4. Stake cap: 2% of live balance, re-validated against the proposal's
     ask_price before buy (finding #12).
  5. proposal → buy on the demo account; each placed trade is appended to
     the shared manual_trades ledger so external trades count against the
     daily cap (finding #4).

Failure contract: raises :class:`TradeRefused` (safe, pre-trade) or
:class:`DerivAPIError` (broker-side). Never executes on real accounts.

Known limitation (finding #14): preflight+buy across API and MCP processes is
not serialized — two concurrent external trades could each pass preflight and
exceed the aggregate cap. Paper-only demo impact; a single-executor process or
file lock is the follow-up.
"""
from __future__ import annotations

import contextlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from src.connection.deriv_client import DerivClient, DerivConfig, DerivAPIError
from src.trading.kill_switch import is_killed

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
# Rutas resueltas POR LLAMADA (no al import) — ``scripts/paper_session.py``
# fija las variables de entorno después de que el módulo ya fue importado.
# Resolverlas al import hacía que el aislamiento por sesión fuera ficticio:
# todas las sesiones leían/escribieran el ledger global.
_DEFAULT_PAPER_STATE_FILE = PROJECT_ROOT / "realtime" / "paper_state.json"
_DEFAULT_TRADES_FILE = PROJECT_ROOT / "realtime" / "trades.jsonl"
_DEFAULT_MANUAL_TRADES_FILE = PROJECT_ROOT / "realtime" / "manual_trades.jsonl"

# Constantes de módulo — maintained por compatibilidad con los tests que las
# monkeypatchean (tests/test_deriv_mcp_and_live.py). La resolución real la
# hacen las funciones de abajo, que priorizan la variable de entorno para que
# el aislamiento por sesión no dependa del orden de import.
PAPER_STATE_FILE = Path(os.environ.get("REALTIME_STATE_FILE", _DEFAULT_PAPER_STATE_FILE))
TRADES_FILE = Path(os.environ.get("TRADES_FILE", _DEFAULT_TRADES_FILE))
MANUAL_TRADES_FILE = Path(os.environ.get("MANUAL_TRADES_FILE", _DEFAULT_MANUAL_TRADES_FILE))


def _resolve(env_name: str, module_const: Path, default: Path) -> Path:
    """Resuelve una ruta: env var → constante de módulo (tests) → default."""
    env = os.environ.get(env_name)
    if env:
        return Path(env)
    if module_const != default:
        return module_const
    return default


def paper_state_file() -> Path:
    return _resolve("REALTIME_STATE_FILE", PAPER_STATE_FILE, _DEFAULT_PAPER_STATE_FILE)


def trades_file() -> Path:
    return _resolve("TRADES_FILE", TRADES_FILE, _DEFAULT_TRADES_FILE)


def manual_trades_file() -> Path:
    return _resolve("MANUAL_TRADES_FILE", MANUAL_TRADES_FILE, _DEFAULT_MANUAL_TRADES_FILE)

MAX_STAKE_PCT = 0.02          # 2% of balance per trade (hard cap)
DAILY_LOSS_LIMIT_PCT = 0.05   # 5% daily loss circuit breaker
REFERENCE_CAPITAL = 10000.0   # fallback base when live balance is unavailable
DEMO_ACCOUNT_PREFIX = "DOT"   # Deriv demo accounts start with DOT


class TradeRefused(Exception):
    """Pre-trade risk refusal — raised before any broker contact."""


def _extract_balance(resp: dict) -> float:
    """Extract the numeric balance from a `balance` WS response.

    The NEW Deriv API nests the payload: {"balance": {"balance": 9985.65,
    "currency": "USD", ...}} — the old API returned a flat number. Accept
    both shapes (same nesting pattern as history.prices, commit ea960de).
    """
    raw = resp.get("balance", resp.get("balance_value", 0))
    if isinstance(raw, dict):
        raw = raw.get("balance", raw.get("balance_value", 0))
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _today_realized_pnl() -> float:
    """Sum realized PnL of TODAY (UTC) from the paper runner's trades.jsonl.

    Fail-safe (finding #11): an unreadable/corrupt ledger raises TradeRefused
    instead of silently disabling the breaker (fail-open).
    """
    ledger = trades_file()
    if not ledger.exists():
        return 0.0
    today = _today_utc()
    total = 0.0
    try:
        with open(ledger, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    trade = json.loads(line)
                except json.JSONDecodeError:
                    raise TradeRefused("trades.jsonl corrupto — breaker no verificable.")
                ts = str(trade.get("timestamp", ""))
                if ts.startswith(today):
                    total += float(trade.get("pnl", 0.0))
    except OSError as e:
        raise TradeRefused(f"trades.jsonl ilegible ({e}) — breaker no verificable.") from e
    return total


def _today_manual_stake() -> float:
    """Sum stakes placed TODAY via the external (API/MCP) path."""
    ledger = manual_trades_file()
    if not ledger.exists():
        return 0.0
    today = _today_utc()
    total = 0.0
    try:
        with open(ledger, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue  # ledger is advisory; corrupt lines don't block
                if str(record.get("ts", "")).startswith(today):
                    total += float(record.get("stake", 0.0))
    except OSError:
        return 0.0
    return total


def _daily_loss_used() -> float:
    """Today's realized PnL from trades.jsonl (never lifetime paper_state)."""
    return _today_realized_pnl()


def preflight_checks(stake: float) -> dict:
    """Run all pre-trade checks. Returns context dict or raises TradeRefused."""
    killed = is_killed()
    if killed.get("active"):
        raise TradeRefused(f"Kill switch activo: {killed.get('reason')}")

    try:
        config = DerivConfig.from_yaml(str(PROJECT_ROOT / "config" / "deriv.yaml"))
    except Exception as e:
        raise TradeRefused(
            f"Token Deriv no disponible ({e}). Configura .env según .env.template."
        ) from e

    if not config.is_demo:
        raise TradeRefused(
            "DEMO_MODE=false — la ejecución live requiere aprobación explícita "
            "del operador. Rechazado por política de seguridad."
        )

    # Belt-and-suspenders (finding #2): the account the OTP is requested for
    # must actually be a DEMO account, not just is_demo=true in YAML.
    if not config.account_id.startswith(DEMO_ACCOUNT_PREFIX):
        raise TradeRefused(
            f"Cuenta activa {config.account_id} no es demo ({DEMO_ACCOUNT_PREFIX}…). "
            "Rechazado por política de seguridad."
        )

    if stake <= 0:
        raise TradeRefused("Stake debe ser positivo.")

    daily_pnl = _daily_loss_used()
    loss_limit = -(REFERENCE_CAPITAL * DAILY_LOSS_LIMIT_PCT)
    if daily_pnl <= loss_limit:
        raise TradeRefused(
            f"Circuit breaker diario: PnL de hoy {daily_pnl:.2f} ≤ límite {loss_limit:.2f}. "
            "Trading detenido hasta mañana."
        )

    # Exposure breaker (finding #4): external trades placed today consume the
    # same daily risk budget — sum of manual stakes may not exceed the 5% cap.
    manual_stake = _today_manual_stake()
    if manual_stake + stake > REFERENCE_CAPITAL * DAILY_LOSS_LIMIT_PCT:
        raise TradeRefused(
            f"Exposición manual de hoy ({manual_stake:.2f} + {stake:.2f}) excede el "
            f"límite diario {REFERENCE_CAPITAL * DAILY_LOSS_LIMIT_PCT:.2f}."
        )

    return {"config": config, "daily_pnl": daily_pnl}


def _append_manual_trade(record: dict) -> None:
    """Append one placed external trade to the shared exposure ledger."""
    ledger = manual_trades_file()
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


async def execute_paper_trade(
    symbol: str,
    contract_type: str,
    stake: float,
    duration: int,
    duration_unit: str = "s",
) -> dict:
    """Execute one paper (demo) trade. Returns the broker response payload."""
    if contract_type not in ("CALL", "PUT"):
        raise TradeRefused(f"contract_type inválido: {contract_type} (CALL|PUT)")

    context = preflight_checks(stake)
    config: DerivConfig = context["config"]

    client = DerivClient(config)
    try:
        await client.connect()
        try:
            balance_resp = await client.balance()
            balance = _extract_balance(balance_resp)
            stake_cap = balance * MAX_STAKE_PCT if balance > 0 else REFERENCE_CAPITAL * MAX_STAKE_PCT
            if stake > stake_cap:
                raise TradeRefused(
                    f"Stake {stake:.2f} excede el {MAX_STAKE_PCT:.0%} del balance "
                    f"({stake_cap:.2f} max)."
                )

            # Daily limit calibrated on the LIVE balance (finding #13)
            today_pnl = _today_realized_pnl()
            if balance > 0 and today_pnl <= -(balance * DAILY_LOSS_LIMIT_PCT):
                raise TradeRefused(
                    f"Circuit breaker diario (balance vivo): PnL de hoy {today_pnl:.2f} "
                    f"≤ límite {-(balance * DAILY_LOSS_LIMIT_PCT):.2f}. "
                    "Trading detenido hasta mañana."
                )

            proposal = await client.proposal({
                "amount": stake,
                "basis": "stake",
                "contract_type": contract_type,
                "currency": "USD",
                "duration": duration,
                "duration_unit": duration_unit,
                # NEW Deriv API: proposal valida `underlying_symbol` (no `symbol`)
                # — verificado en vivo 2026-12-14 (id real, payout 1.89/1.0)
                "underlying_symbol": symbol,
            })
            prop = proposal.get("proposal", {})

            # Validate proposal before committing (finding #12)
            proposal_id = prop.get("id")
            if not proposal_id:
                raise TradeRefused("Proposal sin id — operación abortada.")
            ask_price = float(prop.get("ask_price", stake))
            if ask_price > stake_cap:
                raise TradeRefused(
                    f"ask_price {ask_price:.2f} excede el cap {stake_cap:.2f} — abortado."
                )

            buy = await client.buy(proposal_id, ask_price)
        finally:
            # disconnect() must never mask the original exception (finding #15)
            with contextlib.suppress(Exception):
                await client.disconnect()
    except TradeRefused:
        raise
    except DerivAPIError:
        raise
    except Exception as e:
        raise DerivAPIError(f"Error de ejecución paper: {e}") from e

    result = {
        "trade": "placed",
        "demo": True,
        "contract_id": buy.get("buy", {}).get("contract_id"),
        "buy_price": buy.get("buy", {}).get("buy_price"),
        "payout": prop.get("payout"),
        "longcode": prop.get("longcode"),
        "symbol": symbol,
        "contract_type": contract_type,
        "stake": stake,
        "duration": duration,
        "duration_unit": duration_unit,
        "balance_before": balance,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    # Shared exposure ledger so API/MCP trades count against the daily cap
    try:
        _append_manual_trade({
            "ts": result["ts"],
            "symbol": symbol,
            "contract_type": contract_type,
            "stake": stake,
            "contract_id": result["contract_id"],
        })
    except OSError:
        pass  # ledger best-effort; the trade already passed kill-switch/cap gates
    return result
