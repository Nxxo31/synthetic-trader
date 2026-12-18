"""Launcher de sesión paper trading (host-agnostic).

Envuelve ``run_paper_trading`` con logging visible en consola para poder
supervisar la sesión desde cualquier proceso (terminal, agente, systemd).

Usage:
    python scripts/paper_session.py --symbol R_100 --max-trades 30
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _setup_state_dir(state_dir: Path) -> None:
    """Configura variables de entorno para aislar archivos de estado."""
    state_dir.mkdir(parents=True, exist_ok=True)
    os.environ["PAPER_STATE_DIR"] = str(state_dir)
    # Archivos que usa paper_runner / kill_switch / contract_executor
    os.environ["REALTIME_STATE_FILE"] = str(state_dir / "paper_state.json")
    os.environ["EQUITY_FILE"] = str(state_dir / "equity.jsonl")
    os.environ["TRADES_FILE"] = str(state_dir / "trades.jsonl")
    os.environ["CONTRACTS_LEDGER"] = str(state_dir / "contracts.jsonl")
    os.environ["KILL_FLAG_FILE"] = str(state_dir / "kill_switch.json")
    os.environ["MANUAL_TRADES_FILE"] = str(state_dir / "manual_trades.jsonl")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sesión paper trading deriv")
    parser.add_argument("--symbol", default="R_100")
    parser.add_argument("--max-trades", type=int, default=30)
    parser.add_argument("--strategy", default="auto",
                        help="Clave del factory o 'auto' (resuelve por familia)")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--state-dir", default=None,
                        help="Directorio aislado para archivos de estado (default: realtime_<symbol>_<strategy>)")
    parser.add_argument("--execution-mode", default="contract",
                        choices=["contract", "simulated"],
                        help="Modo ejecución: contract (real) o simulated (local TP/SL)")
    parser.add_argument("--score-threshold", type=float, default=None,
                        help="Umbral de score (si se omite, usa el de la estrategia)")
    args = parser.parse_args()

    if args.state_dir is None:
        args.state_dir = f"realtime_{args.symbol}_{args.strategy}"
    state_dir = PROJECT_ROOT / args.state_dir
    _setup_state_dir(state_dir)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    from src.trading.paper_runner import run_paper_trading

    try:
        asyncio.run(run_paper_trading(
            symbol=args.symbol,
            max_trades=args.max_trades,
            strategy_name=args.strategy,
            execution_mode=args.execution_mode,
            score_threshold=args.score_threshold,
        ))
        return 0
    except KeyboardInterrupt:
        logging.getLogger("paper_session").info("Interrumpido — shutdown limpio")
        return 0
    except Exception:
        logging.getLogger("paper_session").exception("Sesión paper terminó con error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
