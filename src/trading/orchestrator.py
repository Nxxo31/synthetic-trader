"""Strategy Orchestrator — ejecuta N estrategias paper en paralelo, evalúa performance rolling, asigna capital dinámicamente y detecta régimen de mercado."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from src.connection.deriv_client import DerivClient, DerivConfig
from src.trading.paper_runner import PaperTradingEngine, run_paper_trading

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
ORCHESTRATOR_DIR = PROJECT_ROOT / "realtime_orchestrator"
ORCHESTRATOR_DIR.mkdir(parents=True, exist_ok=True)

ALLOCATIONS_FILE = ORCHESTRATOR_DIR / "allocations.json"
REGIME_FILE = ORCHESTRATOR_DIR / "regime.json"
PERFORMANCE_FILE = ORCHESTRATOR_DIR / "performance.json"
CONFIG_FILE = PROJECT_ROOT / "config" / "orchestrator.yaml"


@dataclass
class StrategyConfig:
    id: str
    symbol: str
    family: str  # range_break, volatility, boom_crash, step_index
    strategy: str  # breakout, volatility, drift_boom_crash, aggressive_breakout, etc.
    enabled: bool = True
    max_trades: int = 50
    score_threshold: float = 0.35
    execution_mode: str = "contract"  # "contract" | "simulated"

    def __post_init__(self) -> None:
        # El score_threshold del orquestador debe GANAR sobre el default de la
        # estrategia (0.35 en varios casos). Antes se ignoraba: el runner
        # usaba el threshold propio de cada estrategia.
        self.score_threshold = float(self.score_threshold)


@dataclass
class OrchestratorConfig:
    total_capital: float = 10000.0
    min_allocation_pct: float = 0.05
    max_allocation_pct: float = 0.40
    rebalance_interval_min: int = 15
    strategies: list[StrategyConfig] = field(default_factory=list)
    regime: dict = field(default_factory=dict)


@dataclass
class StrategyMetrics:
    strategy_id: str
    symbol: str
    family: str
    sharpe_30m: float = 0.0
    sharpe_1h: float = 0.0
    sharpe_4h: float = 0.0
    win_rate_30m: float = 0.0
    win_rate_1h: float = 0.0
    pnl_per_hour: float = 0.0
    max_dd_1h: float = 0.0
    trades_count: int = 0
    composite_score: float = 0.0
    last_update: str = ""
    allocation_pct: float = 0.0


@dataclass
class RegimeState:
    regime: str  # BOOM, CRASH, RANGE, VOLATILITY, STEP, UNKNOWN
    confidence: float
    details: dict
    timestamp: str


class StrategyRunner:
    """Wrapper que ejecuta una estrategia paper en proceso aislado."""

    def __init__(self, config: StrategyConfig, orchestrator_dir: Path):
        self.config = config
        self.orchestrator_dir = orchestrator_dir
        self.state_dir = orchestrator_dir / f"strategy_{config.id}"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.process: asyncio.subprocess.Process | None = None
        self.metrics = StrategyMetrics(
            strategy_id=config.id,
            symbol=config.symbol,
            family=config.family,
        )
        self._running = False

    async def start(self, deriv_config: DerivConfig) -> None:
        """Lanza el paper trading para esta estrategia."""
        self._running = True

        # Configurar variables de entorno para aislamiento
        env = os.environ.copy()
        env["REALTIME_STATE_FILE"] = str(self.state_dir / "paper_state.json")
        env["EQUITY_FILE"] = str(self.state_dir / "equity.jsonl")
        env["TRADES_FILE"] = str(self.state_dir / "trades.jsonl")
        env["CONTRACTS_LEDGER"] = str(self.state_dir / "contracts.jsonl")
        env["KILL_FLAG_FILE"] = str(self.state_dir / "kill_switch.json")
        env["MANUAL_TRADES_FILE"] = str(self.state_dir / "manual_trades.jsonl")

        # Construir comando - usar paper_session.py que sí acepta --symbol --strategy
        cmd = [
            sys.executable, "scripts/paper_session.py",
            "--symbol", self.config.symbol,
            "--strategy", self.config.strategy,
            "--max-trades", str(self.config.max_trades),
            "--state-dir", str(self.state_dir),
            "--execution-mode", self.config.execution_mode,
            "--score-threshold", str(self.config.score_threshold),
        ]

        logger.info("Starting strategy %s: %s", self.config.id, " ".join(cmd))
        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # Task para leer stdout/stderr
        asyncio.create_task(self._log_output(self.process.stdout))
        asyncio.create_task(self._log_output(self.process.stderr))

    async def _log_output(self, stream: asyncio.StreamReader | None) -> None:
        if not stream:
            return
        try:
            async for line_bytes in stream:
                line = line_bytes.decode().rstrip()
                if line:
                    logger.info("[%s] %s", self.config.id, line)
        except Exception as e:
            logger.warning("Log output error for %s: %s", self.config.id, e)

    async def stop(self) -> None:
        self._running = False
        if self.process:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=10)
            except asyncio.TimeoutError:
                self.process.kill()
                await self.process.wait()

    def update_metrics_from_files(self) -> None:
        """Lee trades.jsonl y equity.jsonl para actualizar métricas."""
        trades_file = self.state_dir / "trades.jsonl"
        equity_file = self.state_dir / "equity.jsonl"

        if not trades_file.exists():
            return

        trades = []
        try:
            with open(trades_file) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        trades.append(json.loads(line))
        except Exception as e:
            logger.warning("Error reading trades for %s: %s", self.config.id, e)
            return

        if not trades:
            return

        # Calcular métricas básicas
        self.metrics.trades_count = len(trades)
        wins = sum(1 for t in trades if t.get("pnl", 0) > 0)
        self.metrics.win_rate_1h = wins / len(trades) if trades else 0.0
        total_pnl = sum(t.get("pnl", 0) for t in trades)
        self.metrics.pnl_per_hour = total_pnl  # simplificado

        # Score compuesto simple: win_rate * (1 + sharpe_proxy)
        # sharpe_proxy = avg_pnl / std_pnl (simplificado)
        pnls = [t.get("pnl", 0) for t in trades]
        avg_pnl = sum(pnls) / len(pnls) if pnls else 0
        std_pnl = (sum((p - avg_pnl) ** 2 for p in pnls) / len(pnls)) ** 0.5 if len(pnls) > 1 else 1
        sharpe_proxy = avg_pnl / std_pnl if std_pnl > 0 else 0

        self.metrics.sharpe_1h = max(-5, min(5, sharpe_proxy))
        self.metrics.composite_score = self.metrics.win_rate_1h * (1 + max(0, self.metrics.sharpe_1h))
        self.metrics.last_update = datetime.now(timezone.utc).isoformat()


class PerformanceEvaluator:
    """Evalúa performance de todas las estrategias y calcula scores."""

    def __init__(self, runners: dict[str, StrategyRunner]):
        self.runners = runners

    def evaluate_all(self) -> dict[str, StrategyMetrics]:
        results = {}
        for runner in self.runners.values():
            runner.update_metrics_from_files()
            results[runner.config.id] = runner.metrics
        return results

    def get_best_strategy(self, metrics: dict[str, StrategyMetrics]) -> str | None:
        """Retorna ID de la estrategia con mayor composite_score."""
        if not metrics:
            return None
        return max(metrics.items(), key=lambda x: x[1].composite_score)[0]


class RegimeDetector:
    """Detecta régimen de mercado actual analizando múltiples símbolos."""

    def __init__(self, regime_config: dict):
        self.config = regime_config

    def detect(self, candles_by_symbol: dict[str, list[dict]]) -> RegimeState:
        """
        Detecta régimen basado en características de velas.
        Retorna RegimeState con régimen, confidence y detalles.
        """
        # Por ahora implementación simplificada
        # TODO: implementar detección real usando ATR spikes, skew, channel width, etc.

        regime = "UNKNOWN"
        confidence = 0.5
        details = {}

        for symbol, candles in candles_by_symbol.items():
            if not candles:
                continue
            # Análisis básico
            closes = [c.get("close", 0) for c in candles if c.get("close")]
            if len(closes) < 20:
                continue

            # Volatilidad reciente
            returns = [(closes[i] - closes[i-1]) / closes[i-1] for i in range(1, len(closes))]
            vol = (sum(r**2 for r in returns) / len(returns)) ** 0.5 if returns else 0

            # Spike detection (boom/crash)
            max_spike = max(abs(r) for r in returns) if returns else 0
            if max_spike > self.config.get("boom_spike_threshold", 0.01):
                regime = "BOOM" if max(returns, default=0) > 0 else "CRASH"
                confidence = min(0.9, max_spike * 10)
                details[symbol] = {"max_spike": max_spike, "vol": vol}

        return RegimeState(
            regime=regime,
            confidence=confidence,
            details=details,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )


class CapitalAllocator:
    """Asigna capital a estrategias basado en Kelly + bounds + regime override."""

    def __init__(self, config: OrchestratorConfig):
        self.config = config

    def allocate(
        self,
        metrics: dict[str, StrategyMetrics],
        regime: RegimeState,
    ) -> dict[str, float]:
        """
        Retorna dict strategy_id -> allocation_pct (0-1).
        Suma total ≤ 1.0.
        """
        n = len(metrics)
        if n == 0:
            return {}

        # Base: igual peso
        base_alloc = 1.0 / n

        # Ajuste por Kelly simplificado
        allocations = {}
        for sid, m in metrics.items():
            win_rate = max(0.01, min(0.99, m.win_rate_1h))
            payoff = 1.89  # payout típico Deriv
            kelly = win_rate - (1 - win_rate) / payoff
            kelly = max(0, min(kelly, 0.5))  # cap 50%

            # Combinar base + kelly
            alloc = 0.5 * base_alloc + 0.5 * kelly

            # Bounds
            alloc = max(self.config.min_allocation_pct, min(self.config.max_allocation_pct, alloc))
            allocations[sid] = alloc

        # Regime override
        if regime.regime in ("BOOM", "CRASH"):
            # Buscar estrategia boom_crash
            for sid, m in metrics.items():
                if m.family == "boom_crash":
                    allocations[sid] = min(0.6, allocations.get(sid, 0) + 0.2)

        # Normalizar para que sume ≤ 1
        total = sum(allocations.values())
        if total > 1.0:
            for sid in allocations:
                allocations[sid] = allocations[sid] / total * 0.95

        return allocations


class StrategyOrchestrator:
    """Orquestador principal."""

    def __init__(self, config: OrchestratorConfig):
        self.config = config
        self.deriv_config = DerivConfig.from_yaml()
        self.runners: dict[str, StrategyRunner] = {}
        self.evaluator: PerformanceEvaluator = PerformanceEvaluator({})
        self.regime_detector = RegimeDetector(config.regime)
        self.allocator = CapitalAllocator(config)
        self._running = False
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        logger.info("Starting Strategy Orchestrator with %d strategies", len(self.config.strategies))

        # Crear runners
        for strat_config in self.config.strategies:
            if not strat_config.enabled:
                continue
            runner = StrategyRunner(strat_config, ORCHESTRATOR_DIR)
            self.runners[strat_config.id] = runner

        self.evaluator = PerformanceEvaluator(self.runners)

        # Iniciar todas las estrategias
        for runner in self.runners.values():
            await runner.start(self.deriv_config)

        self._running = True

        # Tasks de background
        self._tasks = [
            asyncio.create_task(self._rebalance_loop()),
            asyncio.create_task(self._regime_loop()),
            asyncio.create_task(self._metrics_loop()),
            asyncio.create_task(self._heartbeat_loop()),
        ]

        logger.info("Orchestrator started")

    async def stop(self) -> None:
        logger.info("Stopping orchestrator...")
        self._running = False

        for task in self._tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        for runner in self.runners.values():
            await runner.stop()

        logger.info("Orchestrator stopped")

    async def _rebalance_loop(self) -> None:
        while self._running:
            try:
                await self._rebalance()
            except Exception as e:
                logger.error("Rebalance error: %s", e)
            await asyncio.sleep(self.config.rebalance_interval_min * 60)

    async def _rebalance(self) -> None:
        metrics = self.evaluator.evaluate_all()
        regime = await self._get_current_regime()
        allocations = self.allocator.allocate(metrics, regime)

        # Guardar allocations
        alloc_data = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "regime": asdict(regime),
            "allocations": allocations,
            "metrics": {sid: asdict(m) for sid, m in metrics.items()},
        }
        with open(ALLOCATIONS_FILE, "w") as f:
            json.dump(alloc_data, f, indent=2)

        # Actualizar allocation_pct en metrics
        for sid, alloc in allocations.items():
            if sid in metrics:
                metrics[sid].allocation_pct = alloc

        logger.info("Rebalanced: %s", {k: f"{v:.1%}" for k, v in allocations.items()})

    async def _get_current_regime(self) -> RegimeState:
        """Detecta el régimen con velas reales descargadas del broker.

        Usa un cliente Deriv dedicado (público) para no interferir con las
        conexiones autenticadas de los runners hijos. El detector se alimenta
        de los símbolos monitoring definidos en la config.
        """
        symbols = self.config.regime.get("monitor_symbols") or []
        if not symbols:
            return RegimeState(
                regime="UNKNOWN",
                confidence=0.0,
                details={},
                timestamp=datetime.now(timezone.utc).isoformat(),
            )

        candles_by_symbol: dict[str, list[dict]] = {}
        client = DerivClient(DerivConfig.from_yaml())
        try:
            await client.connect_public()
            for symbol in symbols:
                try:
                    resp = await client.ticks_history(
                        symbol=symbol, count=200, style="candles", granularity=60
                    )
                    candles_by_symbol[symbol] = resp.get("candles", [])
                except Exception as e:
                    logger.warning("Regime: no se pudieron bajar velas de %s: %s", symbol, e)
        except Exception as e:
            logger.warning("Regime: fallo de conexión pública: %s", e)
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

        if not candles_by_symbol:
            return RegimeState(
                regime="UNKNOWN",
                confidence=0.0,
                details={},
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
        return self.regime_detector.detect(candles_by_symbol)

    async def _regime_loop(self) -> None:
        while self._running:
            try:
                regime = await self._get_current_regime()
                with open(REGIME_FILE, "w") as f:
                    json.dump(asdict(regime), f, indent=2)
            except Exception as e:
                logger.error("Regime loop error: %s", e)
            await asyncio.sleep(60)  # cada minuto

    async def _metrics_loop(self) -> None:
        while self._running:
            try:
                metrics = self.evaluator.evaluate_all()
                with open(PERFORMANCE_FILE, "w") as f:
                    json.dump({sid: asdict(m) for sid, m in metrics.items()}, f, indent=2)
            except Exception as e:
                logger.error("Metrics loop error: %s", e)
            await asyncio.sleep(30)  # cada 30s

    async def _heartbeat_loop(self) -> None:
        while self._running:
            try:
                # Verificar que runners siguen vivos
                for sid, runner in self.runners.items():
                    if runner.process and runner.process.returncode is not None:
                        logger.warning("Strategy %s died (code=%s), restarting...", sid, runner.process.returncode)
                        await runner.start(self.deriv_config)
            except Exception as e:
                logger.error("Heartbeat error: %s", e)
            await asyncio.sleep(30)


def load_config(path: Path = CONFIG_FILE) -> OrchestratorConfig:
    """Carga configuración desde YAML."""
    if not path.exists():
        # Config por defecto
        return OrchestratorConfig(
            total_capital=10000.0,
            min_allocation_pct=0.05,
            max_allocation_pct=0.40,
            rebalance_interval_min=15,
            strategies=[
                StrategyConfig("rb_breakout", "RB100", "range_break", "breakout"),
                StrategyConfig("r100_vol", "R_100", "volatility", "volatility"),
                StrategyConfig("boom_drift", "BOOM1000", "boom_crash", "drift_boom_crash"),
                StrategyConfig("crash_drift", "CRASH1000", "boom_crash", "drift_boom_crash"),
                StrategyConfig("rb200_aggressive", "RB200", "range_break", "aggressive_breakout"),
            ],
            regime={
                "boom_spike_threshold": 0.01,
                "crash_spike_threshold": -0.01,
                "range_channel_max_pct": 0.001,
                "volatility_atr_ratio_min": 1.3,
            },
        )

    with open(path) as f:
        data = yaml.safe_load(f)

    orch = data.get("orchestrator", {})
    strategies = []
    for s in orch.get("strategies", []):
        strategies.append(StrategyConfig(
            id=s["id"],
            symbol=s["symbol"],
            family=s["family"],
            strategy=s["strategy"],
            enabled=s.get("enabled", True),
            max_trades=s.get("max_trades", 50),
            score_threshold=s.get("score_threshold", 0.35),
            execution_mode=s.get("execution_mode", "contract"),
        ))

    return OrchestratorConfig(
        total_capital=orch.get("total_capital", 10000.0),
        min_allocation_pct=orch.get("min_allocation_pct", 0.05),
        max_allocation_pct=orch.get("max_allocation_pct", 0.40),
        rebalance_interval_min=orch.get("rebalance_interval_min", 15),
        strategies=strategies,
        regime=orch.get("regime", {}),
    )


async def run_orchestrator(config_path: Path = CONFIG_FILE) -> None:
    """Entry point para CLI."""
    config = load_config(config_path)
    orchestrator = StrategyOrchestrator(config)

    # Signal handlers (no Windows)
    if sys.platform != "win32":
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(orchestrator.stop()))

    try:
        await orchestrator.start()
        # Mantener vivo hasta stop
        while orchestrator._running:
            await asyncio.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        await orchestrator.stop()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    asyncio.run(run_orchestrator())