"""RollingStats — estadísticas de rendimiento en tiempo real por estrategia.

Fuente de datos: los ledgers append-only de ``realtime/``:
  * ``trades.jsonl``        — trades del runner (simulación local)
  * ``manual_trades.jsonl`` — trades externos (API/MCP), stake al colocar
  * ``contracts.jsonl``     — contratos reales en demo (settlement del broker)

Cada registro se clasifica por (estrategia, símbolo, origen) y se computan
métricas ventana rodante: n, win_rate, avg_win/avg_loss, profit factor,
expectancy, sharpe por-trade, streaks y drawdown de la curva de equity.

Esto alimenta ``/api/stats/strategies`` (ranking live de la app) y es el
insumo de la fase de análisis estadístico: qué estrategias son realmente
efectivas con la semántica de ejecución real (payout binario 1.89/1.0 ⇒
break-even ≈ 52.9%).
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
REALTIME_DIR = PROJECT_ROOT / "realtime"

PAYOUT_ODDS = 1.89  # payout observado R_100 60s: win 0.89 / lose 1.0
BREAK_EVEN_WINRATE = 1.0 / (1.0 + 0.89)


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    records = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # línea corrupta: se ignora (ledger append-only)
    return records


def _load_trades() -> list[dict]:
    """Normaliza los ledgers a registros {strategy, symbol, source, pnl, ts}."""
    out: list[dict] = []

    for t in _read_jsonl(REALTIME_DIR / "trades.jsonl"):
        out.append({
            "strategy": t.get("strategy") or t.get("strategy_name") or "unknown",
            "symbol": t.get("symbol") or "unknown",
            "source": "runner",
            "pnl": float(t.get("pnl", 0.0)),
            "ts": t.get("timestamp") or t.get("ts"),
            "stake": t.get("stake"),
        })

    for t in _read_jsonl(REALTIME_DIR / "manual_trades.jsonl"):
        # Los externos registran el stake al COLOCAR (sin settlement todavía)
        out.append({
            "strategy": t.get("strategy") or "manual",
            "symbol": t.get("symbol") or "unknown",
            "source": "manual",
            "pnl": None,  # pendiente de settlement
            "ts": t.get("ts"),
            "stake": t.get("stake"),
        })

    for c in _read_jsonl(REALTIME_DIR / "contracts.jsonl"):
        if not c.get("settled"):
            continue  # receipt sin settlement aún
        out.append({
            "strategy": c.get("strategy_ref") or "manual",
            "symbol": c.get("symbol") or "unknown",
            "source": "contract",
            "pnl": float(c.get("pnl", 0.0)) if c.get("pnl") is not None else None,
            "ts": c.get("settled_ts") or c.get("purchase_ts"),
            "stake": c.get("stake"),
        })

    return out


def _sharpe(pnls: list[float]) -> float | None:
    if len(pnls) < 2:
        return None
    mean = sum(pnls) / len(pnls)
    var = sum((p - mean) ** 2 for p in pnls) / (len(pnls) - 1)
    std = math.sqrt(var)
    if std == 0:
        return None
    return round(mean / std * math.sqrt(len(pnls)), 3)  # annualized-ish por raíz de n


def _max_drawdown(pnls: list[float]) -> float:
    equity, peak, max_dd = 0.0, 0.0, 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return round(max_dd, 2)


def _metrics_block(records: list[dict]) -> dict:
    """Métricas de un grupo de registros con PnL resuelto."""
    settled = [r for r in records if r["pnl"] is not None]
    pnls = [r["pnl"] for r in settled]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]

    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    streak_now = 0
    for p in reversed(pnls):
        if (p > 0 and pnls[-1] > 0) or (p <= 0 and pnls[-1] <= 0):
            streak_now += 1
        else:
            break

    return {
        "n_trades": len(records),
        "n_settled": len(settled),
        "pending": len(records) - len(settled),
        "win_rate": round(len(wins) / len(pnls), 4) if pnls else None,
        "total_pnl": round(sum(pnls), 2) if pnls else 0.0,
        "avg_win": round(sum(wins) / len(wins), 3) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 3) if losses else None,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else (None if not wins else float("inf")),
        "expectancy": round(sum(pnls) / len(pnls), 4) if pnls else None,
        "sharpe_per_trade": _sharpe(pnls),
        "max_drawdown": _max_drawdown(pnls),
        "current_streak": streak_now if pnls else 0,
        "break_even_winrate": BREAK_EVEN_WINRATE,
        "edge_vs_breakeven": (round(len(wins) / len(pnls) - BREAK_EVEN_WINRATE, 4)
                              if pnls else None),
        "last_trade_ts": settled[-1]["ts"] if settled else None,
    }


def strategy_stats() -> dict:
    """Ranking de efectividad por (estrategia, símbolo, origen)."""
    records = _load_trades()

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in records:
        groups[(r["strategy"], r["symbol"], r["source"])].append(r)

    per_strategy: dict[str, list[dict]] = defaultdict(list)
    results = []
    for (strategy, symbol, source), recs in sorted(groups.items()):
        # orden temporal para drawdown/streaks
        recs.sort(key=lambda r: r["ts"] or "")
        block = {"strategy": strategy, "symbol": symbol, "source": source,
                 **_metrics_block(recs)}
        results.append(block)
        per_strategy[strategy].extend(recs)

    # Agregado por estrategia (todas las fuentes y símbolos)
    aggregates = []
    for strategy, recs in per_strategy.items():
        recs.sort(key=lambda r: r["ts"] or "")
        aggregates.append({"strategy": strategy, "symbol": "*",
                           "source": "all", **_metrics_block(recs)})

    # Ranking: por expectancy con n suficiente, descarga a PF
    def _score(b: dict):
        if b["n_settled"] == 0 or b["expectancy"] is None:
            return (-1e9, 0)
        confidence = min(b["n_settled"], 50) / 50  # más trades = más confiable
        pf = b["profit_factor"]
        pf_score = min(pf, 5.0) if pf is not None else 0.0
        return (b["expectancy"] * confidence + pf_score * 0.1 * confidence,
                b["n_settled"])

    aggregates.sort(key=_score, reverse=True)
    results.sort(key=_score, reverse=True)

    return {
        "generated_ts": datetime.now(timezone.utc).isoformat(),
        "payout_odds": PAYOUT_ODDS,
        "break_even_winrate": BREAK_EVEN_WINRATE,
        "total_records": len(records),
        "ranking": aggregates,
        "detail": results,
    }
