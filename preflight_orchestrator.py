"""Verificación previa al arranque: la config del orquestador carga bien y
todos los símbolos existen en la API."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.connection.deriv_client import DerivClient, DerivConfig  # noqa: E402
from src.trading.contract_types import resolve_spec  # noqa: E402
from src.trading.orchestrator import load_config  # noqa: E402


async def main() -> int:
    cfg = load_config()
    print(f"estrategias: {len(cfg.strategies)}")
    print(f"rebalance cada: {cfg.rebalance_interval_min} min")
    print(f"regime monitor: {cfg.regime.get('monitor_symbols')}")
    print()

    client = DerivClient(DerivConfig.from_yaml())
    await client.connect_public()
    try:
        active = await client.active_symbols()
        raw = active.get("active_symbols", [])
        names = {
            s.get("underlying_symbol") for s in raw if isinstance(s, dict)
        } | {s for s in raw if isinstance(s, str)}
        print(f"símbolos activos: {len(raw)}")
        print()
        ok = True
        for s in cfg.strategies:
            spec = resolve_spec(s.symbol)
            exists = s.symbol in names
            ok = ok and exists
            print(
                f"  {s.id:22} {s.symbol:10} {s.strategy:20} "
                f"thr={s.score_threshold:<5} mode={s.execution_mode:9} "
                f"family={spec.family:11} expiry={spec.expiry_kind:16} "
                f"symbol_ok={exists}"
            )
        print()
        print("TODOS LOS SIMBOLOS EXISTEN" if ok else "FALTA ALGUN SIMBOLO")
        return 0 if ok else 1
    finally:
        await client.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
