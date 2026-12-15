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
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="Sesión paper trading deriv")
    parser.add_argument("--symbol", default="R_100")
    parser.add_argument("--max-trades", type=int, default=30)
    parser.add_argument("--strategy", default="auto",
                        help="Clave del factory o 'auto' (resuelve por familia)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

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
