#!/usr/bin/env python
"""Launcher para Strategy Orchestrator (host-agnostic)."""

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


def main() -> int:
    parser = argparse.ArgumentParser(description="Strategy Orchestrator — multi-estrategia paper trading")
    parser.add_argument("--config", default="config/orchestrator.yaml", help="Archivo de configuración YAML")
    parser.add_argument("--log-level", default="INFO", help="Nivel de logging")
    parser.add_argument("--mode", choices=["run", "evaluate", "dashboard"], default="run",
                        help="Modo: run (operar), evaluate (backtest), dashboard (ver métricas)")
    parser.add_argument("--hours", type=int, default=24, help="Horas para evaluate")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    if args.mode == "run":
        from src.trading.orchestrator import run_orchestrator
        config_path = PROJECT_ROOT / args.config
        asyncio.run(run_orchestrator(config_path))
        return 0
    elif args.mode == "evaluate":
        print(f"Evaluate mode: analyzing last {args.hours}h (not implemented yet)")
        return 0
    elif args.mode == "dashboard":
        print("Dashboard mode: showing live metrics (not implemented yet)")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())