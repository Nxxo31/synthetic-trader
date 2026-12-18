"""Paper trading engine — ejecuta la estrategia en cuenta demo Deriv.

Flujo:
    1. Conecta a Deriv (cuenta demo $10,000)
    2. Baja 5000 candles históricas para warmup del strategy
    3. Se subscribe a ticks live del símbolo
    4. Acumula ticks en candles de 1 minuto
    5. Cuando hay nuevas candles, genera signal
    6. Si signal es válida (score ≥ threshold) y circuit breaker OK:
       a. Calcula stake con Kelly dinámico
       b. Envía proposal a Deriv
       c. Ejecuta buy con stake
       d. Monitorea hasta TP/SL/time exit
       e. Registra trade en JSON
    7. Reporta estado al dashboard via WebSocket

Usage:
    python -m src.main paper
    o
    python -m src.trading.paper_runner --symbol RB100

"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from src.connection.deriv_client import DerivClient, DerivConfig, DerivAPIError
from src.strategies.base import Signal, SignalType
from src.strategies.range_break import RangeBreakStrategy, RangeBreakConfig
from src.analysis.signal_scorer import SignalScorer
from src.risk.manager import RiskManager, RiskConfig
from src.risk.circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from src.risk.capital_allocator import CapitalAllocator, CapitalAllocatorConfig
from src.analysis.recommender import Recommender
from src.trading.strategy_factory import create_strategy
from src.trading.contract_executor import ContractExecutor
from src.trading.contract_types import EXPIRY_BINARY, resolve_spec
from src.data.store import CandleStore

DERIV_MIN_STAKE = 0.35  # mínimo de Deriv para contratos sintéticos

logger = logging.getLogger(__name__)


# Symbol-prefix → strategy registry key, used by the ``"auto"`` selector.
# Keep in sync with ``src/trading/strategy_factory.py`` STRATEGY_REGISTRY.
#
# Each instrument family has a strategy that matches its price generation
# process. Using the wrong strategy (e.g. range-break on a volatility index)
# produces ZERO signals because the strategy's assumptions don't match the
# instrument's structure (R_100 follows an Ornstein-Uhlenbeck process; it
# has no channel support/resistance).
#
#   R_100, R_75, R_50, R_25, R_10  → "volatility"  (ATR-band mean reversion)
#   1HZ10V..1HZ100V               → "volatility"  (volatility 1s ticks)
#   RB100, RB200                    → "breakout"    (channel breakout)
#   BOOM*, CRASH*                   → "drift_boom_crash"
#   stpRNG, stpRNG2..stpRNG5        → "step_index"
#   JD10..JD100                     → "volatility"  (jump indices)
#
# NOTE: los símbolos Step en la API nueva son ``stpRNG``/``stpRNG2``... no
# ``STEPT10`` — los nombres legacy ``STEPT*``/``STEP*`` no existen y el
# broker responde ``Invalid symbol``.
#
# ``"auto"`` resolves to one of the above based on ``symbol``.  An explicit
# strategy_name passed in always wins.
def _auto_resolve_strategy(symbol: str) -> str:
    """Map a Deriv synthetic symbol to the matching strategy registry key.

    The order of checks matters: ``RB`` must be checked before ``R_`` (both
    share the ``R`` prefix).  Returns a key that exists in
    ``STRATEGY_REGISTRY``.
    """
    from src.trading.contract_types import resolve_family, strategy_for_family

    family = resolve_family(symbol)
    key = strategy_for_family(family)
    logger.info("Auto-resolve %s → family=%s strategy=%s", symbol, family, key)
    return key


# Cuántas candles históricas para warmup
WARMUP_CANDLES = 500
# Threshold del scorer (optimizado en Fase 1)
# Originally 0.50 — too high for R_100 VolatilityStrategy in live regime.
# Per-factor reachability diagnostic on R_100 (see references/
# score-threshold-reachability-diagnostic-2026-08-02.md) showed live
# scores cluster 0.27-0.45. A 0.50 threshold filters ALL signals → zero
# trades. 0.35 lets through real band-touch signals (score 0.37-0.43)
# while still filtering noise. This default is now propagated to the
# VolatilityStrategy via explicit VolatilityConfig(score_threshold=...)
# in the PaperTradingEngine constructor (see code below).
# 
# 2026-12-17: Bajado a 0.20 para recopilar datos de múltiples estrategias
# (V3 usa thresholds internos 0.40-0.55; drift_boom_crash usa sus propios).
SCORE_THRESHOLD = 0.20
# Granularidad de candles (segundos)
CANDLE_GRANULARITY = 60

# Rutas de archivos en tiempo real para compartir estado con el API y WebSocket.
# Derivadas del proyecto (host-agnostic) — antes hardcodeadas a
# /home/sebas/proyectos/... (máquina anterior) y en Windows escribían a
# C:\\home\\sebas\\... donde el API/dashboard jamás las leía.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_REALTIME_DIR = _PROJECT_ROOT / "realtime"
# Permite override via env var (para sesiones aisladas)
# Por defecto: archivos compartidos (legacy). Si se pasa strategy_name y symbol,
# se generan nombres únicos: paper_state_{strategy}_{symbol}.json, etc.
_REALTIME_STATE_FILE_DEFAULT = str(_REALTIME_DIR / "paper_state.json")
_EQUITY_FILE_DEFAULT = str(_REALTIME_DIR / "equity.jsonl")
_TRADES_FILE_DEFAULT = str(_REALTIME_DIR / "trades.jsonl")

REALTIME_STATE_FILE = os.environ.get("REALTIME_STATE_FILE", _REALTIME_STATE_FILE_DEFAULT)
EQUITY_FILE = os.environ.get("EQUITY_FILE", _EQUITY_FILE_DEFAULT)
TRADES_FILE = os.environ.get("TRADES_FILE", _TRADES_FILE_DEFAULT)


def _strategy_specific_files(strategy_name: str, symbol: str) -> tuple[str, str, str]:
    """Resuelve las rutas de estado de la sesión.

    Prioridad:
      1. Variables de entorno explícitas (``REALTIME_STATE_FILE``,
         ``EQUITY_FILE``, ``TRADES_FILE``) — las fija ``scripts/paper_session.py``
         para aislar cada sesión en su propio ``--state-dir``. Es la ruta que
         usa el orquestador multi-estrategia para leer los trades de cada
         runner.
      2. Si no hay override, se generan nombres únicos por estrategia+símbolo
         bajo ``realtime/`` para que dos runners simultáneos no se pisen.

    Args:
        strategy_name: Nombre de la estrategia (ej. "breakout", "drift_boom_crash")
        symbol: Símbolo de trading (ej. "R_100", "BOOM500")

    Returns:
        Tupla de (state_file, equity_file, trades_file).
    """
    env_state = os.environ.get("REALTIME_STATE_FILE")
    env_equity = os.environ.get("EQUITY_FILE")
    env_trades = os.environ.get("TRADES_FILE")
    if env_state and env_equity and env_trades:
        return (env_state, env_equity, env_trades)

    safe_strategy = strategy_name.replace("_", "-")
    safe_symbol = symbol.replace("_", "-")
    base = _REALTIME_DIR / f"paper_{safe_strategy}_{safe_symbol}"
    return (
        str(base) + "_state.json",
        str(base) + "_equity.jsonl",
        str(base) + "_trades.jsonl",
    )

# Consecutive reconnect failures before a clean halt + dashboard alert.
MAX_RECONNECT_FAILURES_GLOBAL = 5


def _build_strategy_config(strategy_name: str, score_threshold: float):
    """Construye el config de la estrategia con el umbral del runner.

    Cada familia de estrategia expone su umbral en un atributo distinto
    (``score_threshold``, ``entry_threshold``, ``mr_score_threshold`` /
    ``tf_score_threshold`` / ``stress_score_threshold``). Sin esto, el
    ``score_threshold`` del runner sólo llegaba a ``volatility`` y ``breakout``
    — el resto seguía filtrando con sus defaults (0.35-0.55), que en R_100
    deja pasar muy pocas señales.
    """
    from src.strategies.aggressive_breakout import AggressiveBreakoutConfig
    from src.strategies.drift_boom_crash import DriftBoomCrashConfig
    from src.strategies.range_break import RangeBreakConfig
    from src.strategies.step_index import StepIndexConfig
    from src.strategies.volatility import VolatilityConfig
    from src.strategies.volatility_v2 import VolatilityV2Config
    from src.strategies.volatility_v3 import VolatilityV3Config

    builders = {
        "breakout": RangeBreakConfig,
        "range_break": RangeBreakConfig,
        "volatility": VolatilityConfig,
        "volatility_v2": VolatilityV2Config,
        "volatility_v3": VolatilityV3Config,
        "step_index": StepIndexConfig,
        "drift_boom_crash": DriftBoomCrashConfig,
        "aggressive_breakout": AggressiveBreakoutConfig,
    }
    cfg_cls = builders.get(strategy_name)
    if cfg_cls is None:
        return None

    try:
        if cfg_cls is AggressiveBreakoutConfig:
            return cfg_cls(entry_threshold=score_threshold)
        if cfg_cls in (VolatilityV2Config, VolatilityV3Config):
            # Estas variantes filtran por régimen: el umbral base se escala
            # desde el del runner (mr = base, tf = base + 0.05,
            # stress = base + 0.15) manteniendo la separación entre regímenes.
            return cfg_cls(
                mr_score_threshold=score_threshold,
                tf_score_threshold=score_threshold + 0.05,
                stress_score_threshold=score_threshold + 0.15,
            )
        return cfg_cls(score_threshold=score_threshold)
    except TypeError as e:
        logger.warning(
            "No se pudo aplicar score_threshold=%.2f al config de %s: %s",
            score_threshold, strategy_name, e,
        )
        return cfg_cls()


def _apply_score_threshold(strategy, score_threshold: float) -> None:
    """Aplica el umbral del runner al config vivo de la estrategia.

    Se ejecuta después de la construcción porque hay estrategias que
    sobreescriben su config en ``__init__`` (RangeBreak ajusta el
    ``SignalScorer``) o que no aceptan el kwarg (Confluence compone
    sub-estrategias).
    """
    apply = getattr(strategy, "apply_score_threshold", None)
    if callable(apply):
        try:
            apply(score_threshold)
        except Exception as e:
            logger.debug("apply_score_threshold falló: %s", e)

    cfg = getattr(strategy, "config", None)
    if cfg is None:
        return
    for attr in ("score_threshold", "entry_threshold"):
        if hasattr(cfg, attr):
            try:
                setattr(cfg, attr, score_threshold)
            except Exception as e:  # dataclass frozen u otro
                logger.debug("No se pudo setear %s: %s", attr, e)
            return


@dataclass
class PaperTrade:
    """Registro de un trade paper ejecutado."""
    timestamp: str
    direction: str
    entry_price: float
    stop_loss: float
    take_profit: float
    stake: float
    confidence: float
    score: float
    contract_id: str = ""
    exit_price: float = 0.0
    pnl: float = 0.0
    exit_reason: str = ""
    duration_seconds: int = 0
    status: str = "OPEN"  # OPEN, WON, LOST, TIMEOUT

    def to_dict(self) -> dict:
        return asdict(self)


class PaperTradingEngine:
    """Ejecuta paper trading en cuenta demo Deriv.

    Args:
        symbol: Símbolo a tradear (default RB100)
        max_trades: Máximo número de trades antes de parar (default 30)
    """

    def __init__(
        self,
        symbol: str = "RB100",
        max_trades: int = 30,
        score_threshold: float = SCORE_THRESHOLD,
        strategy_name: str = "auto",
        execution_mode: str = "contract",
    ) -> None:
        self.symbol = symbol
        self.max_trades = max_trades
        self.score_threshold = score_threshold
        # execution_mode: "contract" = coloca contratos binarios REALES en la
        # cuenta demo y registra el PnL del broker (payout 1.89/1.0);
        # "simulated" = simulación local TP/SL con ticks (semántica scalp,
        # legado). El modo contract alimenta las estadísticas reales.
        if execution_mode not in ("contract", "simulated"):
            raise ValueError(f"execution_mode inválido: {execution_mode}")
        self.execution_mode = execution_mode
        # Acumulación continua de velas → dataset de entrenamiento que crece
        # mientras el bot opera (data/candles/{symbol}_candles_{g}s.parquet).
        self.store = CandleStore(_PROJECT_ROOT / "data")
        self.contract_executor = ContractExecutor()
        # Resolve ``"auto"`` → correct strategy key for this symbol's family.
        # This is the default: each instrument gets the strategy that matches
        # its price-generation process (R_100 → volatility, RB100 → range
        # break, BOOM/CRASH → drift, STEPT → step index).  An explicit
        # strategy_name passed in is honoured verbatim.
        if strategy_name == "auto":
            strategy_name = _auto_resolve_strategy(symbol)
            logger.info("Auto-resolved strategy: %s → %s", symbol, strategy_name)
        self.strategy_name = strategy_name

        # Archivos específicos por estrategia/símbolo para aislamiento total
        self.state_file, self.equity_file, self.trades_file = _strategy_specific_files(
            strategy_name, symbol
        )
        logger.info(
            "Strategy-specific files: state=%s, equity=%s, trades=%s",
            self.state_file, self.equity_file, self.trades_file
        )

        # Componentes del sistema
        self.risk_manager = RiskManager(RiskConfig())
        self.circuit_breaker = CircuitBreaker(CircuitBreakerConfig(
            consecutive_losses_threshold=2,
            daily_drawdown_threshold=0.02,
        ))
        # Capital Allocator — divide reserva(95%) + superávit(5%)
        self.allocator = CapitalAllocator(
            config=CapitalAllocatorConfig(),
            risk_manager=self.risk_manager,
        )
        # Telegram notifier (opcional, desde .env)
        from src.notifications.telegram import TelegramNotifier
        self.telegram = TelegramNotifier.from_env()
        # Daily reporter
        from src.trading.daily_reporter import DailyReporter
        self.daily_reporter = DailyReporter(telegram=self.telegram)
        # Daily tracking
        from datetime import datetime, timezone
        self.last_reset_date = datetime.now(timezone.utc).date()
        self.starting_balance_daily = 10000.0
        self.today_trades: list[dict[str, Any]] = []

        # Multi-strategy via factory — all strategies are created through the
        # same named registry so the runner stays symbol/strategy-agnostic.
        # El "auto" default ya resolvió a una clave concreta; un
        # strategy_name explícito se pasa tal cual.
        strategy_kwargs: dict = {
            "signal_scorer": SignalScorer(entry_threshold=score_threshold),
            "score_threshold": score_threshold,
        }
        built_config = _build_strategy_config(strategy_name, score_threshold)
        if built_config is not None:
            strategy_kwargs["config"] = built_config
        self.strategy = create_strategy(strategy_name, symbol=symbol, **strategy_kwargs)
        _apply_score_threshold(self.strategy, score_threshold)
        logger.info(
            "Strategy initialized: %s → %s (symbol=%s, key=%s, threshold=%.2f)",
            strategy_name, self.strategy.__class__.__name__, symbol, strategy_name,
            score_threshold,
        )

        self.recommender = Recommender(capital=10000.0)

        # Estado
        self.candles: pd.DataFrame = pd.DataFrame()
        self.trades: list[PaperTrade] = []
        self.current_position: PaperTrade | None = None
        self.balance: float = 10000.0
        self.starting_balance: float = 10000.0
        self.is_running = False
        # --- reconnect / stale-data robustness (see _trading_loop) ---
        # Last known-good candles used when a fetch fails so the strategy
        # still gets validated data (with stale_data=True flag) instead of
        # None/empty.  Reduces false NO_SIGNAL on transient WS drops.
        self._last_valid_candles: pd.DataFrame = pd.DataFrame()
        # Consecutive failed reconnect attempts.  When this reaches 5 we
        # halt cleanly and push an alert to the dashboard via paper_state.json.
        self._reconnect_failures: int = 0

        # Reporte
        self.report_dir = Path("reports/paper")
        self.report_dir.mkdir(parents=True, exist_ok=True)

        # Cooldown entre señales para evitar trades duplicados en la misma vela
        self._last_signal_time: float = 0.0
        self._signal_cooldown_seconds: float = 10.0  # 10s entre señales (agresivo)
        # Timestamp de la última candle procesada para no procesar la misma dos veces
        self._last_candle_epoch: int = 0

    def _get_min_required_candles(self) -> int:
        """Get minimum candles required for the current strategy."""
        if hasattr(self.strategy, 'config'):
            config = self.strategy.config
            # Different strategies have different config attribute names
            if hasattr(config, 'min_channel_ticks'):
                return config.min_channel_ticks          # RangeBreakStrategy
            elif hasattr(config, 'min_candles'):
                return config.min_candles                # VolatilityStrategy, MeanReversionStrategy
            elif hasattr(config, 'lookback_window'):
                return config.lookback_window            # Other strategies (if any)
        return 20  # fallback


    def _get_min_required_candles(self) -> int:
        """Get minimum candles required for the current strategy.

        Different strategies expose different attributes on their config
        object (min_channel_ticks, min_candles, lookback_window).  This
        helper normalises them so the trading loop never guesses wrong and
        crashes on a missing attribute.
        """
        if hasattr(self.strategy, 'config'):
            config = self.strategy.config
            if hasattr(config, 'min_channel_ticks'):
                return config.min_channel_ticks          # RangeBreakStrategy
            elif hasattr(config, 'min_candles'):
                return config.min_candles                # VolatilityStrategy
            elif hasattr(config, 'lookback_window'):
                return config.lookback_window
        return 20  # safe fallback

    async def run(self, client: DerivClient) -> None:
        """Ejecuta paper trading hasta alcanzar max_trades o halt.

        Args:
            client: DerivClient ya conectado (demo)
        """
        logger.info("=== Paper Trading Start ===")
        logger.info("Symbol: %s | Strategy: %s | Max trades: %d | Score threshold: %.2f",
                     self.symbol, self.strategy_name, self.max_trades, self.score_threshold)

        # 1. Warmup: descarga históricas y las ACUMULA en el CandleStore
        # (DataCollector.download_candles sobrescribía el parquet — destruía
        # el dataset acumulado; ahora el store hace merge por epoch).
        logger.info("Downloading %d candles for warmup...", WARMUP_CANDLES)
        warmup = await client.ticks_history(
            symbol=self.symbol,
            count=WARMUP_CANDLES,
            style="candles",
            granularity=CANDLE_GRANULARITY,
        )
        warm_df = pd.DataFrame(warmup.get("candles", []))
        if not warm_df.empty:
            warm_df["epoch"] = pd.to_numeric(warm_df["epoch"])
            warm_df["datetime"] = pd.to_datetime(warm_df["epoch"], unit="s")
            self.candles = self.store.append(
                self.symbol, CANDLE_GRANULARITY, warm_df
            )
            logger.info("CandleStore: dataset acumulado %d velas", len(self.candles))
        logger.info("Warmup complete: %d candles", len(self.candles))

        # 2. Get current balance
        bal = await client.balance()
        self.balance = float(bal.get("balance", {}).get("balance", 10000.0))
        self.starting_balance = self.balance
        self.starting_balance_daily = self.balance  # Track daily starting balance
        self.recommender.capital = self.balance
        logger.info("Demo balance: $%.2f", self.balance)

        # Reset daily risk with ACTUAL demo balance
        self.risk_manager.reset_daily(self.balance)
        # Initialize Capital Allocator for the day
        self.allocator.reset_daily(capital_total=self.balance)

        self.is_running = True

        # 3. Main loop: subscribe to ticks, aggregate candles, generate signals
        await self._trading_loop(client)

        # 4. Generate final daily report if there are trades for today
        if self.today_trades:
            self._generate_daily_report()

        # 5. Save final report
        self._save_report()

        # 6. Clear realtime state file when done
        try:
            if os.path.exists(self.state_file):
                os.remove(self.state_file)
        except Exception:
            pass

    def _write_realtime_state(self) -> None:
        """Write current state to a JSON file for the API/dashboard to read."""
        try:
            # Defensive: ``strategy_name`` may be unset on minimal sub-engines
            # constructed via ``__new__`` (see test_paper_runner.py); fall back
            # to the symbol so the field is always present in the JSON.
            strategy_name = getattr(self, "strategy_name", None) or self.symbol
            state = {
                "mode": "paper",
                "symbol": self.symbol,
                "strategy": strategy_name,
                "balance": self.balance,
                "pnl": self.balance - self.starting_balance,
                "trades_today": len(self.today_trades),
                "is_halted": not self.circuit_breaker.can_trade()[0],
                "circuit_breaker": self.circuit_breaker.status(),
                "last_update": datetime.now(timezone.utc).isoformat(),
                "recent_trades": self.today_trades[-5:] if self.today_trades else [],
            }
            # Ensure directory exists
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            with open(self.state_file, "w") as f:
                json.dump(state, f, indent=2)

            # Also write equity point for charting
            equity_point = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "equity": self.balance,
                "pnl": self.balance - self.starting_balance,
            }
            with open(self.equity_file, "a") as f:
                f.write(json.dumps(equity_point) + "\n")
        except Exception as e:
            logger.debug(f"Could not write realtime state: {e}")

    def _write_realtime_trade(self, trade: dict[str, Any]) -> None:
        """Append a single trade record to ``realtime/trades.jsonl``.

        Each invocation appends one JSON object per line (JSON Lines format)
        so the WebSocket and ``/api/bot/trades`` endpoints can tail the file.
        Idempotent in the sense of ordering-only: callers are responsible
        for not double-writing the same trade.

        Args:
            trade: Trade dict (must be JSON-serializable). Typical keys:
                timestamp, direction, entry_price, exit_price, pnl, stake.
        """
        try:
            os.makedirs(os.path.dirname(self.trades_file), exist_ok=True)
            with open(self.trades_file, "a") as f:
                f.write(json.dumps(trade, default=str) + "\n")
        except Exception as e:
            logger.debug(f"Could not write realtime trade: {e}")

    async def _trading_loop(self, client: DerivClient) -> None:
        """Loop principal: acumula candles y genera signals.

        Robustez (v0.4.1+):
          * try/except por iteración — un error nunca mata el loop.
          * Al detectar "Not connected" llama ``client.reconnect()`` con
            backoff exponencial (gestión transparente de re-OTP, ya que el
            OTP de Deriv es single-use y expira en 120s).
          * 5 fallos consecutivos de reconexión → halt limpio + alerta.
          * Si fetch candles falla pero existe un df previo válido, la
            estrategia recibe ese df con stale_data=True (no None/empty).
        """
        # Subscribe to ticks (no-op failure here is fatal — lets run() raise).
        logger.info("Subscribing to ticks for %s...", self.symbol)
        await client.subscribe_ticks(self.symbol)
        logger.info("Tick subscription active")

        while self.is_running and len(self.trades) < self.max_trades:
            try:
                # Check daily rollover (generate report if new day UTC)
                self._check_daily_rollover()

                # External kill switch (dashboard/MCP/operador) — beats everything
                from src.trading.kill_switch import is_killed
                if is_killed().get("active"):
                    logger.warning("Kill switch externo activo — deteniendo paper trading")
                    self.is_running = False
                    break

                # Check if we're halted
                cb_ok, cb_reason = self.circuit_breaker.can_trade()
                if not cb_ok:
                    logger.warning("Circuit breaker: %s. Waiting 60s...", cb_reason)
                    await asyncio.sleep(60)
                    continue

                logger.info("Paper trade %d/%d | Balance: $%.2f | P&L: $%.2f",
                            len(self.trades) + 1, self.max_trades,
                            self.balance, self.balance - self.starting_balance)

                # Download latest candles (may raise if WS dropped).
                stale_data = False
                try:
                    fresh = await client.ticks_history(
                        symbol=self.symbol,
                        count=50,
                        style="candles",
                        granularity=CANDLE_GRANULARITY,
                    )
                    new_candles = fresh.get("candles", [])
                    if new_candles:
                        new_df = pd.DataFrame(new_candles)
                        new_df["epoch"] = pd.to_numeric(new_df["epoch"])
                        new_df["datetime"] = pd.to_datetime(new_df["epoch"], unit="s")
                        # v2: acumula en el dataset persistente (dedupe por
                        # epoch) — los datos anidan para el análisis
                        self.candles = self.store.append(
                            self.symbol, CANDLE_GRANULARITY, new_df
                        )
                    # Fetch succeeded → this is a known-good snapshot.
                    if not self.candles.empty:
                        self._last_valid_candles = self.candles.copy()
                except (RuntimeError, ConnectionError, OSError, DerivAPIError) as e:
                    # WebSocket dropped or credentials expired (OTP 120s).
                    # Attempt transparent reconnection before giving up.
                    logger.warning("Fetch failed (likely WS drop): %s — reconnecting...", e)
                    reconnected = await self._reconnect_or_halt(client)
                    if not reconnected:
                        break  # halt already issued
                    # Connection restored but we couldn't fetch this round:
                    # fall back to last known-good candles (stale).
                    if not self._last_valid_candles.empty:
                        stale_data = True
                        self.candles = self._last_valid_candles.copy()
                        logger.info("Using last-known-good candles (stale_data=True): %d rows",
                                    len(self.candles))
                    else:
                        logger.warning("No prior candles and fetch failed — skipping iteration")
                        await asyncio.sleep(10)
                        continue
                except Exception as e:
                    # Non-connection error (parsing, etc.) — log and continue.
                    logger.error("Unexpected error fetching candles: %s", e)
                    if not self._last_valid_candles.empty:
                        stale_data = True
                        self.candles = self._last_valid_candles.copy()
                    await asyncio.sleep(10)
                    continue

                # Generate signal only if we have validated data to work with.
                if self.candles is not None and not self.candles.empty and \
                   len(self.candles) >= self._get_min_required_candles() + 1:
                    if stale_data:
                        logger.info("Generating signal on STALE data (no live fetch this round)")

                    # Cooldown check — no ejecutar señal si estamos en cooldown
                    import time
                    now_ts = time.time()
                    if now_ts - self._last_signal_time < self._signal_cooldown_seconds:
                        remaining = self._signal_cooldown_seconds - (now_ts - self._last_signal_time)
                        logger.debug("Cooldown activo: %.0fs restantes", remaining)
                    else:
                        signal = self.strategy.generate_signal(self.candles)

                        if signal.type != SignalType.NO_SIGNAL:
                            self._last_signal_time = now_ts
                            await self._execute_signal(client, signal)
                else:
                    logger.debug("INSUFFICIENT_CANDLES: have %d, need %d",
                                 len(self.candles) if self.candles is not None else 0,
                                 self._get_min_required_candles() + 1)

                # Update real-time state file for dashboard/API
                self._write_realtime_state()

            except Exception as e:
                # Per-iteration safety net: never let a single error kill the
                # trading loop.  Log, back off, keep going.
                logger.error("Trading loop iteration error (continuing): %s", e, exc_info=True)
                # Heuristic: if it looks connection-related, try reconnect.
                if "connect" in str(e).lower() or "not connected" in str(e).lower():
                    reconnected = await self._reconnect_or_halt(client)
                    if not reconnected:
                        break
            finally:
                # Wait before next check (1 minute candle = check every 60s)
                # Use shorter interval for responsiveness.
                await asyncio.sleep(10)

        self.is_running = False
        logger.info("Paper trading complete: %d trades executed", len(self.trades))

    async def _reconnect_or_halt(self, client: DerivClient) -> bool:
        """Attempt ``client.reconnect()`` with exponential backoff (handled
        inside DerivClient.reconnect).  If the full multi-attempt cycle fails,
        halt cleanly and alert the dashboard.

        Returns True if the client is (now) connected, False if it gave up
        and the loop should stop.
        """
        # DerivClient.reconnect does the 5-attempt exponential backoff itself.
        ok = await client.reconnect(max_attempts=MAX_RECONNECT_FAILURES_GLOBAL)
        if ok:
            self._reconnect_failures = 0
            # Re-subscribe to ticks on the fresh WebSocket (old sub died with WS).
            try:
                await client.subscribe_ticks(self.symbol)
                logger.info("Re-subscribed to ticks after reconnect")
            except Exception as e:
                logger.warning("Re-subscribe after reconnect failed: %s", e)
            return True

        self._reconnect_failures = MAX_RECONNECT_FAILURES_GLOBAL
        logger.critical("Reconnect cycle failed after %d attempts — HALTING",
                        MAX_RECONNECT_FAILURES_GLOBAL)
        await self._halt_and_alert("reconnect_failed")
        return False

    async def _halt_and_alert(self, reason: str) -> None:
        """Halt trading cleanly and push an alert to the dashboard state file."""
        self.is_running = False
        try:
            state = {
                "mode": "paper",
                "symbol": self.symbol,
                "is_halted": True,
                "halt_reason": reason,
                "alert": (
                    f"Bot halted: {reason}. "
                    f"Reconnect failed {self._reconnect_failures} times. "
                    "Manual intervention required."
                ),
                "last_update": datetime.now(timezone.utc).isoformat(),
                "balance": self.balance,
                "pnl": self.balance - self.starting_balance,
                "trades_today": len(self.today_trades),
            }
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            with open(self.state_file, "w") as f:
                json.dump(state, f, indent=2)
            logger.error("Alert written to %s: %s", self.state_file, reason)
        except Exception as e:
            logger.error("Could not write halt alert: %s", e)

    async def _execute_signal(self, client: DerivClient, signal: Signal) -> None:
        """Ejecuta una signal en la cuenta demo.

        Modo "contract": coloca contrato binario real (payout 1.89/1.0) y espera
        settlement real del broker — PnL real del broker, semántica de ejecución
        binaria (payout 1.89/1.0 ⇒ break-even ≈ 52.9%).

        Modo "simulated": simulación local TP/SL con ticks live (semántica scalp
        legado, legacy). Mantiene compatibilidad para pruebas comparativas.
        """
        # Check risk manager
        can, reason = self.risk_manager.can_trade()
        if not can:
            logger.info("Trade skipped: %s", reason)
            return

        # Calculate position size (risk in dollars for the SL/TP sim)
        win_prob = self.strategy.get_win_probability(signal)
        win_amount = abs(signal.take_profit - signal.entry_price)
        loss_amount = abs(signal.entry_price - signal.stop_loss)

        atr_ratio = signal.metadata.get("atr_ratio", 1.0)
        vol_mult = 1.0 + max(0.0, (atr_ratio - 1.0))

        size = self.risk_manager.position_size_dynamic(
            self.balance, win_prob, win_amount, loss_amount,
            confidence=signal.confidence,
            volatility_multiplier=vol_mult,
        )

        if size <= 0:
            logger.info("No edge — Kelly returned 0")
            return

        rec = self.recommender.generate_recommendation(
            signal, signal.confidence, size, self.circuit_breaker, self.balance
        )
        logger.info("RECOMMENDATION: %s", rec)

        trade = PaperTrade(
            timestamp=datetime.now(timezone.utc).isoformat(),
            direction=signal.type.value,
            entry_price=signal.entry_price,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            stake=size,
            confidence=signal.confidence,
            score=signal.confidence,
        )

        if self.execution_mode == "contract":
            # --- MODO CONTRACT: ejecución REAL en demo ---
            # Duración del contrato: respeta la intención de la signal (15m max)
            duration_s = min(max(signal.duration_seconds, 60), 3600)  # 1m-1h
            stake = min(size, self.balance * 0.02)  # cap 2% del balance

            spec = resolve_spec(self.symbol)
            if stake < spec.min_stake:
                logger.info(
                    "Stake %.2f < mínimo %.2f para %s → salto trade",
                    stake, spec.min_stake, spec.family,
                )
                return

            # Para familias multiplier el broker no entiende duración: el
            # cierre lo managea con limit_order en USD. Traducimos la
            # distancia de precio de la señal a montos sobre el stake.
            tp_amount = sl_amount = None
            if spec.is_multiplier:
                entry = float(signal.entry_price) or 1.0
                if signal.type == SignalType.LONG:
                    tp_pct = abs(signal.take_profit - entry) / entry
                    sl_pct = abs(entry - signal.stop_loss) / entry
                else:
                    tp_pct = abs(entry - signal.take_profit) / entry
                    sl_pct = abs(signal.stop_loss - entry) / entry
                mult = spec.multiplier or 1
                tp_amount = stake * tp_pct * mult
                sl_amount = stake * sl_pct * mult

            receipt = await self.contract_executor.place(
                client, self.symbol, signal.type.value, stake,
                duration_s=duration_s,
                strategy_ref=self.strategy_name,
                take_profit_amount=tp_amount,
                stop_loss_amount=sl_amount,
            )
            contract_id = receipt["contract_id"]
            logger.info(
                "Contract placed: %s (stake=%.2f, type=%s, kind=%s)",
                contract_id, stake, receipt.get("contract_type"), receipt.get("expiry_kind"),
            )
            result = await self.contract_executor.wait_settlement(
                client, receipt["contract_id"], duration_s=duration_s,
                expiry_kind=receipt.get("expiry_kind", EXPIRY_BINARY),
                timeout_s=duration_s + 300.0,
            )
            pnl = result.get("pnl") or 0.0
            won = result.get("won")
            if won is True:
                exit_reason = "CONTRACT_WON"
            elif won is False:
                exit_reason = "CONTRACT_LOST"
            else:
                exit_reason = "PENDING"
            exit_price = result.get("sell_price", 0.0)
            trade.contract_id = str(receipt["contract_id"])

            # Re-sincronizar balance con el broker (tras settlement).
            # El balance del broker YA incluye el resultado del contrato: NO
            # se le debe sumar el PnL otra vez (doble conteo que inflaba el
            # equity y disparaba el circuit breaker con losses falsas).
            balance_synced = False
            try:
                bal = await client.balance()
                broker_balance = float(
                    bal.get("balance", {}).get("balance", self.balance)
                )
                self.balance = broker_balance
                balance_synced = True
            except Exception:
                logger.warning("No se pudo sincronizar balance con el broker")
        else:
            # Modo simulated: simulación local TP/SL (legacy)
            pnl, exit_reason, exit_price = await self._simulate_paper_trade(
                client, signal, size
            )

        trade.pnl = pnl
        trade.exit_reason = exit_reason
        trade.exit_price = exit_price
        trade.status = "WON" if pnl > 0 else "LOST"
        trade.duration_seconds = duration_s if self.execution_mode == "contract" else 60

        if self.execution_mode != "contract" or not balance_synced:
            # En modo simulated el balance es local (hay que aplicarlo). En
            # modo contract, si falló la sincronización, se aplica el PnL
            # local como fallback.
            self.balance += pnl
        self.risk_manager.record_trade(pnl, self.balance)
        self.circuit_breaker.update(
            loss=pnl < 0,
            current_balance=self.balance,
            starting_balance=self.starting_balance,
        )
        self.allocator.record_trade(pnl)

        self.trades.append(trade)
        self.today_trades.append(trade.to_dict())
        self._write_realtime_trade(trade.to_dict())
        logger.info(
            "Trade #%d: %s %s | Entry: %.2f | Exit: %.2f | P&L: $%.4f | %s",
            len(self.trades), trade.direction, self.symbol,
            trade.entry_price, trade.exit_price, pnl, trade.status
        )

        self._save_report()

    async def _simulate_paper_trade(
        self, client: DerivClient, signal: Signal, size: float
    ) -> tuple[float, str, float]:
        """Simula el resultado del paper trade usando candles LIVE futuras.

        Espera a que lleguen nuevas candles DESPUÉS de la entrada (no usa
        candles históricas que ya vio la estrategia). Simula TP/SL/time
        exit basándose en el precio real que llega via WebSocket.

        Reconnect robustness: if ticks_history returns empty prices or
        raises for ``MAX_EMPTY_TICK_RETRIES`` consecutive attempts, the
        WebSocket is almost certainly dead. Reconnect transparently and
        continue polling. Previously, empty ticks from a dead WS would
        loop silently for ``max_duration`` seconds and exit with
        ``NO_DATA`` — producing the entry = exit zombie trades
        observed on 2026-08-03 (all 8 trades exited at entry with P&L=$0).
        """
        import time
        entry_epoch = time.time()
        max_duration = signal.duration_seconds  # e.g. 900s = 15 min
        check_interval = 5  # check every 5 seconds
        elapsed = 0
        # Count consecutive empty/failed ticks responses. 3 attempts (15s of
        # silence) → WS is dead → trigger a reconnect inside the trade
        # monitoring window. Without this, the monitoring loop would burn
        # the entire max_duration polling a dead WS, then exit with
        # ``NO_DATA`` — producing the entry = exit zombie trades
        # observed on 2026-08-03 (all 8 trades exited at entry with P&L=$0).
        empty_streak = 0
        MAX_EMPTY_TICK_RETRIES = 3

        while elapsed < max_duration:
            try:
                fresh = await client.ticks_history(
                    symbol=self.symbol,
                    count=5,
                    style="ticks",
                )
                # Deriv nests tick prices under `history.prices`; a root read
                # always yields [] → silent WS-reconnect churn, NO_DATA trades.
                ticks = fresh.get("history", {}).get("prices", [])
                if ticks:
                    empty_streak = 0  # reset on success
                    # Use the latest tick price
                    current_price = float(ticks[-1])

                    # Update realtime state during trade monitoring
                    self.balance  # touch
                    self._write_realtime_state()

                    if signal.type == SignalType.LONG:
                        if current_price <= signal.stop_loss:
                            pnl = -size * (abs(signal.entry_price - signal.stop_loss) / signal.entry_price)
                            return pnl, "SL", signal.stop_loss
                        if current_price >= signal.take_profit:
                            pnl = size * (abs(signal.take_profit - signal.entry_price) / signal.entry_price)
                            return pnl, "TP", signal.take_profit

                    elif signal.type == SignalType.SHORT:
                        if current_price >= signal.stop_loss:
                            pnl = -size * (abs(signal.stop_loss - signal.entry_price) / signal.entry_price)
                            return pnl, "SL", signal.stop_loss
                        if current_price <= signal.take_profit:
                            pnl = size * (abs(signal.entry_price - signal.take_profit) / signal.entry_price)
                            return pnl, "TP", signal.take_profit
                else:
                    # Empty prices list → WS may be stale (no ticks pushed).
                    empty_streak += 1
                    logger.warning(
                        "Empty ticks during trade sim (%d/%d) at t=%ds",
                        empty_streak, MAX_EMPTY_TICK_RETRIES, elapsed,
                    )
                    if empty_streak >= MAX_EMPTY_TICK_RETRIES:
                        logger.warning(
                            "Trade sim: %d empty ticks in a row — reconnecting WS...",
                            empty_streak,
                        )
                        reconnected = await self._reconnect_or_halt(client)
                        if not reconnected:
                            logger.error(
                                "Reconnect failed during trade sim — "
                                "exiting position at entry price with NO_DATA"
                            )
                            return 0.0, "NO_DATA", signal.entry_price
                        empty_streak = 0  # reset after reconnect attempt
            except Exception as e:
                logger.warning("Tick fetch failed during trade simulation: %s", e)
                empty_streak += 1
                if empty_streak >= MAX_EMPTY_TICK_RETRIES:
                    logger.warning(
                        "Trade sim: %d exceptions in a row — reconnecting WS...",
                        empty_streak,
                    )
                    reconnected = await self._reconnect_or_halt(client)
                    if not reconnected:
                        return 0.0, "NO_DATA", signal.entry_price
                    empty_streak = 0

            await asyncio.sleep(check_interval)
            elapsed += check_interval

        # Time exit — use current price from latest tick
        try:
            fresh = await client.ticks_history(
                symbol=self.symbol, count=1, style="ticks"
            )
            # Same nesting as above: history.prices, not a root `prices` key.
            ticks = fresh.get("history", {}).get("prices", [])
            if ticks:
                close = float(ticks[-1])
                if signal.type == SignalType.LONG:
                    pnl = size * ((close - signal.entry_price) / signal.entry_price)
                else:
                    pnl = size * ((signal.entry_price - close) / signal.entry_price)
                return pnl, "TIME", close
        except Exception:
            pass

        return 0.0, "NO_DATA", signal.entry_price

    def _check_daily_rollover(self) -> None:
        """Verifica si cambió el día UTC → genera reporte del día anterior."""
        now = datetime.now(timezone.utc)
        today = now.date()
        if today > self.last_reset_date:
            logger.info("Nuevo día UTC detectado: %s (anterior: %s)", today, self.last_reset_date)
            self._generate_daily_report()
            # Reset daily counters
            self.last_reset_date = today
            self.starting_balance_daily = self.balance
            self.today_trades = []

    def _generate_daily_report(self) -> None:
        """Genera el reporte diario usando DailyReporter y envía a Telegram."""
        yesterday = self.last_reset_date.strftime("%Y-%m-%d")
        logger.info("Generando reporte diario para %s (%d trades)...", yesterday, len(self.today_trades))

        self.daily_reporter.generate_report(
            date=yesterday,
            starting_balance=self.starting_balance_daily,
            ending_balance=self.balance,
            trades=self.today_trades,
            circuit_breaker_status=self.circuit_breaker.status(),
            risk_report=self.risk_manager.daily_report(),
        )

    def _save_report(self) -> None:
        """Guarda el reporte de paper trading en JSON."""
        wins = sum(1 for t in self.trades if t.pnl > 0)
        losses = len(self.trades) - wins
        total_pnl = sum(t.pnl for t in self.trades)
        win_rate = wins / len(self.trades) if self.trades else 0

        report = {
            "mode": "paper",
            "symbol": self.symbol,
            "strategy_name": self.strategy_name,
            "strategy_class": self.strategy.__class__.__name__,
            "starting_balance": self.starting_balance,
            "current_balance": self.balance,
            "total_trades": len(self.trades),
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 4),
            "total_pnl": round(total_pnl, 4),
            "circuit_breaker_status": self.circuit_breaker.status(),
            "risk_report": self.risk_manager.daily_report(),
            "allocator_state": self.allocator.get_state(),
            "trades": [t.to_dict() for t in self.trades],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "score_threshold": self.score_threshold,
        }

        report_file = self.report_dir / f"paper_trading_report_{self.strategy_name}_{self.symbol}.json"
        with open(report_file, "w") as f:
            json.dump(report, f, indent=2, default=str)
        logger.info("Paper trading report saved to %s", report_file)

# ─── Process-level entry point (consumed by ``src/main.py``) ───────────────────
#
# ``main.py`` historically imported a standalone ``run_paper_trading`` coroutine
# from this module. The engine was refactored into ``PaperTradingEngine.run`` but
# the convenience wrapper was never (re)added, so ``python -m src.main paper``
# crashed with ``ImportError: cannot import name 'run_paper_trading'`` and the
# 24/7 supervisor (``scripts/paper_247.py``) fell into a crash-loop. This wrapper
# restores the contract: build a ``DerivClient`` from the project config, connect,
# run the engine, and disconnect cleanly. The supervisor then restarts on exit.


async def run_paper_trading(
    symbol: str = "RB100",
    max_trades: int = 30,
    strategy_name: str = "auto",
    execution_mode: str = "contract",
    score_threshold: float | None = None,
) -> None:
    """Run a paper-trading session on the Deriv demo account.

    Builds a :class:`DerivClient` from ``DerivConfig.from_yaml()`` (which reads
    ``.env``/``secrets.yaml``), connects, instantiates a
    :class:`PaperTradingEngine` for ``(symbol, max_trades, strategy_name)``,
    runs it to completion (max trades, circuit-breaker halt, or WS loss), and
    disconnects the client. Re-raises any error after attempting a clean
    disconnect.

    Args:
        symbol: Deriv synthetic symbol to trade (default ``"RB100"``).
        max_trades: Stop after this many trades (default 30).
        strategy_name: Strategy registry key (``breakout``, ``volatility``,
            ``confluence``, ``step_index``, ``drift_boom_crash``) or
            ``"auto"`` to resolve from the symbol's instrument family.
        execution_mode: ``"contract"`` (real binary contracts on demo) or
            ``"simulated"`` (local TP/SL simulation, legacy).
        score_threshold: Umbral de score explícito. Si es ``None``, cada
            estrategia usa su propio umbral configurado.
    """
    config = DerivConfig.from_yaml()
    client = DerivClient(config)
    engine_kwargs: dict = {
        "symbol": symbol,
        "max_trades": max_trades,
        "strategy_name": strategy_name,
        "execution_mode": execution_mode,
    }
    if score_threshold is not None:
        engine_kwargs["score_threshold"] = float(score_threshold)
    engine = PaperTradingEngine(**engine_kwargs)
    try:
        await client.connect()
        logger.info("Paper trading client connected (account=%s)", config.account_id)
        await engine.run(client)
    except Exception:
        logger.exception("Paper trading session failed; disconnecting client.")
        raise
    finally:
        try:
            await client.disconnect()
        except Exception:
            logger.debug("Client disconnect raised during cleanup; ignoring.", exc_info=True)


__all__ = [
    "PaperTrade",
    "PaperTradingEngine",
    "run_paper_trading",
    "_auto_resolve_strategy",
]