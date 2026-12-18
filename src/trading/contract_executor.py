"""ContractExecutor — ejecución REAL de contratos en la cuenta demo de Deriv.

Ejecuta la señal como un contrato binario real (proposal → buy) y rastrea el
settlement real vía ``profit_table``: el PnL registrado es el del broker, no
una simulación local. Esta es la semántica que alimenta las estadísticas del
motor (payout real 1.89/1.0 ⇒ break-even win-rate ≈ 52.9%).

Dos familias de contrato, resueltas por :mod:`src.trading.contract_types`:

* **Binary** (R_\\*, 1HZ\\*V, JD\\*, stpRNG\\*): ``CALL``/``PUT`` con duración
  fija. Liquida solo al vencimiento → el settlement se lee de ``profit_table``.

* **Multiplier** (RB\\*, BOOM\\*, CRASH\\*): ``MULTUP``/``MULTDOWN`` con
  ``limit_order`` (take_profit / stop_loss gestionados por el broker) porque
  estos contratos NO aceptan duración y no expiran solos. El PnL es
  porcentual sobre el stake y se materializa al cierre, también visible en
  ``profit_table`` con ``payout = 0``.

Uso:
    ex = ContractExecutor()
    receipt = await ex.place(client, "R_100", "LONG", stake=1.0, duration_s=60)
    result  = await ex.wait_settlement(client, receipt["contract_id"], duration_s=60)
    # result = {"won": True, "pnl": 0.89, "buy_price": 1.0, "sell_price": 1.89, ...}
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from src.connection.deriv_client import DerivClient, DerivAPIError
from src.trading.contract_types import (
    EXPIRY_BINARY,
    EXPIRY_MULTIPLIER,
    ContractSpec,
    resolve_spec,
)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_DEFAULT_CONTRACTS_LEDGER = PROJECT_ROOT / "realtime" / "contracts.jsonl"

# Constante de módulo — se mantiene por compatibilidad con los tests que la
# monkeypatchean. La resolución real ocurre en ``ContractExecutor.__init__``.
CONTRACTS_LEDGER = Path(os.environ.get("CONTRACTS_LEDGER", _DEFAULT_CONTRACTS_LEDGER))

SETTLEMENT_POLL_INTERVAL_S = 5.0


class ContractExecutionError(Exception):
    """Fallo de ejecución de contrato (post-preflight, lado broker/protocolo)."""


class ContractExecutor:
    """Coloca contratos reales en demo y rastrea su settlement."""

    def __init__(self, ledger_path: Path | None = None):
        """``ledger_path`` explícito gana; si no, se resuelve CONTRACTS_LEDGER
        en cada instanciación (no al import) para que el aislamiento por
        sesión sea real."""
        if ledger_path is not None:
            self.ledger_path = Path(ledger_path)
        else:
            env = os.environ.get("CONTRACTS_LEDGER")
            if env:
                self.ledger_path = Path(env)
            elif CONTRACTS_LEDGER != _DEFAULT_CONTRACTS_LEDGER:
                self.ledger_path = CONTRACTS_LEDGER
            else:
                self.ledger_path = _DEFAULT_CONTRACTS_LEDGER

    # ------------------------------------------------------------------ #
    #  Placement
    # ------------------------------------------------------------------ #

    async def place(
        self,
        client: DerivClient,
        symbol: str,
        direction: str,
        stake: float,
        duration_s: int = 60,
        strategy_ref: str | None = None,
        take_profit_amount: float | None = None,
        stop_loss_amount: float | None = None,
    ) -> dict:
        """Coloca el contrato que corresponde a la familia del símbolo.

        ``direction``: LONG→CALL/MULTUP, SHORT→PUT/MULTDOWN.

        Para familias multiplier, ``take_profit_amount`` / ``stop_loss_amount``
        son montos en USD que el broker usa como ``limit_order``; si no se
        pasan, se calculan desde la varianza de precio implícita en la señal.
        """
        spec = resolve_spec(symbol)
        contract_type = spec.contract_type_for(direction)

        request: dict = {
            "amount": stake,
            "basis": "stake",
            "contract_type": contract_type,
            "currency": "USD",
            "underlying_symbol": symbol,  # API nueva: solo underlying_symbol
        }

        if spec.expiry_kind == EXPIRY_BINARY:
            request["duration"] = max(spec.min_duration_s, min(duration_s, spec.max_duration_s))
            request["duration_unit"] = "s"
        else:
            request["multiplier"] = spec.multiplier
            tp, sl = spec.clamp_order_amounts(
                stake,
                take_profit_amount if take_profit_amount is not None else stake * 0.25,
                stop_loss_amount if stop_loss_amount is not None else stake * 0.25,
            )
            request["limit_order"] = {"take_profit": tp, "stop_loss": sl}
            logger.info(
                "Multiplier %s %s stake=%.2f multiplier=%s limit_order(TP=%.2f, SL=%.2f)",
                contract_type, symbol, stake, spec.multiplier, tp, sl,
            )

        proposal = await client.proposal(request)
        prop = proposal.get("proposal", {})
        proposal_id = prop.get("id")
        if not proposal_id:
            raise ContractExecutionError("Proposal sin id")

        buy = await client.buy(proposal_id, float(prop.get("ask_price", stake)))
        buy_payload = buy.get("buy", {})

        receipt = {
            "contract_id": buy_payload.get("contract_id"),
            "symbol": symbol,
            "contract_type": contract_type,
            "family": spec.family,
            "expiry_kind": spec.expiry_kind,
            "multiplier": spec.multiplier,
            "stake": stake,
            "duration_s": duration_s,
            "buy_price": buy_payload.get("buy_price"),
            "payout": prop.get("payout"),
            "longcode": prop.get("longcode"),
            "limit_order": prop.get("limit_order"),
            "purchase_ts": datetime.now(timezone.utc).isoformat(),
            "strategy_ref": strategy_ref,
        }
        self._append_ledger(receipt)
        return receipt

    # ------------------------------------------------------------------ #
    #  Settlement
    # ------------------------------------------------------------------ #

    async def wait_settlement(
        self,
        client: DerivClient,
        contract_id: int | str,
        duration_s: int = 60,
        timeout_s: float = 180.0,
        expiry_kind: str = EXPIRY_BINARY,
    ) -> dict:
        """Espera el cierre y extrae el PnL REAL desde ``profit_table``.

        Para contratos binarios el cierre ocurre al vencimiento. Para
        multiplier, el cierre ocurre cuando el broker alcanza el TP/SL del
        ``limit_order`` — puede tardar más, por eso el timeout por defecto es
        mayor.
        """
        is_multiplier = expiry_kind == EXPIRY_MULTIPLIER
        # El timeout debe cubrir el vencimiento del contrato: un binario de
        # 900s necesita >900s de espera, no los 180s por defecto (antes
        # expiraba el deadline antes de que el broker liquidara y el trade
        # quedaba como PENDING con pnl=None).
        default_timeout = 1800.0 if is_multiplier else float(duration_s) + 300.0
        timeout_s = max(timeout_s, default_timeout)

        # Espera base hasta el vencimiento + margen de settlement del broker
        wait_time = max(0.0, min(duration_s + 5.0, timeout_s))
        logger.info(
            "Contract %s: waiting %.1fs for settlement (duration=%ds, kind=%s)",
            contract_id, wait_time, duration_s, expiry_kind,
        )
        await asyncio.sleep(wait_time)

        deadline = asyncio.get_event_loop().time() + max(
            0.0, timeout_s - (duration_s + 5.0)
        )
        poll_count = 0
        while True:
            poll_count += 1
            try:
                resp = await client.profit_table(limit=25)
                logger.debug("Contract %s: profit_table poll #%d, transactions=%d", contract_id, poll_count, len(resp.get("profit_table", {}).get("transactions", [])))
                tx = self._find_transaction(resp, contract_id)
            except DerivAPIError as e:
                logger.warning("Contract %s: profit_table failed: %s", contract_id, e)
                tx = None
            except (RuntimeError, ConnectionError, OSError) as e:
                # El WebSocket se cayó durante la espera del settlement (el
                # OTP de Deriv dura 120s y una sesión con contrato abierto
                # puede sobreviverlo). Se reconecta y se reintenta.
                logger.warning(
                    "Contract %s: WS caído durante settlement (%s) — reconectando",
                    contract_id, e,
                )
                try:
                    await client.reconnect(max_attempts=3)
                except Exception as re_exc:
                    logger.warning("Contract %s: reconexión falló: %s", contract_id, re_exc)
                tx = None

            if tx is not None:
                logger.info("Contract %s: FOUND in profit_table: %s", contract_id, tx)
                result = {
                    "contract_id": contract_id,
                    "won": float(tx["sell_price"]) > float(tx["buy_price"]),
                    "pnl": round(float(tx["sell_price"]) - float(tx["buy_price"]), 2),
                    "buy_price": float(tx["buy_price"]),
                    "sell_price": float(tx["sell_price"]),
                    "settled_ts": datetime.now(timezone.utc).isoformat(),
                }
                self._mark_settled(contract_id, result)
                logger.info("Contract %s: SETTLED won=%s pnl=%.2f", contract_id, result["won"], result["pnl"])
                return result

            if asyncio.get_event_loop().time() >= deadline:
                logger.warning("Contract %s: Settlement TIMEOUT after %d polls", contract_id, poll_count)
                return {"contract_id": contract_id, "won": None, "pnl": None, "pending": True}

            await asyncio.sleep(SETTLEMENT_POLL_INTERVAL_S)

    # ------------------------------------------------------------------ #
    #  Ledger
    # ------------------------------------------------------------------ #

    def _find_transaction(self, resp: dict, contract_id: int | str) -> dict | None:
        target = str(contract_id)
        for tx in resp.get("profit_table", {}).get("transactions", []):
            if str(tx.get("contract_id")) == target:
                return tx
        return None

    def _append_ledger(self, receipt: dict) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(receipt) + "\n")

    def _mark_settled(self, contract_id: int | str, result: dict) -> None:
        """Anota el settlement en el ledger (append-only con ref de settled)."""
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"settled": True, **result}) + "\n")


__all__ = [
    "ContractExecutionError",
    "ContractExecutor",
    "ContractSpec",
    "EXPIRY_BINARY",
    "EXPIRY_MULTIPLIER",
]
