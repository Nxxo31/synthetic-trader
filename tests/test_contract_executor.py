"""Tests for ContractExecutor — real contract execution + settlement.

Offline-safe: mocks DerivClient to verify logic without network.
"""
from __future__ import annotations

import asyncio
import json
import pytest
from pathlib import Path

from src.trading.contract_executor import ContractExecutor, ContractExecutionError


class _MockClient:
    """Simula respuestas de DerivClient para proposal/buy/profit_table."""

    def __init__(self, contract_id: int = 12345, payout: float = 1.89):
        self.contract_id = contract_id
        self.payout = payout
        self.settled = False

    async def proposal(self, params: dict):
        return {"proposal": {
            "id": self.contract_id,
            "ask_price": 1.0,
            "payout": self.payout,
            "longcode": "Win payout if ..."
        }}

    async def buy(self, proposal_id: int, price: float):
        return {"buy": {"contract_id": self.contract_id, "buy_price": price}}

    async def profit_table(self, limit: int = 25):
        if not self.settled:
            return {"profit_table": {"transactions": []}}
        return {"profit_table": {"transactions": [{
            "contract_id": self.contract_id,
            "buy_price": 1.0,
            "sell_price": 1.89 if self.won else 0.0,
            "purchase_time": 1000,
            "sell_time": 2000,
        }]}}

    async def settle(self, won: bool = True):
        self.settled = True
        self.won = won


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    return tmp_path / "contracts.jsonl"


def test_executor_place_returns_receipt(ledger):
    ex = ContractExecutor(ledger_path=ledger)
    client = _MockClient()

    async def run():
        receipt = await ex.place(client, "R_100", "LONG", stake=1.0, duration_s=60, strategy_ref="volatility")
        assert receipt["contract_id"] == 12345
        assert receipt["stake"] == 1.0
        assert receipt["strategy_ref"] == "volatility"
        # ledger append
        lines = ledger.read_text().strip().splitlines()
        assert len(lines) == 1
        r = json.loads(lines[0])
        assert r["strategy_ref"] == "volatility"

    asyncio.run(run())


def test_executor_place_invalid_direction(ledger):
    ex = ContractExecutor(ledger_path=ledger)
    client = _MockClient()

    async def run():
        with pytest.raises(Exception):
            await ex.place(client, "R_100", "UP", 1.0, 60)

    asyncio.run(run())


def test_executor_wait_settlement(ledger):
    ex = ContractExecutor(ledger_path=ledger)
    client = _MockClient()

    async def run():
        # Place first
        receipt = await ex.place(client, "R_100", "LONG", 1.0, 60)
        # Mock client auto-settles immediately
        await client.settle(won=True)
        result = await ex.wait_settlement(client, receipt["contract_id"], timeout_s=0.01)
        assert result["won"] is True
        assert result["pnl"] == 0.89
        # ledger mark
        lines = ledger.read_text().strip().splitlines()
        assert len(lines) == 2  # receipt + settled
        settled = json.loads(lines[1])
        assert settled["settled"] is True
        assert settled["won"] is True

    asyncio.run(run())
