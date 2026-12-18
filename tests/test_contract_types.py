"""Tests del resolver de contrato por familia de símbolo.

Cubre la tabla descubierta empíricamente contra la API Deriv nueva
(developers.deriv.com) el 2026-12-18 con ``contracts_for`` + ``proposal``
reales sobre la cuenta demo DOT93744719:

* R_/1HZ/JD/stpRNG  → CALL/PUT con duración (binary)
* RB/BOOM/CRASH     → MULTUP/MULTDOWN con multiplier + limit_order
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.trading.contract_types import (
    EXPIRY_BINARY,
    EXPIRY_MULTIPLIER,
    FAMILY_BOOM_CRASH,
    FAMILY_JUMP,
    FAMILY_RANGE,
    FAMILY_STEP,
    FAMILY_VOLATILITY,
    resolve_family,
    resolve_spec,
    strategy_for_family,
)


@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("R_100", FAMILY_VOLATILITY),
        ("R_10", FAMILY_VOLATILITY),
        ("1HZ10V", FAMILY_VOLATILITY),
        ("1HZ100V", FAMILY_VOLATILITY),
        ("JD10", FAMILY_JUMP),
        ("JD100", FAMILY_JUMP),
        ("stpRNG", FAMILY_STEP),
        ("stpRNG5", FAMILY_STEP),
        ("RB100", FAMILY_RANGE),
        ("RB200", FAMILY_RANGE),
        ("BOOM1000", FAMILY_BOOM_CRASH),
        ("BOOM500", FAMILY_BOOM_CRASH),
        ("CRASH1000", FAMILY_BOOM_CRASH),
        ("CRASH500", FAMILY_BOOM_CRASH),
    ],
)
def test_resolve_family(symbol: str, expected: str) -> None:
    assert resolve_family(symbol) == expected


def test_binary_families_use_call_put() -> None:
    for symbol in ("R_100", "1HZ10V", "JD10", "stpRNG"):
        spec = resolve_spec(symbol)
        assert spec.expiry_kind == EXPIRY_BINARY
        assert spec.is_multiplier is False
        assert spec.multiplier is None
        assert spec.contract_type_for("LONG") == "CALL"
        assert spec.contract_type_for("SHORT") == "PUT"


def test_multiplier_families_use_multup_multdown() -> None:
    for symbol in ("RB100", "RB200", "BOOM1000", "CRASH1000"):
        spec = resolve_spec(symbol)
        assert spec.expiry_kind == EXPIRY_MULTIPLIER
        assert spec.is_multiplier is True
        assert spec.multiplier is not None and spec.multiplier > 0
        assert spec.contract_type_for("LONG") == "MULTUP"
        assert spec.contract_type_for("SHORT") == "MULTDOWN"


def test_multiplier_stake_minimum_is_one_dollar() -> None:
    """La API valida stake ≥ 1.00 para multiplier (validation_params)."""
    assert resolve_spec("BOOM1000").min_stake == 1.00
    assert resolve_spec("RB100").min_stake == 1.00
    assert resolve_spec("R_100").min_stake == 0.35


def test_invalid_direction_raises() -> None:
    with pytest.raises(ValueError):
        resolve_spec("R_100").contract_type_for("SIDEWAYS")
    with pytest.raises(ValueError):
        resolve_spec("BOOM1000").contract_type_for("SIDEWAYS")


def test_clamp_order_amounts_respects_broker_bounds() -> None:
    """Los límites del broker, medidos con proposals reales (2026-12-18).

    stake  2.00 → sl ∈ [0.10,  1.80]
    stake 10.00 → sl ∈ [0.13,  9.00]
    stake 47.19 → sl ∈ [0.58, 42.47]

    El mínimo del stop_loss ESCALA con el stake (~1.23%): un 0.10 fijo
    hacía fallar cada propuesta de Boom/Crash con stake alto.
    """
    spec = resolve_spec("CRASH1000")

    tp, sl = spec.clamp_order_amounts(stake=10.0, take_profit=5.0, stop_loss=3.0)
    assert tp == 5.0
    assert sl == 3.0

    # stop_loss por encima del máximo → recortado a 0.90 × stake
    tp, sl = spec.clamp_order_amounts(stake=10.0, take_profit=5.0, stop_loss=50.0)
    assert sl == 9.0

    # stop_loss por debajo del mínimo escalado → elevado
    tp, sl = spec.clamp_order_amounts(stake=10.0, take_profit=0.01, stop_loss=0.01)
    assert tp == 0.10
    assert sl == 0.13

    # stake grande: el mínimo sube a 0.58 (valor medido en el broker)
    tp, sl = spec.clamp_order_amounts(stake=47.19, take_profit=0.48, stop_loss=0.32)
    assert tp == 0.48
    assert sl == 0.58

    # stake pequeño: el mínimo vuelve al suelo de 0.10
    tp, sl = spec.clamp_order_amounts(stake=2.0, take_profit=0.01, stop_loss=0.01)
    assert sl == 0.10


def test_strategy_for_family() -> None:
    assert strategy_for_family(FAMILY_RANGE) == "breakout"
    assert strategy_for_family(FAMILY_BOOM_CRASH) == "drift_boom_crash"
    assert strategy_for_family(FAMILY_STEP) == "step_index"
    assert strategy_for_family(FAMILY_VOLATILITY) == "volatility"
    assert strategy_for_family(FAMILY_JUMP) == "volatility"


def test_auto_resolve_uses_new_symbol_names() -> None:
    """``_auto_resolve_strategy`` debe reconocer los símbolos reales.

    Los nombres legacy ``STEPT10``/``STEP200`` NO existen en la API nueva
    (el broker responde ``Invalid symbol``) — el paso real es ``stpRNG``.
    """
    from src.trading.paper_runner import _auto_resolve_strategy

    assert _auto_resolve_strategy("R_100") == "volatility"
    assert _auto_resolve_strategy("RB100") == "breakout"
    assert _auto_resolve_strategy("BOOM1000") == "drift_boom_crash"
    assert _auto_resolve_strategy("CRASH1000") == "drift_boom_crash"
    assert _auto_resolve_strategy("stpRNG") == "step_index"
    assert _auto_resolve_strategy("JD10") == "volatility"


def test_score_threshold_reaches_every_strategy() -> None:
    """El ``score_threshold`` del runner debe llegar a TODAS las estrategias.

    Antes sólo llegaba a ``volatility`` y ``breakout``; el resto seguía filtrando
    con sus defaults (0.35-0.55), lo que en R_100 deja pasar muy pocas
    señales y las sesiones se quedaban sin muestra estadística.
    """
    from src.trading.paper_runner import PaperTradingEngine

    def _engine(strategy_name: str, threshold: float):
        return PaperTradingEngine(
            symbol="R_100", max_trades=1, strategy_name=strategy_name,
            score_threshold=threshold, execution_mode="contract",
        ).strategy

    for thr in (0.20, 0.35):
        strat = _engine("volatility_v2", thr)
        assert strat.config.mr_score_threshold == pytest.approx(thr)

        strat = _engine("step_index", thr)
        assert strat.config.score_threshold == pytest.approx(thr)

        strat = _engine("drift_boom_crash", thr)
        assert strat.config.score_threshold == pytest.approx(thr)

        strat = _engine("aggressive_breakout", thr)
        assert strat.config.entry_threshold == pytest.approx(thr)

        strat = _engine("breakout", thr)
        assert strat.signal_scorer.entry_threshold == pytest.approx(thr)

        strat = _engine("confluence", thr)
        assert strat.volatility.config.score_threshold == pytest.approx(thr)
        assert strat.breakout.signal_scorer.entry_threshold == pytest.approx(thr)
