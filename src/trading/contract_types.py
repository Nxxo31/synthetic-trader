"""Resolución de contrato por familia de símbolo — Deriv API (developers.deriv.com).

Verificado en vivo contra la cuenta demo DOT93744719 el 2026-12-18 con la
sonda ``contracts_for`` + ``proposal``/``buy`` reales:

* Familias **R_\\*, 1HZ\\*V, JD\\*, stpRNG\\*** aceptan ``CALL``/``PUT`` con
  duración fija (``expiry_type`` = intraday / tick / daily). El payout del
  broker es ~1.88-1.95 y el contrato liquida solo al vencimiento, por lo que
  el settlement se lee de ``profit_table`` sin intervención.

* Familias **RB\\*, BOOM\\*, CRASH\\*** NO aceptan ``CALL``/``PUT``: la API
  responde ``Trading is not offered for this duration.``. Sólo ofrecen
  ``MULTUP``/``MULTDOWN`` (``expiry_type`` = ``no_expiry``) y ``ACCU``.

* Los contratos **MULT no expiran solos** (``expiry_time`` = 2127-12-31).
  El cierre es vía ``limit_order`` (take_profit / stop_loss gestionados por el
  broker) o ``sell`` manual. Su PnL es porcentual sobre el stake:
  ``PnL = stake × (Δprecio %) × multiplier − comisión`` y se materializa en
  ``profit_table`` con ``payout = 0`` y ``sell_price`` = monto recibido.

Este módulo es la única fuente de verdad de esa tabla. El executor de
contratos lo consulta; ningún otro sitio hardcodea tipos de contrato.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# ── Familias ────────────────────────────────────────────────────────────── #
FAMILY_VOLATILITY = "volatility"      # R_10..R_100, 1HZ10V..1HZ100V
FAMILY_JUMP = "jump"                  # JD10..JD100
FAMILY_STEP = "step"                  # stpRNG, stpRNG2..stpRNG5
FAMILY_RANGE = "range"                # RB100, RB200
FAMILY_BOOM_CRASH = "boom_crash"      # BOOM*, CRASH*

# ── Tipos de expiry ─────────────────────────────────────────────────────── #
EXPIRY_BINARY = "binary_duration"        # CALL/PUT: liquida al vencimiento
EXPIRY_MULTIPLIER = "multiplier_limit"   # MULTUP/MULTDOWN: cierra por TP/SL

# Multipliers aceptados por familia (valores reales devueltos por
# ``contracts_for`` en la API nueva — no son configurables).
MULTIPLIERS_BY_FAMILY: dict[str, tuple[int, ...]] = {
    FAMILY_RANGE: (20, 40, 60, 80, 100),
    FAMILY_BOOM_CRASH: (100, 200, 300, 400, 500),
    FAMILY_VOLATILITY: (40, 100, 200, 300, 400),
    FAMILY_STEP: (750, 2000, 3500, 5500, 7500),
}

# Límites de stake reportados por ``validation_params`` de un multiplier.
MULT_MIN_STAKE = 1.00
MULT_MAX_STAKE = 1000.00
# take_profit / stop_loss se expresan como PnL en USD. El broker valida:
#   take_profit ∈ [0.10, 50 × stake]
#   stop_loss  ∈ [max(0.10, ceil2(stake × 0.0123)), 0.90 × stake]
#
# El mínimo del stop_loss ESCALA con el stake — medido contra el broker el
# 2026-12-18 con proposals reales sobre CRASH1000 ×100:
#
#   stake   2.00 → sl_min 0.10   sl_max  1.80
#   stake  10.00 → sl_min 0.13   sl_max  9.00
#   stake  47.19 → sl_min 0.58   sl_max 42.47
#
# Usar un 0.10 fijo producía el rechazo 'Enter an amount equal to or higher
# than 0.58.' en cada intento de las estrategias Boom/Crash con stake alto.
MULT_TP_MIN_ORDER = 0.10
MULT_SL_MIN_ORDER = 0.10
MULT_SL_MIN_RATIO = 0.0122     # stop_loss mínimo ≈ 1.22% del stake
MULT_SL_MAX_RATIO = 0.90       # stop_loss máximo = 90% del stake
MULT_TP_MAX_RATIO = 50.0       # take_profit máximo = 50× el stake

BINARY_MIN_STAKE = 0.35
BINARY_MIN_DURATION_S = 15
BINARY_MAX_DURATION_S = 86400


def _ceil_to_cents(value: float) -> float:
    """Redondea hacia arriba a centavos (el broker exige múltiplos de 0.01)."""
    return math.ceil(value * 100 - 1e-9) / 100


@dataclass(frozen=True)
class ContractSpec:
    """Contrato que corresponde a una familia de símbolo."""

    family: str
    expiry_kind: str
    multiplier: int | None = None
    min_stake: float = BINARY_MIN_STAKE
    max_stake: float | None = None
    min_duration_s: int = BINARY_MIN_DURATION_S
    max_duration_s: int = BINARY_MAX_DURATION_S

    @property
    def is_multiplier(self) -> bool:
        return self.expiry_kind == EXPIRY_MULTIPLIER

    def contract_type_for(self, direction: str) -> str:
        """Traduce la dirección de la señal al ``contract_type`` del broker.

        Binary:  LONG → CALL, SHORT → PUT.
        Multiplier: LONG → MULTUP, SHORT → MULTDOWN.
        """
        d = str(direction).upper().strip()
        if self.is_multiplier:
            if d == "LONG":
                return "MULTUP"
            if d == "SHORT":
                return "MULTDOWN"
            raise ValueError(f"Dirección inválida para multiplier: {direction}")
        if d == "LONG":
            return "CALL"
        if d == "SHORT":
            return "PUT"
        raise ValueError(f"Dirección inválida: {direction} (LONG|SHORT)")

    def clamp_order_amounts(
        self, stake: float, take_profit: float, stop_loss: float
    ) -> tuple[float, float]:
        """Ajusta TP/SL (USD) a los rangos que valida el broker.

        El mínimo del stop_loss escala con el stake (ver constantes del
        módulo). Si el stop_loss solicitado queda por debajo de ese mínimo,
        se eleva — pero sólo hasta el máximo permitido: si el mínimo y el
        máximo se invierten (stake muy pequeño), se devuelve el stop_loss
        original para que el broker emita su propio error en vez de
        colocar una orden inválida.
        """
        stake = max(float(stake), 0.01)
        tp_max = min(MULT_TP_MAX_RATIO * stake, MULT_MAX_STAKE)
        sl_max = min(MULT_SL_MAX_RATIO * stake, MULT_MAX_STAKE)
        sl_min = max(
            MULT_SL_MIN_ORDER,
            _ceil_to_cents(stake * MULT_SL_MIN_RATIO),
        )

        tp = min(max(float(take_profit), MULT_TP_MIN_ORDER), tp_max)
        sl = min(max(float(stop_loss), sl_min), sl_max)

        if sl_min > sl_max:
            # Rango invertido: el broker decidirá con su propio mensaje.
            sl = float(stop_loss)

        return round(tp, 2), round(sl, 2)


def resolve_family(symbol: str) -> str:
    """Clasifica un símbolo en su familia de instrumento."""
    s = symbol.upper().strip()
    if s.startswith("RB"):
        return FAMILY_RANGE
    if s.startswith(("BOOM", "CRASH")):
        return FAMILY_BOOM_CRASH
    if s.startswith(("STP", "STE")):
        return FAMILY_STEP
    if s.startswith("JD"):
        return FAMILY_JUMP
    if s.startswith(("R_", "1HZ")):
        return FAMILY_VOLATILITY
    logger.warning("Símbolo %s no reconocido — asumiendo familia volatility", symbol)
    return FAMILY_VOLATILITY


def resolve_spec(symbol: str) -> ContractSpec:
    """Devuelve el :class:`ContractSpec` que corresponde al símbolo.

    Las familias sin CALL/PUT (range, boom_crash) resuelven a multiplier con
    el multiplier más bajo aceptado — el apalancamiento suave mantiene el
    PnL por movimiento de precio dentro de un rango operable.
    """
    family = resolve_family(symbol)
    if family in (FAMILY_RANGE, FAMILY_BOOM_CRASH):
        multipliers = MULTIPLIERS_BY_FAMILY[family]
        return ContractSpec(
            family=family,
            expiry_kind=EXPIRY_MULTIPLIER,
            multiplier=multipliers[0],
            min_stake=MULT_MIN_STAKE,
            max_stake=MULT_MAX_STAKE,
        )
    return ContractSpec(
        family=family,
        expiry_kind=EXPIRY_BINARY,
        multiplier=None,
        min_stake=BINARY_MIN_STAKE,
        max_stake=None,
    )


def strategy_for_family(family: str) -> str:
    """Estrategia natural de cada familia (usada por el auto-resolve)."""
    return {
        FAMILY_RANGE: "breakout",
        FAMILY_BOOM_CRASH: "drift_boom_crash",
        FAMILY_STEP: "step_index",
        FAMILY_JUMP: "volatility",
        FAMILY_VOLATILITY: "volatility",
    }.get(family, "volatility")


__all__ = [
    "ContractSpec",
    "EXPIRY_BINARY",
    "EXPIRY_MULTIPLIER",
    "FAMILY_BOOM_CRASH",
    "FAMILY_JUMP",
    "FAMILY_RANGE",
    "FAMILY_STEP",
    "FAMILY_VOLATILITY",
    "MULTIPLIERS_BY_FAMILY",
    "resolve_family",
    "resolve_spec",
    "strategy_for_family",
]
