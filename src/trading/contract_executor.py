"""ContractExecutor — ejecución REAL de contratos en la cuenta demo de Deriv.

Ejecuta la señal como un contrato binario real (proposal → buy) y rastrea el
settlement real vía ``profit_table``: el PnL registrado es el del broker, no
una simulación local. Esta es la semántica que alimenta las estadísticas del
motor (payout real 1.89/1.0 ⇒ break-even win-rate ≈ 52.9%).

Diferencia clave con la simulación local del runner: los contratos binarios
de duración fija NO tienen SL/TP — el outcome es win/lose al vencimiento. El
motor registra ambos datos (outcome binario real + qué habría dado la
simulación SL/TP) para análisis comparativo.

Uso:
    ex = ContractExecutor(config)
    receipt = await ex.place("R_100", "CALL", stake=1.0, duration=60)
    result  = await ex.wait_settlement(receipt["contract_id"], timeout_s=90)
    # result = {"won": True, "pnl": 0.89, "buy_price": 1.0, "sell_price": 1.89, ...}
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from src.connection.deriv_client import DerivClient, DerivConfig, DerivAPIError

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
CONTRACTS_LEDGER = PROJECT_ROOT / "realtime" / "contracts.jsonl"

SETTLEMENT_POLL_INTERVAL_S = 5.0


class ContractExecutionError(Exception):
    """Fallo de ejecución de contrato (post-preflight, lado broker/protocolo)."""


class ContractExecutor:
    """Coloca contratos binarios reales en demo y rastrea su settlement."""

    def __init__(self, ledger_path: Path = CONTRACTS_LEDGER):
        self.ledger_path = Path(ledger_path)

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
    ) -> dict:
        """Coloca CALL/PUT y retorna el receipt con contract_id.

        ``direction``: LONG→CALL, SHORT→PUT (semántica de la señal).
        """
        contract_type = {"LONG": "CALL", "SHORT": "PUT"}.get(str(direction).upper())
        if contract_type is None:
            raise ContractExecutionError(f"Dirección inválida: {direction} (LONG|SHORT)")

        proposal = await client.proposal({
            "amount": stake,
            "basis": "stake",
            "contract_type": contract_type,
            "currency": "USD",
            "duration": duration_s,
            "duration_unit": "s",
            "underlying_symbol": symbol,  # API nueva: solo underlying_symbol
        })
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
            "stake": stake,
            "duration_s": duration_s,
            "buy_price": buy_payload.get("buy_price"),
            "payout": prop.get("payout"),
            "longcode": prop.get("longcode"),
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
    ) -> dict:
        """Espera el vencimiento y extrae el PnL REAL desde ``profit_table``.

        El contrato vence a ``duration_s``; se consulta profit_table en loop
        hasta ver ``sell_time`` para el contract_id (o timeout).
        """
        # Espera base hasta el vencimiento + margen de settlement del broker
        await asyncio.sleep(max(0.0, min(duration_s + 5.0, timeout_s)))

        deadline = asyncio.get_event_loop().time() + max(
            0.0, timeout_s - (duration_s + 5.0)
        )
        while True:
            try:
                resp = await client.profit_table(limit=25)
                tx = self._find_transaction(resp, contract_id)
            except DerivAPIError as e:
                logger.warning("profit_table falló esperando settlement: %s", e)
                tx = None

            if tx is not None:
                result = {
                    "contract_id": contract_id,
                    "won": float(tx["sell_price"]) > float(tx["buy_price"]),
                    "pnl": round(float(tx["sell_price"]) - float(tx["buy_price"]), 2),
                    "buy_price": float(tx["buy_price"]),
                    "sell_price": float(tx["sell_price"]),
                    "settled_ts": datetime.now(timezone.utc).isoformat(),
                }
                self._mark_settled(contract_id, result)
                return result

            if asyncio.get_event_loop().time() >= deadline:
                logger.warning("Settlement timeout para contract %s", contract_id)
                return {"contract_id": contract_id, "won": None, "pnl": None,
                        "pending": True}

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
