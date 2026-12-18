#!/usr/bin/env python3
"""Strategy Ranking Sweep — walk-forward validation across all strategies × symbols.

Usage:
    python scripts/strategy_ranking.py [--symbols R_100,RB100] [--granularity 60]
    [--train-ratio 0.7] [--min-candles 2000] [--output reports/strategy_ranking.json]

Descarga datos si faltan (vía MCP deriv_get_candles save_to_cache=True), ejecuta
walk-forward BacktestEngine para cada (strategy, symbol) y produce ranking JSON
ordenado por score compuesto (expectancy × confidence + profit_factor bonus).

El output incluye:
  - ranking: lista de dicts por (strategy, symbol) ordenados por score
  - detalle por (strategy, symbol): n_trades, win_rate, pf, expectancy, sharpe,
    max_dd, edge_vs_breakeven, etc.
  - metadata: fecha, granularity, train_ratio, payout assumptions
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# Asegurar imports del proyecto
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd
from src.backtest.engine import BacktestEngine
from src.risk.manager import RiskConfig
from src.trading.strategy_factory import create_strategy, list_strategies
from src.data.store import CandleStore

PAYOUT_ODDS = 1.89
BREAK_EVEN_WR = 1.0 / (1.0 + 0.89)

SYMBOLS_DEFAULT = [
    "R_10", "R_25", "R_50", "R_75", "R_100",
    "RB100", "BOOM1000", "CRASH1000", "STEPT10",
]


async def _ensure_cache(symbol: str, granularity: int, min_candles: int = 5000) -> None:
    """Descarga y cachea velas si el store tiene menos de min_candles.

    Usa el store local; si no hay suficientes, descarga vía cliente público.
    """
    from src.data.store import CandleStore
    from src.connection.deriv_client import DerivClient, DerivConfig
    store = CandleStore("data")
    existing = store.load(symbol, granularity)
    if len(existing) >= min_candles:
        return
    print(f"[{symbol}@{granularity}s] Cache insuficiente ({len(existing)}). Descargando {min_candles} velas...")

    # Cliente público mínimo
    from src.connection.deriv_client import DerivClient, DerivConfig
    cfg = DerivConfig(
        api_base_url="https://api.derivws.com",
        app_id="", api_token="", demo_account="", real_account="",
        is_demo=True, otp_lifetime=120,
        ws_demo_path="/trading/v1/options/ws/demo",
        ws_real_path="/trading/v1/options/ws/real",
        ws_public_path="/trading/v1/options/ws/public",
        otp_path="/trading/v1/options/accounts",
    )
    client = DerivClient(cfg)
    try:
        await client.connect_public()
        resp = await client.ticks_history(
            symbol=symbol, count=min_candles, style="candles", granularity=granularity
        )
        await client.disconnect()
        candles = resp.get("candles", [])
        if not candles:
            print(f"  [WARN] Sin velas recibidas para {symbol}")
            return
        df = pd.DataFrame(candles)
        df["epoch"] = pd.to_numeric(df["epoch"])
        df["datetime"] = pd.to_datetime(df["epoch"], unit="s")
        # Store append (dedupe + atomic)
        from src.data.store import CandleStore
        store = CandleStore("data")
        store.append(symbol, granularity, df)
        print(f"  [OK] {len(df)} velas cacheadas para {symbol}")
    except Exception as e:
        print(f"  [ERROR] Descargando {symbol}: {e}")


def _score(block: dict) -> tuple[float, int]:
    """Score compuesto: expectancy * confidence + pf_bonus.

    confidence = min(n_settled, 50) / 50 (más trades = más confianza)
    pf_bonus = min(profit_factor, 5.0) * 0.1 * confidence
    """
    if block["n_settled"] == 0 or block["expectancy"] is None:
        return (-1e9, 0)
    confidence = min(block["n_settled"], 50) / 50.0
    pf = block["profit_factor"]
    pf_score = (min(pf, 5.0) if pf is not None else 0.0) * 0.1 * confidence
    return (block["expectancy"] * confidence + pf_score, block["n_settled"])


def main():
    parser = argparse.ArgumentParser(description="Strategy Ranking Sweep")
    parser.add_argument("--symbols", default=",".join(SYMBOLS_DEFAULT),
                        help="Símbolos separados por coma")
    parser.add_argument("--granularity", type=int, default=60,
                        help="Granularidad en segundos (60, 300, 3600)")
    parser.add_argument("--train-ratio", type=float, default=0.7,
                        help="Split walk-forward train/test")
    parser.add_argument("--min-candles", type=int, default=2000,
                        help="Mínimo velas en cache para backtest válido")
    parser.add_argument("--output", default="reports/strategy_ranking.json",
                        help="Archivo JSON de salida")
    parser.add_argument("--strategies", default="",
                        help="Subconjunto de estrategias (coma-sep); vacío=todas")
    args = parser.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    strategies = [s.strip() for s in args.strategies.split(",") if s.strip()]
    if not strategies:
        strategies = list_strategies()

    print(f"=== Strategy Ranking Sweep ===")
    print(f"Symbols: {symbols}")
    print(f"Strategies: {strategies}")
    print(f"Granularity: {args.granularity}s, Train ratio: {args.train_ratio}")

    # 1) Asegurar cache
    for sym in symbols:
        asyncio.run(_ensure_cache(sym, args.granularity))

    # 2) Walk-forward backtest por (strategy, symbol)
    store = CandleStore("data")
    results = []

    for sym in symbols:
        df = store.load(sym, args.granularity)
        if len(df) < args.min_candles:
            print(f"[{sym}] Datos insuficientes ({len(df)} < {args.min_candles}) — omitido")
            continue

        for strat in strategies:
            try:
                engine = BacktestEngine(
                    strategy=create_strategy(strat, symbol=sym),
                    risk_config=RiskConfig(),
                    spread_pips=0.3,
                    slippage_pips=0.15,
                    use_dynamic_kelly=True,
                    use_circuit_breaker=True,
                    candle_granularity_s=args.granularity,
                )
                # Walk-forward split
                split_idx = int(len(df) * args.train_ratio)
                train_df = df.iloc[:split_idx].reset_index(drop=True)
                test_df = df.iloc[split_idx:].reset_index(drop=True)

                if len(train_df) < 100 or len(test_df) < 100:
                    print(f"  [{sym}/{strat}] Split insuficiente — omitido")
                    continue

                # Entrenar en train (engine.run usa candles dadas; no hay "entrenamiento" explícito)
                # El backtest corre sobre test_df
                result = engine.run(test_df, initial_capital=10000.0)

                block = {
                    "strategy": strat,
                    "symbol": sym,
                    "granularity": args.granularity,
                    "train_candles": len(train_df),
                    "test_candles": len(test_df),
                    "total_trades": result.total_trades,
                    "win_rate": result.win_rate,
                    "total_pnl": result.total_pnl,
                    "sharpe_ratio": result.sharpe_ratio,
                    "max_drawdown": result.max_drawdown,
                    "profit_factor": result.profit_factor,
                    "expectancy": result.expectancy,
                    "gate_passed": result.gate_passed,
                    "gate_failures": result.gate_failures,
                }
                results.append(block)
                print(f"  [{sym}/{strat}] OK: n={result.total_trades}, WR={result.win_rate:.2%}, "
                      f"PF={result.profit_factor:.2f}, Exp={result.expectancy:.4f}")
            except Exception as e:
                print(f"  [{sym}/{strat}] ERROR: {e}")

    # Ranking
    for b in results:
        n_settled = b["total_trades"]
        b["n_settled"] = n_settled
        wr = b["win_rate"]
        b["edge_vs_breakeven"] = round(
            (wr if wr is not None else 0) - (1.0 / (1.0 + 0.89)), 4
        )

    results.sort(key=_score, reverse=True)

    output = {
        "generated_ts": datetime.now(timezone.utc).isoformat(),
        "payout_odds": 1.89,
        "break_even_winrate": 1.0 / (1.0 + 0.89),
        "granularity": args.granularity,
        "train_ratio": args.train_ratio,
        "total_evaluated": len(results),
        "ranking": results,
    }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(output, indent=2))
    print(f"\n=== Ranking guardado en {out_path} ===")
    print(f"Top 5:")
    for i, b in enumerate(results[:5]):
        print(f"  {i+1}. {b['strategy']} @ {b['symbol']}: "
              f"Exp={b['expectancy']:.4f}, WR={b['win_rate']:.2%}, "
              f"PF={b['profit_factor']:.2f}, n={b['total_trades']}")


if __name__ == "__main__":
    import json
    from datetime import timezone
    main()
