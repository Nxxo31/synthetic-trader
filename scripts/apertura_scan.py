"""Apertura scan — Deriv demo paper signals (cron, pre-aprobado, DEMO ONLY).

Corre las 5 estrategias registradas en modo paper contra sus símbolos
canónicos durante una ventana corta por símbolo, deja que el motor paper
registre trades en ``realtime/trades.jsonl`` y produce un resumen diario
(scores, señales, trades, P&L, drawdown) en ``reports/apertura/<fecha>.json``.

Reglas duras (memo #183):
  - ABORTA si el entorno no es demo (DERIV_DEMO_MODE != true o
    deriv.is_demo = False en config).
  - Solo paper. Jamás toca la cuenta real ni ALLOW_LIVE.
  - Circuit breaker: si el drawdown diario > 3% no abre nuevas ventanas
    de trading; > 5% halt completo.

Usage:
    .venv/Scripts/python.exe scripts/apertura_scan.py
    .venv/Scripts/python.exe scripts/apertura_scan.py --window 90
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.connection.deriv_client import DerivClient, DerivConfig  # noqa: E402
from src.trading.paper_runner import PaperTradingEngine, TRADES_FILE  # noqa: E402

logger = logging.getLogger("apertura_scan")

# Ventana de escucha por símbolo (segundos de ticks live tras el warmup)
DEFAULT_WINDOW = 120
# Warmup histórico que ya usa el engine (500 candles de 1m)

# (strategy_key, symbol) — mapeo canónico según _auto_resolve_strategy y
# tests del proyecto (stpRNG = Step Index 100).
SCAN_TARGETS = [
    ("breakout", "RB100"),
    ("volatility", "R_100"),
    ("confluence", "RB100"),
    ("step_index", "stpRNG"),
    ("drift_boom_crash", "BOOM1000"),
]

CB_WARN_DRAWDOWN = 0.03  # >3%: no abrir nuevas ventanas
CB_HALT_DRAWDOWN = 0.05  # >5%: halt completo + alerta


def _check_demo(config: DerivConfig) -> None:
    demo_env = os.environ.get("DERIV_DEMO_MODE", "").lower() == "true"
    if not demo_env:
        print("ABORT: DERIV_DEMO_MODE no es 'true' en el entorno.")
        sys.exit(2)
    if not config.is_demo:
        print("ABORT: config.deriv.yaml tiene is_demo=false.")
        sys.exit(2)
    logger.info("Demo mode verificado (%s).", config.account_id)


async def _scan_one(
    client: DerivClient,
    strategy: str,
    symbol: str,
    window: int,
) -> dict:
    engine = PaperTradingEngine(
        symbol=symbol, max_trades=3, strategy_name=strategy,
    )
    result = {
        "strategy": strategy,
        "symbol": symbol,
        "window_seconds": window,
        "status": "ok",
        "trades": [],
        "error": None,
    }
    try:
        await asyncio.wait_for(engine.run(client), timeout=window + 120)
    except asyncio.TimeoutError:
        result["status"] = "window_expired"
        logger.info("[%s/%s] ventana expirada (scan normal).", strategy, symbol)
    except Exception as exc:  # noqa: BLE001
        result["status"] = "error"
        result["error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("[%s/%s] error: %s", strategy, symbol, result["error"])
    result["trades"] = list(getattr(engine, "today_trades", []) or [])
    result["balance"] = getattr(engine, "balance", None)
    return result


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    config = DerivConfig.from_yaml()
    _check_demo(config)

    client = DerivClient(config)
    try:
        await client.connect()
        bal = await client.balance()
        start_balance = float(bal.get("balance", {}).get("balance", 0.0))
        print(f"Cuenta demo conectada. Balance: ${start_balance:,.2f}")
    except Exception as exc:  # noqa: BLE001
        print(f"ABORT: no se pudo conectar a Deriv demo: {exc}")
        return 3

    # Balance diario base (para drawdown): equity al inicio del día
    daily_start = start_balance
    results: list[dict] = []
    halted = False
    try:
        for strategy, symbol in SCAN_TARGETS:
            day_pnl = start_balance - daily_start  # acumulado del scan
            drawdown = max(0.0, -day_pnl / daily_start) if daily_start else 0.0
            if drawdown > CB_HALT_DRAWDOWN:
                print(f"HALT: drawdown diario {drawdown:.2%} > 5%. "
                      "Se detiene el scan completo. ALERTA SOPHIA.")
                halted = True
                break
            if drawdown > CB_WARN_DRAWDOWN:
                print(f"CIRCUIT BREAKER: drawdown diario {drawdown:.2%} > 3%."
                      " No se abren nuevas ventanas de trading.")
                halted = True
                break
            print(f"--- Scan {strategy} @ {symbol} (ventana {args.window}s) ---")
            r = await _scan_one(client, strategy, symbol, args.window + 0)
            results.append(r)
            if r["balance"]:
                start_balance = r["balance"]
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    # Trades nuevos registrados hoy en el trades.jsonl efectivo
    today = datetime.now(timezone.utc).date().isoformat()
    trades_today: list[dict] = []
    trades_path = Path(TRADES_FILE)
    if trades_path.exists():
        for line in trades_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if str(rec.get("timestamp", "")).startswith(today):
                rec.setdefault("mode", "paper")
                trades_today.append(rec)

    n_trades_scanned = sum(len(r["trades"]) for r in results)
    pnl_day = sum(float(t.get("pnl", 0.0)) for t in trades_today)
    wins = sum(1 for t in trades_today if float(t.get("pnl", 0.0)) > 0)
    pnl_scanned = sum(
        float(t.get("pnl", 0.0)) for r in results for t in r["trades"]
    )
    drawdown_day = max(0.0, -pnl_day / daily_start) if daily_start else 0.0

    summary = {
        "kind": "trade_outcome",
        "tag": f"apertura-{today}",
        "mode": "paper",
        "date": today,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "account": "demo",
        "balance_start": daily_start,
        "daily_pnl": pnl_day,
        "daily_pnl_this_scan": pnl_scanned,
        "daily_drawdown": drawdown_day,
        "circuit_breaker_triggered": halted,
        "signals_scanned_windows": len(results),
        "trades_opened_this_scan": n_trades_scanned,
        "trades_today_total": len(trades_today),
        "wins_today": wins,
        "losses_today": len(trades_today) - wins,
        "per_strategy": [
            {
                "strategy": r["strategy"],
                "symbol": r["symbol"],
                "status": r["status"],
                "trades": len(r["trades"]),
                "error": r["error"],
            }
            for r in results
        ],
    }
    out_dir = PROJECT_ROOT / "reports" / "apertura"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"{today}.json"
    out_file.write_text(json.dumps(summary, indent=2, default=str))
    print("\n=== APERTURA SCAN SUMMARY ===")
    print(json.dumps(summary, indent=2, default=str))
    print(f"Resumen persistido en {out_file}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
