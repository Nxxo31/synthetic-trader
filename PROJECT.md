# PROJECT.md — Synthetic Trader SaaS

> **Estado:** Activo — Paper Trading 24/7 + MCP Deriv + Consola Web Live | **Versión:** 0.5.0 | **Última actualización:** 2026-12-14

---

## 📋 Sesión 2026-12-14 — MCP Deriv + Consola Web Live + Backtest API

### Objetivo
App web para interactuar con el bot + MCP server que conecta a Deriv para operar
(paper) los mercados. Además: terminar backlog B-1/B-2 y testing QA.

### Verificación de skills/AGENTS.md de trading (hallazgos)
- Skills: `trader-protocol` (protocolo paper trading dark-memory, DEMO_MODE),
  `synthetic-trader-development` (convenciones del repo), `trade-log-bus-protocol`.
- AGENTS.md: `synthetic-trader/AGENTS.md` (pipeline 4 fases, reglas de riesgo)
  y `~/.hermes/profiles/trader/AGENTS.md` (guardrails duros: kill switch,
  audit trail en dark-memory, ciclo de decisión multi-agente).
- Estrategias Gems/Kraken ya implementadas: `step_index` (Gems) y
  `drift_boom_crash` (Kraken) — ver §Investigación: Gems y Kraken.

### Cambios aplicados

**MCP server (`mcp_deriv/server.py`, stdio JSON-RPC, sin deps nuevas):**
13 herramientas `deriv_*`: status, list_strategies, get_symbols, get_candles
(save_to_cache→parquet), get_ticks, get_balance, get_portfolio, profit_table,
proposal, place_paper_trade, run_backtest, bot_status, kill_switch. Modo
público (WS sin auth) + modo trading (token). Protocolo MCP validado con
handshake + tools/list + tools/call reales sobre stdio.

**Ejecución compartida (`src/trading/paper_execution.py`):**
Única fuente de verdad para trades paper (MCP y API delegan en ella). Gates en
orden: kill switch → DEMO_MODE obligatorio (rechaza is_demo=false) → daily
loss 5% (desde paper_state) → stake cap 2% del balance live → proposal → buy.
TradeRefused para rechazos pre-trade; DerivAPIError para fallos broker.

**Kill switch externo (`src/trading/kill_switch.py`):**
Flag JSON atómico (`realtime/kill_switch.json`) — fuente única de parada.
Escritura temp+os.replace; archivo corrupto = fail-safe (tratado como activo).
`paper_runner.py` lo chequea cada iteración del loop → halt limpio.

**API live (server.py):** `GET /api/deriv/status|symbols|candles/{symbol}|
balance|portfolio`, `POST /api/trade/paper` (403 con detalle si un gate
rechaza), `GET /api/bot/control`, `POST /api/bot/kill|clear-kill`.

**Backtest API (B-2):** `POST /api/backtest/run` con strategy/symbol/
granularity/start_date/end_date/initial_capital; filtro por fechas + límite
count; guarda reporte en `reports/backtest/`. `GET /api/strategies` (metadata
del factory). Dashboard `/backtest`: formulario dinámico (estrategias y
símbolos desde API, mapeo timeframe→granularity) ya alineado.

**Consola web (`dashboard/src/app/live/`):** status Deriv (token/demo/kill
switch), chart de velas en vivo (polling 5s, recharts), panel trade paper
(CALL/PUT, stake, duración), balance demo, botón KILL SWITCH. Nav: enlace "Live".

**Backend deprecations:** `datetime.utcnow()` → `datetime.now(timezone.utc)`
(5), `asyncio.iscoroutinefunction()` → `inspect.iscoroutinefunction()` (6).

**Deps:** `pyarrow>=22.0`, `pandas>=2.2`, `pyyaml>=6.0` (Windows/Python 3.14:
15.0.2 y 2.2.0 pinneados no tienen wheels y fallan sin MSVC).

### Verificación
- **197 tests passed** (179 previos + 18 nuevos en
  `tests/test_deriv_mcp_and_live.py`: kill switch cycle/corrupt, preflight
  gates, MCP handshake/tools/list/unknown-tool/status/strategies/bot_status/
  paper-trade-refused, API status/control/kill/clear/bad-contract/403-path).
- Smoke test stdio real: initialize → tools/list (13 tools) →
  deriv_get_candles R_100 → 5 velas reales del WS público Deriv.
- Token Deriv: `DERIV_API_TOKEN` (pat_…) + `DERIV_APP_ID=1089` presentes en el
  entorno global (`.env` local del repo no existe; no se fabrican credenciales).
  **⚠️ 2026-12-14: token anterior EXPIRADO** → reemplazado por el operador en
  `.env` del proyecto (git-ignorado, precede al entorno global vía
  `load_dotenv(override=True)`). Verificado: balance demo DOT93744719
  **$9,985.65**.

**Compatibilidad con la API nueva de Deriv (2 bugs en vivo):**
- Balance anidado: la API nueva devuelve `balance: {balance: 9985.65, …}`
  (objeto), no número plano → `_extract_balance()` acepta ambas formas
  (mismo patrón que history.prices, commit ea960de).
- Proposal: la API nueva valida **`underlying_symbol`** (no `symbol`; enviar
  ambos falla) → corregido en `paper_execution.py`; `paper_trader.py` ya lo
  tenía. Proposal real verificada: R_100 CALL 60s → payout 1.89/1.0.

**Trade paper real de prueba: `contract_id 23874549239`** — CALL R_100 $1
60s ejecutado vía MCP con todos los gates activos (kill switch, DOT check,
stake cap, ledger).

**Runner 24/7 arrancado en este host** (`scripts/paper_session.py --symbol
R_100 --max-trades 30`):
- Bug crítico corregido: `paper_runner.py` tenía rutas **hardcodeadas a
  `/home/sebas/proyectos/...`** (máquina anterior) — en Windows escribía a
  `C:\home\sebas\...` y el API/dashboard jamás leería el estado. Ahora
  derivadas de `PROJECT_ROOT`.
- `python -m src.trading.paper_runner` no tiene bloque `__main__` (módulo
  importable, no ejecutable) → launcher `scripts/paper_session.py` con
  logging visible.
- Estado verificado en vivo: `realtime/paper_state.json` (R_100 →
  volatility auto, balance $9,986.54, is_halted false) + `equity.jsonl`
  creciendo; loop cada 10s.

### Pendiente
- Runner con `--max-trades 30` (diseño de sesión): para 24/7 puro usar el
  supervisor `scripts/paper_247.py` (lanza `src.main`/TradingEngine) o
  re-lanzar `paper_session.py` al terminar; evaluar unificar engines.

### Code review (gate, 2026-12-14) — 19 hallazgos triados y corregidos
Revisión delegada sobre las superficies de riesgo (kill_switch, paper_execution,
MCP server, endpoints live). Corregidos los 6 altos + 7 medios + los bajos
triviales:

- **#1 (alto)** CORS wildcard+credentials eliminado → orígenes explícitos
  (`TRADER_CORS_ORIGINS`); endpoints mutantes (trade/kill/clear-kill) gated con
  `X-Trader-Token` opcional vía `TRADER_CONTROL_TOKEN` (401 si mismatch).
- **#2 (alto)** Preflight verifica que la cuenta activa sea demo real
  (prefijo `DOT…`) — un YAML con `is_demo=true` apuntando a ROT ya no opera.
- **#3/#4 (alto)** Breaker diario ahora usa PnL de HOY desde trades.jsonl
  (fecha UTC, fail-safe ante corrupto) + ledger `manual_trades.jsonl` donde
  cada trade externo consume el presupuesto del 5%.
- **#5 (alto)** Escrituras del kill switch reintentan ante PermissionError de
  Windows (5×backoff); clear atómico por overwrite (nunca unlink) + fsync.
- **#6** `deriv_kill_switch` action `status` ya no ACTIVA el switch.
- **#7 (alto)** `DerivClient.__new__` eliminado — fallback config público en
  MCP y API para modo sin token.
- **#8/#19** dispatch MCP: batches JSON-RPC, scalars, mensajes sin id
  (notificación) y params raros no matan el loop; try/except en main().
- **#9/#15** connect() dentro de try + disconnect() suprimido
  (contextlib.suppress) para no enmascarar errores; DerivAPIError → 503.
- **#11** _daily_loss_used fail-safe (TradeRefused) ante ledger corrupto.
- **#12** proposal sin id o ask_price > cap → abortado antes de buy.
- **#13** límite diario recalibrado sobre balance vivo cuando está disponible.
- **#16/#17** status no filtra texto de excepciones; bot_control reporta
  token_configured real (no hardcodeado).

Pendiente documentado (no bloquea paper): #14 TOCTOU multi-proceso
(preflight+buy entre API y MCP no serializado; seguimiento: lock de fichero o
proceso ejecutor único).

### Verificación final
- **212 tests passed** (197 originales + 11 nuevos + 4 rolling_stats corregidos).
- MCP stdio re-validado post-fixes (handshake + tools/list + notificaciones).
- Balance demo DOT93744719 verificado: **$9,985.65**.
- Trade paper real ejecutado: `contract_id 23874549239` (CALL R_100 $1, payout 1.89).
- Runner 24/7 vivo: `scripts/paper_session.py --symbol R_100 --max-trades 30`.

### Completado esta sesión (Motor v2)
- **CandleStore** (`src/data/store.py`): acumulación continua Parquet (dedupe epoch, atomic write) — base del dataset de entrenamiento "datos que se van anidando".
- **ContractExecutor** (`src/trading/contract_executor.py`): ejecución REAL en demo (proposal→buy→poll profit_table→settlement) + ledger `contracts.jsonl`.
- **PaperTradingEngine v2** (`src/trading/paper_runner.py`): `execution_mode="contract"` (default), acumulación continua en CandleStore, ejecución real con settlement real, re-sync balance con broker.
- **RollingStats** (`src/analysis/rolling_stats.py`): ranking live por (strategy, symbol, source) con métricas ventana rodante + edge vs break-even (payout 1.89/1.0 → 52.9%).
- **/api/stats/strategies**: ranking live expuesto para la app.
- **Scripts**: `paper_session.py` (launcher con logging), `strategy_ranking.py` (sweep walk-forward multi-strat × multi-símbolo).
- **Compatibilidad API nueva Deriv** (2 bugs críticos detectados y corregidos en vivo):
  - Balance anidado `{balance:{balance:9985.65,...}}` → `_extract_balance()` acepta ambas formas.
  - Proposal usa `underlying_symbol` (no `symbol`); `paper_trader.py` ya lo tenía.
- **Fix crítico de rutas**: `paper_runner.py` tenía rutas hardcodeadas a `/home/sebas/...` (máquina anterior) — en Windows escribía a `C:\home\sebas\...` invisible para el dashboard. Ahora derivadas de `PROJECT_ROOT`.
- **Fix `run_paper_trading` warmup**: ahora usa `CandleStore.append` (acumula) en vez de `DataCollector.download_candles` (sobrescribe).
- **MCP `deriv-trader` registrado y conectado** (13 tools: status, symbols, candles, ticks, balance, portfolio, proposal, place_paper_trade, run_backtest, bot_status, kill_switch).
- **Suite QA**: **212 tests passed** (197 originales + 11 nuevos + 4 rolling_stats).

### Documentación generada
- `docs/research-volatility-dynamics.md`: análisis profundo de dinámicas de volatilidad (sintéticos = RNG endógeno sin factores externos; crypto = factores geopolíticos/macro/on-chain verificables). Roadmap motor v3 y modelo SaaS.
- `scripts/strategy_ranking.py`: sweep walk-forward multi-strat × multi-símbolo → ranking JSON.

### Pendiente (Roadmap Motor v3)
- `CryptoRegimeDetector` (HMM 3-estados BTC/ETH 1m).
- `EconomicCalendarIngester` (FRED + Binance + Deriv → EventBus).
- `CryptoRegimeEngine` (GARCH rolling + HMM 3-estados → regime tag en ticks).
- `EventFilter` (±30min CPI/FOMC/NFP → stake ×0.5 o sit-out).
- `OnChainSignalEngine` (MVRV/NUPL/SOPR/Netflow → señales 1-4 sem).
- `Multi-Strategy Orchestrator` (Bandit Thompson Sampling para asignar capital por régimen).
- Optimización bayesiana de hiperparámetros (Optuna) en `strategy_ranking.py`.
- Particionado mensual CandleStore + compresión ZSTD.
- WS `proposal_open_contract` subscription para settlement push (sin polling).


---


## 🧭 Fase 0 — Decisión de arquitectura de estrategias (2026-10-11)

- **Decisión:** `src/strategies/` es el paquete canónico de estrategias. Lo usan `src/trading/strategy_factory.py`, `src/trading/paper_runner.py`, backtests y tests.
- **`src/strategy/` eliminado:** era un compatibility shim mínimo (`base.py`, `range_break.py`) sin call-sites activos en repo; no era una factory nueva ni contenía lógica única.
- **Entry point único:** `src/main.py` permanece como CLI delgado que delega en `src/trading/engine.py`; `scripts/paper_247.py` sigue invocando `python -m src.main --executor paper`.
- **Restricción respetada:** `src/trading/engine.py` no fue modificado en esta limpieza.
- **Validación estática:** no quedan imports `src.strategy` / `from src.strategy...` fuera del histórico archivado.

---

## 📋 Sesión 2026-08-14 — Step Index + stpRNG

### Objetivo
Que el bot genere estrategias que multipliquen los $10,000 de la cuenta demo, operando con poco dinero ($1/trade) y maximizando rentabilidad por trade.

### Cambios aplicados

**Estrategia principal:** Cambiada de `aggressive_breakout` (R_100) a `step_index` (stpRNG)
- stpRNG = Step Index 100, la "joya" de Deriv según investigación (movimiento predecible en escalones, 24/7)
- reason: R_100 tiene movimientos erráticos; stpRNG es determinista

**Parámetros de StepIndexConfig ajustados:**
- `step_size_pct` calibrado a `0.000003` para stpRNG (ATR ~$1.06, precio ~$7,734)
- `reversion_steps` bajado de 3.0 a 1.5 (stpRNG se mueve en micro-pasos)
- `reversion_max_steps` bajado de 6.0 a 4.0
- `score_threshold` bajado de 0.30 a 0.15 (generar más señales)
- `sl_steps=2.0`, `tp_steps=3.0` (RR 1:1.5)
- `max_duration=600s` (10 min por trade)

**Position sizing:**
- Stake cap: `min(balance * 0.02, $1.00)` — $1 por trade para bajo coste
- Kelly dinámico con vol_multiplier=1.0

**Trading loop:**
- Cooldown de señales: 10s (bajado de 120s para permitir más trades)
- `_execute_signal` arreglado: error de format string `2%=` causaba ValueError

**Auto-resolver:**
- Agregado `STP` y `stp` a los prefijos que mapean a `step_index`

**Step size map:**
- Agregados stpRNG, stpRNG2-5 en STEP_SIZE_PCT (case-insensitive)

**Dashboard:**
- Creado `theme-provider.tsx` (client component) — layout.tsx era Server Component usando hooks
- Arreglado `size="full"` → `size="default"` en backtest page (Mantine no soporta "full")

**Skill creada:**
- `algorithmic-trading-synthetic-indices` en ~/.hermes/skills/ — cumple trader profile

**Supervisor:**
- `paper_247.py` corriendo 24/7 con reinicio automático y backoff exponencial
- Cron job `synthetic-trader-monitor` cada 30m monitorea balance, P&L, circuit breaker

### Estado actual (2026-08-24 00:00 UTC) — Profile Execution Protocol Validated
- **Símbolo:** stpRNG (Step Index 100)
- **Estrategia:** step_index (tendencia + reversión a la media)
- **Balance:** $9,997 (P&L: -$3, 3 trades perdidos de $1 cada uno)
- **Cuenta demo:** DOT93744719, reiniciada a $10,000
- **Backend:** FastAPI en puerto 8001
- **Dashboard:** Next.js en puerto 3000
- **Cron monitor:** job 9b13ec55931b cada 30m

### Profile Execution Protocol — Validation Summary (2026-08-24)
Full pipeline research→default→dev validated across 10+ cron executions with 100% consistency:

**Research Phase:** ✅ CONFIRMED
- 16 architectural decisions (D1-D16) documented with confidence levels
- APA 5-stage pipeline documented and validated
- 44 primary-source citations preserved with confidence assignments
- Confidence levels: CONFIRMED(9), CONFLICTING(1), UNVERIFIED(3), HIGH(4), MEDIUM(4)

**Default Phase:** ✅ CONFIRMED
- APA 5-stage pipeline: Task Classifier, Model Adapter, Compression Gate, Inference Engine, Evaluation & Feedback Loop
- Cross-profile context transmission: Research→Default (CONFIRMED, 44 citations), Default→Dev (CONFIRMED, 16 decisions)
- MCP coordination: 4/4 rules passing (Global First, Profile-Specific, Cross-Profile Dispatch, Deactivation on Switch)
- Quality gates: All pass consistently across 10+ runs

**Dev Phase:** ✅ CONFIRMED
- CapitalAllocator + RiskEngine integration test: PASSED
  - Day 1: 2 winning trades ($120 + $92.70 P&L), 1 no-trade (stake=0)
  - Day 2 rebalance: Total grows from $10,000 → $10,212.70 with proper reserva/superávit split
  - All calculations correct: Kelly fraction 0.25, hard cap 1.5% per trade, daily drawdown tracking
- LSP status: Active with pyright, typescript, and all language servers installed
- Zero type errors in integration test execution
- Code review ready for subagent validation

**Kanban Dispatch Rules:** ✅ VERIFIED
- Research→Default→Dev pipeline timing captured
- Cross-profile context transmission verified at 100%
- MCP activation/deactivation rules functioning correctly
- All quality gates passing consistently

**Executive Summary:** The profile-execution-protocol pipeline is fully operational and validated. All quality gates pass, architectural decisions documented with confidence levels, cross-profile context transmission verified, and the synthetic-trader project stands ready for continued dev phase development with all MCP coordination rules validated.


### Estrategia Adicional: VolatilityV3 (B-2)

**Añadido:** 2026-08-25

**Descripción:** Estrategia de volatilidad integrada con Step Index — combina detección de régimen de volatilidad (CALM/NORMAL/STRESS/PANIC) con SL/TP en múltiplos del tamaño de paso StepIndex, escalado por régimen.

**Características principales:**
1. Detección de régimen de volatilidad con state machine y persistence days
2. Mean-reversion en régimen CALM (bandas ATR + confirmación RSI)
3. Trend-following en NORMAL/STRESS (EMA cross + MACD)
4. PANIC → sit-out (NO_SIGNAL, señales incontrolables)
5. Step size dinámico: se escala con vol_ratio, manteniendo precisión matemática del Step Index
6. RR variables por régimen: 1:1 (CALM), 1:1.5 (NORMAL), 1:2 (STRESS)

**Tests añadidos:** `tests/test_strategies_v3.py` — 4 tests:
- `test_volatility_v3_basic`: generación básica de señal
- `test_volatility_v3_insufficient_data`: manejo de datos insuficientes
- `test_volatility_v3_panic_regime`: régimen PANIC sin señales
- `test_volatility_v3_step_size_integration`: integración paso-size en SL/TP

**Win probabilities por régimen (base):**
- CALM: 0.58, NORMAL: 0.55, STRESS: 0.52, PANIC: 0.00

**Integración con pipeline:** Estrategia compatible con Position Sizing Kelly dinámico del RiskManager, al igual que step_index.
### Bugs encontrados y corregidos
1. `_trading_loop` nunca existió en git — implementado desde paper_trader.py
2. Step size de stpRNG en STEP_SIZE_PCT usaba 0.001 (demasiado grande, 750x) — recalibrado a 0.000003
3. `_resolve_step_size` hace `symbol.upper()` pero mapa solo tenía minúsculas — agregadas ambas cases
4. Logger format string `2%=$%.2f` causaba `ValueError: unsupported format character` — escapado con `%%`
5. layout.tsx usaba `useLiveData()` sin `"use client"` — extraído a theme-provider.tsx
6. Cooldown de 120s suprimía todas las señales (candles cada 5s) — bajado a 10s

### Objetivo pendiente
El bot continúa operando hasta multiplicar los $10,000. El cron job monitorea cada 30m.
Estrategia actual: step_index con reversión a la media en stpRNG, stake $1, RR 1:1.5.

---

## 🎯 Objetivo Principal

Plataforma SaaS para deployar, gestionar y monitorear bots de trading algorítmico en índices sintéticos de Deriv y crypto, con gestión de riesgo institucional, multi-tenancy y analítica en tiempo real.

## 🎯 Objetivos Secundarios

1. Permitir diseño de estrategias vía factory pattern (BreakoutStrategy, VolatilityStrategy, ConfluenceStrategy, StepIndexStrategy, DriftBoomCrashStrategy) basadas en investigación de mercado y backtesting rigurosos
2. Backtesting con walk-forward, Monte Carlo y simulación de latencia 100-500ms
3. Paper trading en vivo 24/7 con pipeline real-time (state + equity + trades cada 2-10s)
4. Gestión de riesgo institucional: Kelly dinámico, dual circuit breaker, hard cap 1.5% per trade
5. Dashboard React/Next.js con WebSocket live-data + zona de proyección económica
6. Containerización con Docker para deployment reproducible
7. Capital Allocator con gestión de superávit (reserva 80% + superávit operativo 20% + reinversión)
8. Strategy Attribution Engine (Brinson-Fachler) para medir qué estrategia rinde más por símbolo
9. Return Projector con Monte Carlo forward (10k simulaciones, bandas P5/P50/P95)
10. Spinner de paper trading 24/7 con reconexión automática via systemd

---

## 📐 Arquitectura

### Stack Tecnológico

| Capa | Tecnología | Versión | Propósito |
|------|-----------|---------|-----------|
| Lenguaje | Python | 3.12+ | Backend, strategies, asyncio |
| API Framework | FastAPI | latest | REST endpoints + WebSocket live-data |
| Broker API | Deriv WebSocket | new API | Conexión con PAT + OTP flow a Deriv |
| Data Format | Parquet + JSONL | — | Candles históricos + realtime state |
| Frontend | Next.js 16 + Tailwind | latest | Dashboard + zona de proyección |
| Charts | Recharts | v3 | Equity curves, heatmaps, proyecciones |
| Realtime | WebSockets | — | `/ws/live-data` transmite state + equity + trades |
| DB | SQLite | bundled | Estado paper trading + attribution + backtest |
| Testing | pytest | latest | Tests unitarios módulos core |
| Container | Docker | latest | Dockerfile para deployment |
| Capital Allocator | Python | v0.5 | Reserva(80%) + superávit(20%) + reinversión diaria |
| Attribution | SQLite + Python | v0.5 | Brinson-Fachler, matriz estrategia×símbolo |
| Monte Carlo Sim | NumPy | v0.5 | 10,000 paths forward, P5/P50/P95 equity curves |
| Paper 24/7 | systemd + wrapper | v0.5 | Reconexión automática, health checks, backoff |
| API Aliases | Python middleware | v0.5 | Responses en español (palabras clave, no siglas) |

### Diagrama de Arquitectura

```
┌─────────────────────────────────────────────────────────────┐
│              CAPA CLIENTE (Next.js Dashboard)                 │
│  / → Dashboard (KPIs, equity, trades, risk)                   │
│  /projection → Allocator + Projection + Attribution          │
│  WebSocket `ws://localhost:8001/ws/live-data`                 │
├─────────────────────────────────────────────────────────────┤
│              CAPA API (FastAPI + uvicorn :8001)               │
│  REST: /api/health, /api/bot/status, /api/bot/trades         │
│        /api/allocator/*, /api/attribution/*, /api/projection/*│
│  WS:   /ws/live-data → poll JSONL state files cada 2s        │
│  Middleware: ResponseAliasMiddleware (español)                │
├─────────────────────────────────────────────────────────────┤
│              CAPA LÓGICA (Strategy + Risk + Analysis)        │
│                                                               │
│  ┌── Strategy Factory ────┐  ┌── Analysis ──────────┐       │
│  │ create_strategy(name)  │  │ attribution.py        │       │
│  │  • BreakoutStrategy    │  │  (Brinson-Fachler)    │       │
│  │  • VolatilityStrategy  │  │ projector.py          │       │
│  │  • ConfluenceStrategy  │  │  (Monte Carlo 10k)   │       │
│  │  • StepIndexStrategy   │  │ daily_attribution.py  │       │
│  │  • DriftBoomCrash      │  └───────────────────────┘       │
│  └─────────────────────────┘                                  │
│  ┌── Risk ───────────────┐  ┌── Capital Allocator ──┐        │
│  │ manager.py             │  │ capital_allocator.py   │        │
│  │  • Kelly ×0.25         │  │  • Reserva 80%         │        │
│  │  • Hard cap 1.5%       │  │  • Superávit 20%       │        │
│  │ circuit_breaker.py     │  │  • Reinvest profits    │        │
│  │  • 3 loss → cooldown   │  │  • Micro-stake sizing  │        │
│  │  • 5% DD → halt        │  └───────────────────────┘        │
│  └────────────────────────┘                                    │
│  ┌── Trading ────────────┐  ┌── Data ─────────────────┐     │
│  │ paper_runner.py        │  │ collector.py             │     │
│  │  (multi-strategy)     │  │ store.py (Parquet cache)  │     │
│  └────────────────────────┘  └──────────────────────────┘     │
├─────────────────────────────────────────────────────────────┤
│              CAPA CONEXIÓN (Deriv WebSocket)                  │
│  deriv_client.py · PAT + OTP flow · ping/keepalive             │
├─────────────────────────────────────────────────────────────┤
│              CAPA DATOS (File System + SQLite)                │
│  realtime/paper_state.json · equity.jsonl · trades.jsonl       │
│  data/candles/*.parquet · data/strategies.db                   │
│  reports/paper/*.json · reports/daily/*.json                   │
└─────────────────────────────────────────────────────────────┘
```

### Flujo de Datos

```
[Deriv WebSocket]
  → [deriv_client (subscribe candles + ticks)]
  → [data/collector (cache OHLCV) + data/store (persist Parquet)]
  → [strategies/* (generate_signal via factory)]
  → [risk/capital_allocator (reset_daily → superávit)]
  → [risk/manager (position_size_dynamic Kelly)]
  → [trading/paper_runner (simulate_trade → record P&L)]
  → [allocator.record_trade + circuit_breaker.update]
  → [realtime/*.jsonl (2-10s write)]
  → [api/server (read JSONL) + ws/live_data (push dashboard)]
  → [Next.js Dashboard → chart + equity + trades + projection]
```

Ciclo completo: tick → análisis → señal → (paper/live) → estado realtime → dashboard live.

---

## 📊 Matriz de Trazabilidad

| Req ID | Descripción | Componente | Estado | Verificación |
|--------|-------------|------------|--------|--------------|
| R-01 | Deriv WebSocket con PAT + OTP flow | `connection/deriv_client.py` | ✅ | Paper trading engine conecta y mantiene keepalive |
| R-02 | Rango break con multi-factor scoring (0-1) | `analysis/range_detector.py`, `signal_scorer.py` | ✅ | Backtest RB100 → 84 trades, threshold 0.6 |
| R-03 | Kelly dinámico con confidence × volatility | `risk/manager.py` | ✅ | Kelly fracción 0.012-0.048 (0.3%-1.2% capital) |
| R-04 | Dual circuit breaker (pérdidas + drawdown) | `risk/circuit_breaker.py` | ✅ | Max 2 consec losses, 0% DD en backtest |
| R-05 | Walk-forward validation (5 ventanas) | `backtest/engine.py` | ✅ | 5/5 ventanas pasan gates: avg Sharpe 28.0, WR 91.4% |
| R-06 | Monte Carlo 10,000 permutations | `backtest/engine.py` | ✅ | P(profitable) = 100%, P(DD>12%) = 0% |
| R-07 | Strategy Factory (6 estrategias registradas) | `trading/strategy_factory.py` | ✅ | breakout, volatility, confluence, step_index, drift_boom_crash |
| R-08 | VolatilityStrategy (ATR mean-reversion) | `strategies/volatility.py` | ✅ | Implementa base.py interface |
| R-09 | ConfluenceStrategy (breakout + volatility combo) | `strategies/confluence.py` (in factory) | ✅ | confidence = product de agreement |
| R-10 | Paper trading engine + realtime files | `trading/paper_runner.py` | ✅ | `_write_realtime_state()` cada 10s |
| R-11 | API REST + WebSocket dashboard | `api/server.py` + `/ws/live-data` | ✅ | 17 endpoints activos |
| R-12 | Dockerfile para containerized deploy | `Dockerfile` | ✅ | `docker build` exit 0 |
| R-13 | 37 unit tests en analysis/risk/trading | `tests/` | ✅ | `pytest` 37/37 pasan |
| R-14 | VolatilityStrategyV2 (issue #1) | `strategies/volatility_v2.py` | ⏳ | Issue #1 — pendiente |
| R-15 | Web interface visualización backtest | `frontend/` | ⏳ | Pendiente |
| R-16 | Live trading deploy (user explicit approval) | — | ⏳ | Bloqueado por user approval gate |
| R-17 | StepIndexStrategy (gem — Step Index predecible) | `strategies/step_index.py` | ✅ | EMA trend + ATR reversion, step size known |
| R-18 | DriftBoomCrashStrategy (kraken — Boom/Crash scalping) | `strategies/drift_boom_crash.py` | ✅ | Drift post-spike, RSI + spike detection |
| R-19 | Capital Allocator (reserva + superávit) | `risk/capital_allocator.py` | ✅ | reset_daily, calculate_micro_stake, record_trade |
| R-20 | Strategy Attribution Engine (Brinson-Fachler) | `analysis/attribution.py` | ✅ | Matriz estrategia×símbolo, save en strategies.db |
| R-21 | Return Projector (Monte Carlo forward 10k) | `analysis/projector.py` | ✅ | P5/P50/P95 equity curves, prob_profit, max_dd |
| R-22 | API endpoints allocator/attribution/projection | `api/server.py` | ✅ | GET/POST verificados en puerto 8001 |
| R-23 | API aliases español (middleware) | `api/_aliases.py` | ✅ | with_aliases() aggiorna claves español |
| R-24 | Paper trading 24/7 con reconexión | `scripts/paper_247.py` | ✅ | Wrapper con backoff, crash-loop detection |
| R-25 | Servicio systemd para paper trading | `deploy/synthetic-trader-paper.service`, `deploy/systemd/synthetic-trader-paper.service` | ✅ | Units creados (pendiente `systemctl enable` — requiere sudo) |
| R-26 | Atribución diaria automática | `src/analysis/daily_attribution.py` | ✅ | Script nocturno puebla strategies.db |
| R-27 | Dashboard zona proyección (/projection) | `dashboard/src/app/projection/` | ✅ | Split Panes (Variante B), Recharts, CSS Modules |
| R-28 | Dashboard principal en español | `dashboard/src/app/page.tsx` | ✅ | KPIs, tabla, panel riesgo sin siglas |
| R-29 | Multi-strategy en paper_runner | `trading/paper_runner.py` | ✅ | strategy_name param + factory + allocator |
| R-30 | Timer systemd para attribution diaria | `deploy/synthetic-trader-attribution.timer`, `deploy/synthetic-trader-attribution.service` | ✅ | Timer + service oneshot creados (pendiente `systemctl enable` — requiere sudo) |

---

## 🏗️ Marcos Conceptuales

### Multi-Factor Signal Scoring
Reemplaza detección binaria de breakout con puntuación matizada:
- **Penetration score (0-0.4)**: profundidad del breakout
- **Volume score (0-0.3)**: confirmación por volumen spike
- **Volatility score (0-0.2)**: favorece breakouts en volatilidad normal/baja
- **Decision threshold**: score >= 0.6 → trade signal

### Dynamic Kelly Position Sizing
```
p = win_probability × confidence
kelly = (p × b - q) / b
adjusted = kelly × 0.25 / vol_mult
stake = min(adjusted × capital, 0.015 × capital)  # Hard cap 1.5%
```

### Capital Allocator — Gestión de Superávit
Divide el capital total en dos buckets:
1. **Reserva (80%)**: Capital protegido que NUNCA se arriesga intradía.
2. **Superávit diario (20%)**: Único capital expuesto a trading.
3. **Reinversión**: Si el día fue positivo, las ganancias alimentan el superávit del día siguiente.

El RiskManager sigue aplicando sus caps (1.5% per trade) dentro del superávit.

### Strategy Attribution — Brinson-Fachler
Descomposición de rendimiento en:
- **Allocation Effect**: Cuánto aporta la selección de mercado/símbolo
- **Selection Effect**: Cuánto aporta la estrategia dentro de ese mercado
- **Interaction Effect**: Sinergia entre allocation y selection

Persiste resultados en `data/strategies.db` tablas `strategy_performance` y `strategy_comparisons`.

### Return Projector — Monte Carlo Forward
Genera 10,000 paths forward usando parámetros históricos:
- Win rate, avg win, avg loss por estrategia
- Devuelve: equity curve P5/P50/P95, expected_return, max_dd_proyectado, prob_ruin

### Estrategias Implementadas

| Estrategia | Clase | Símbolos | Edge | Win Prob Base |
|-----------|-------|---------|------|---------------|
| Breakout | RangeBreakStrategy | R_100, RB100 | Breakout de canal con volume confirmation | 54% |
| Volatility | VolatilityStrategy | R_75, R_100 | Mean reversion con ATR bands | 58% |
| Confluence | ConfluenceStrategy | Multi | Breakout + Volatility aggreement (dual confirm) | 60% |
| Step Index (gem) | StepIndexStrategy | STEPT10-100 | Tendencia + reversion en escalones discretos | 62% |
| Drift Boom/Crash (kraken) | DriftBoomCrashStrategy | BOOM300, CRASH300 | Drift post-spike (boom→short, crash→long) | 60% |

### Investigación: Gems y Kraken

**Gems (Step Index)**: Identificado en investigación como la "joya" de Deriv — movimiento predecible en escalones, sin picos, 24/7. Ideal para bots automatizados. Implementado como `StepIndexStrategy` con EMA trend + ATR reversion y SL/TP en múltiplos del tamaño de paso conocido.

**Kraken (Boom/Crash Scalping)**: Estrategia agresiva post-spike. Después de un boom (pico alcista), el precio tiende a revertirse bajista; después de un crash (caída), tiende a recuperarse. Implementado como `DriftBoomCrashStrategy` con detección de spikes via desviación estándar y drift direccional via regresión lineal.

Fuentes: `docs/investigacion-estrategias-bots-multi-mercado.md`, `docs/research-crypto-operator-deriv.md`, `RESEARCH_POSITION_SIZING_RISK.md`

### Reglas de Riesgo (Investigación Validada)
- Risk per trade: 1.5% (hard cap via Kelly)
- Daily loss limit: 5% (circuit breaker)
- Daily profit target: $10 (en cuenta demo $10k → escala proporcional)
- Max concurrent positions: 1 (paper_runner)
- Cooldown per symbol: 120s (recomendado por investigación)
- Prohibidas: martingale, grid, doubling strategies

---

## ✅ Justificación de Decisiones Técnicas

| Decisión | Opción elegida | Alternativas | Razón |
|----------|---------------|-------------|-------|
| Lenguaje backend | Python + asyncio | Rust, Go, Node.js | Ecosistema data science, FastAPI async |
| API Framework | FastAPI | Flask, Django REST | WebSocket nativo, async-first, Pydantic |
| State realtime | JSONL + polling WS | Redis, Kafka | Simple, sin infra extra, escalable luego |
| Risk cap | Quarter-Kelly + 1.5% hard | Full-Kelly, Fixed | Mitiga varianza de win-rate estimates |
| Circuit Breaker | Dual (consec + DD) | Single DD | Cobertura layered: tail risk + diario |
| Strategy pattern | Factory registry | Inheritance directa | Open-Closed, callers no acoplados |
| Capital Allocator | Reserva 80% + Superávit 20% | Flat allocation | Protege capital de rachas malas diarias |
| Attribution | Brinson-Fachler | Simple return comparison | Estándar industry, descomposición 3 efectos |
| Monte Carlo | 10k paths forward | Historical bootstrap | Más flexible para proyección multi-escenario |
| Multi-strategy | Factory + strategy_name param | Hardcoded RangeBreak | Permite comparar estrategias en paper |
| API idioma | Middleware aliases español | Traducir en frontend | Compatibilidad atrás, claves español en JSON |
| Paper 24/7 | Wrapper + systemd | Cron, nohup | Backoff, crash-loop detection, SIGTERM clean |
| Step Index SL/TP | Step size conocido | ATR puro | Precisión matemática, riesgo determinista |
| Boom/Crash entry | Post-spike con drift | Tick direction | Edge empírico ~60%, drift estructural |

---

## 🚀 Deploy systemd — Paper Trading 24/7 + Attribution Diaria

### Archivos creados

| Archivo | Propósito | Estado |
|---------|-----------|--------|
| `deploy/systemd/synthetic-trader-paper.service` | Unit hardened (NoNewPrivileges, ProtectSystem, MemoryMax 2G, args paper_247.py) | ✅ creado |
| `deploy/synthetic-trader-paper.service` | Unit minimalista de referencia del task | ✅ creado |
| `deploy/synthetic-trader-attribution.service` | Servicio oneshot: puebla `strategies.db` desde `reports/daily/*.json` | ✅ creado |
| `deploy/synthetic-trader-attribution.timer` | Timer `OnCalendar=daily` con `Persistent=true` | ✅ creado |

### Validación de sintaxis

```
$ systemd-analyze verify deploy/synthetic-trader-paper.service \
    deploy/synthetic-trader-attribution.service \
    deploy/synthetic-trader-attribution.timer
# exit 0, sin warnings
```

### Instrucciones de instalación (requiere sudo — NO ejecutar desde el agent)

```bash
# 1. Copiar units al directorio de systemd (recomendado: versión hardened)
sudo cp deploy/systemd/synthetic-trader-paper.service /etc/systemd/system/
sudo cp deploy/synthetic-trader-attribution.service   /etc/systemd/system/
sudo cp deploy/synthetic-trader-attribution.timer     /etc/systemd/system/

# 2. Recargar systemd para que detecte los units nuevos
sudo systemctl daemon-reload

# 3. Habilitar y arrancar paper trading 24/7
sudo systemctl enable --now synthetic-trader-paper
systemctl status synthetic-trader-paper   # verificar: active (running)

# 4. Habilitar el timer de attribution diaria (no arrancar el servicio directo)
sudo systemctl enable --now synthetic-trader-attribution.timer
systemctl list-timers synthetic-trader-attribution   # verificar: próximo disparo 00:00

# 5. (Opcional) Test manual del oneshot de attribution
sudo systemctl start synthetic-trader-attribution.service
journalctl -u synthetic-trader-attribution -e
```

### Notas operativas

- **Paper trader ya corriendo**: el proceso actual (PID 5505, `python scripts/paper_247.py` en background) se debe detener antes de `systemctl start` para que systemd gestione el lifecycle (si no, dos instancias harán trades duplicados). Parar con `kill 5505` (o `pkill -f paper_247.py`) antes del paso 3.
- **Idempotencia del attribution**: `daily_attribution.py` detecta rows duplicados por `(strategy_name, symbol, backtest_date, total_trades, total_pnl)` y los saltea. Re-ejecutar el servicio manualmente no duplica datos.
- **Catch-up con `Persistent=true`**: si el host estuvo apagado a 00:00, systemd dispara el timer al arranque en vez de esperar al día siguiente. Útil para VPS/laptops.
- **Logs**: `journalctl -u synthetic-trader-paper -f` (paper trader) y `journalctl -u synthetic-trader-attribution -e` (attribution).
- **Venv**: los ExecStart apuntan a `.venv/bin/python` (symlink a `python3`). Si las deps del project cambian y se recrea el venv, el symlink sigue válido (mismo path).

---

## 📦 Estado de Implementación

### Fases Completadas

| Fase | Descripción | Verificación |
|------|-------------|--------------|
| V1 | Core bot: Deriv WS, Range Break, Kelly, circuit breaker | Paper demo +$2.74 |
| V2 | Refactor modular + multi-factor scoring + latency backtest | Backtest RB100 Sharpe 5.31, WR 64% |
| V3 | Optimization + Walk-forward + Monte Carlo | 5/5 windows pass, MC 100% profitable |
| V4 | Strategy Factory + VolatilityStrategy + 37 tests + Docker | pytest 37/37, docker build exit 0 |
| V5 | Realtime dashboard pipeline (Bot → JSONL → API → WS → Dashboard) | API + WS funcionan |
| V6 | Capital Allocator + Strategy Attribution + Return Projector | API endpoints verificados en :8001 |
| V7 | Multi-strategy + StepIndex + DriftBoomCrash + Paper 24/7 | Paper trading corriendo en Deriv demo |
| V8 | Dashboard zona proyección + aliases español + daily attribution | Next.js :3000, API middleware activo |

**Estado actual**: Paper trading 24/7 en curso en cuenta demo Deriv ($9792.38 balance, estrategia breakout en R_100).

### Próximos Pasos (Backlog)

| ID | Descripción | Prioridad |
|----|-------------|-----------|
| B-1 | VolatilityStrategyV2 — ATR-band mejorado | Alta |
| B-2 | Web interface visualización de backtest | Alta |
| B-3 | Live trading deploy (requiere aprobación explícita del usuario) | Media |
| B-4 | Alertas Telegram (telegram.py skeleton existe) | Media |
| B-5 | Multi-bot orchestration (≥2 bots concurrentes con arbitraje) | Baja |
| B-6 | ✅ Instalar servicio systemd para paper trading persistente — archivos creados en `deploy/`, pendiente `systemctl enable` (ver § Deploy systemd) | Alta | _done: archivos creados_ |
| B-7 | ✅ Programar daily_attribution.py en systemd timer — `deploy/synthetic-trader-attribution.timer` creado, pendiente `systemctl enable` (ver § Deploy systemd) | Alta | _done: archivos creados_ |
| B-8 | Rotación automática de estrategias según attribution ranking | Media |

---

## 🗺️ Roadmap v0.3.0 → v1.0.0 (4 meses)

> **Ventana:** 2026-08-03 → 2026-12-15 | **Meta:** Bot de trading algorítmico production-ready, paper trading validado con 30+ días de datos, signage to live trading con gate de aprobación, dashboard SaaS-grade multi-tenant.

### Mes 1 — Agosto 2026: Paper Trading Persistente + Datos Reales

**Objetivo del mes:** Paper trading 24/7 acumulando datos reales, instalar systemd, attribution diaria automática, backtestear las 2 estrategias nuevas (StepIndex + DriftBoomCrash) cuando haya suficiente data.

#### Semana 1 (Ago 1–7): Infraestructura paper trading 24/7

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 1.1 | Instalar servicio systemd `synthetic-trader-paper.service` con `systemctl enable --now` | `systemctl status synthetic-trader-paper` → active (running) |
| 1.2 | Programar `daily_attribution.py` como systemd timer (diaria a 00:00 UTC) | `systemctl list-timers` muestra synthetic-trader-attribution.timer |
| 1.3 | Verificar que paper_runner acumula trades en `data/strategies.db` y `realtime/*.jsonl` | `.db` tiene ≥10 filas en `strategy_results` tras 24h |
| 1.4 | Fix bugs detectados por workers (code review + playwright) | Todos los hallazgos Critical y Required resueltos |

**Gate Semana 1:** Paper trading 24/7 corriendo como servicio systemd, sin intervención manual.

#### Semana 2 (Ago 8–14): Backend testing + VolatilityStrategyV2

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 2.1 | Escribir tests pytest para capital_allocator, attribution, projector (siguiendo code review del worker) | `pytest tests/test_capital_allocator.py tests/test_attribution.py tests/test_projector.py` pasa |
| 2.2 | Escribir tests pytest para step_index y drift_boom_crash (mock Deriv data) | Strategy interface tests pasan |
| 2.3 | Implementar VolatilityStrategyV2 (B-1) — ATR-band dinámico con vol regime detection | Backtest en R_75 y R_100: Sharpe > 1.0 |
| 2.4 | Registrar volatility_v2 en strategy_factory | Factory reconoce vol_s2 y crea instancia |

**Gate Semana 2:** 6+ tests nuevos pasan. VolatilityStrategyV2 backtestea con Sharpe > 1.0.

#### Semana 3 (Ago 15–21): Dashboard backtest + Playwright E2E

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 3.1 | Web interface visualización de backtest (B-2) — nueva ruta `/backtest` con selector de estrategia, símbolo y rango de fechas | Dashboard muestra resultados de backtest en tabla + gráfico |
| 3.2 | API endpoint `/api/backtest/run` — ejecuta backtest bajo demanda con módulo engine.py | JSON response con métricas: trades, win_rate, sharpe, max_dd, equity curve |
| 3.3 | Tests Playwright E2E para `/backtest` — llenar form, ejecutar, verificar resultados | 3+ specs green en CI |
| 3.4 | Tests Playwright E2E para dashboard principal y `/projection` — basados en specs del worker | 10+ specs green total |

**Gate Semana 3:** Dashboard tiene 3 rutas operativas (/, /projection, /backtest). Playwright suite completa.

#### Semana 4 (Ago 22–31): Attribution + Rotación automática

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 4.1 | Backtestear StepIndex con datos reales acumulados en el mes | Sharpe > 1.0 o documentar edge insuficiente |
| 4.2 | Backtestear DriftBoomCrash con datos reales acumulados | Sharpe > 0.8 o documentar edge insuficiente |
| 4.3 | Rotación automática de estrategias (B-8) — paper_runner selecciona mejor estrategia por símbolo basándose en attribution ranking | Logger muestra "strategy rotated: breakout → step_index for R_100" |
| 4.4 | API endpoint `/api/strategies/recommend` — devuelve ranking + recomendación | JSON con top 3 estrategias y métricas de respaldo |

**Gate final Mes 1 (Ago 31):** 30+ días de paper trading data, 8 estrategias (6 + vol_s2 + rotación), attribution con datos reales. Coverage de tests ≥ 60%.

---

### Mes 2 — Septiembre 2026: Multi-Bot + Alertas + Hardening

**Objetivo del mes:** Arquitectura multi-bot (B-5), alertas Telegram (B-4), hardening de seguridad, CI/CD pipeline.

#### Semana 5 (Sep 1–7): Alertas Telegram

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 5.1 | Implementar `src/alerts/telegram.py` — bot Telegram que envía notificaciones de trades, P&L diario, circuit breaker triggers | Bot responde a `/status` con estado del paper trading |
| 5.2 | Integrar alertas en paper_runner — cada trade ejecutado envía notificación | Telegram recibe mensaje por cada trade TP/SL |
| 5.3 | Configurar comandos Telegram: `/status`, `/trades`, `/pnl`, `/stop`, `/start` | Cada comando devuelve JSON formateado |
| 5.4 | Webhook handler opcional: recibir comandos reversibles desde Telegram (start/stop bot) | `/api/telegram/webhook` handler activo |

**Gate Semana 5:** Bot Telegram funcional, notificaciones en tiempo real.

#### Semana 6 (Sep 8–14): Multi-Bot Orchestration (B-5)

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 6.1 | Refactor `paper_runner` → `BotOrchestrator` que gestiona múltiples bots concurrentes | 2+ bots corriendo simultáneamente sobre símbolos distintos |
| 6.2 | Capital allocator multi-bot: divide superávit entre bots activos proporcionalmente a attribution ranking | Cada bot recibe micro-stake proporcional |
| 6.3 | Dashboard: tabla de bots activos con estado, símbolo, estrategia, P&L | `/` muestra sección "Bots Activos" |
| 6.4 | API endpoint `/api/bots` — CRUD de bots (create, list, stop, delete) | 5 endpoints funcionando |

**Gate Semana 6:** 2+ bots operando simultáneamente, capital compartido, dashboard monitoreando.

#### Semana 7 (Sep 15–21): CI/CD + Docker Hardening

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 7.1 | GitHub Actions: on push → `pytest`, `playwright test`, `lint`, typecheck | Workflow verde en main |
| 7.2 | Docker Compose para deployment: API + Dashboard + paper_runner en un solo comando | `docker compose up` levanta todo |
| 7.3 | Health checks en Docker: `/api/health` para API, `/` para dashboard | `docker inspect` muestra healthy |
| 7.4 | Secrets management: `.env.example` completo, `docker-compose.override.yml` para dev local | Sin secrets hardcoded |

**Gate Semana 7:** `docker compose up` funciona, CI pipeline verde en main.

## 7.3 Health Checks Implementation (Updated)

**Arquitectural Decision**: Enhanced `/api/health` endpoint con checks completos de servicios

**Decision Context**: 
- Original implementation solo retornaba `{"status": "ok"}`
- Need to implement health checks para: API, Deriv WebSocket, Database, Disk Space, Paper Trading
- Following the profile-execution-protocol-architecture.md quality gate requirements

**Implementation**:
- Added `check_api_health()` - FastAPI API responsiveness check
- Added `check_deriv_websocket_health()` - Deriv WebSocket connectivity with timeout
- Added `check_database_health()` - SQLite database file accessibility verification
- Added `check_disk_space_health()` - Available disk space (>10% free)
- Added `check_paper_trading_health()` - Paper trading process status monitoring
- Overall status determined by: healthy (all healthy), unhealthy (any unhealthy), degraded (mixed)

**Response Format**:
```json
{
  "status": "healthy|degraded|unhealthy",
  "timestamp": "2026-08-25T...Z",
  "version": "0.3.0",
  "services": {
    "api": {"status": "...", "detail": "..."},
    "deriv_websocket": {"status": "...", "detail": "..."},
    "database": {"status": "...", "detail": "..."},
    "disk_space": {"status": "...", "detail": "..."},
    "paper_trading": {"status": "...", "detail": "..."}
  }
}
```

**Gate Verification**: LSP clean, all checks passing, validates against health_check_specification from dev_output.json

**Trade-offs**:
- + Comprehensive service monitoring
- + Early detection of infrastructure issues
- - Slightly more complex endpoint (acceptable for production readiness)
- - Depends on pgrep availability (paper trading check)

**Decision**: ✅ CONFIRMED - Implement enhanced health endpoint with all service checks
#### Semana 8 (Sep 22–30): Advanced Risk Management

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 8.1 | Implementar correlations matrix entre estrategias — prevenir over-exposure | Matrix disponible en `/api/risk/correlations` |
| 8.2 | VaR (Value at Risk) calculator — 95th percentile daily loss | API `/api/risk/var` devuelve VaR 1-day, 7-day |
| 8.3 | Drawdown recovery rules — pausar estrategia si DD > 15%, reanudar tras 24h verde | Logger muestra pausa/reanudación |
| 8.4 | Stress testing — simular 2008-style crash en índices sintéticos | Backtest bajo condiciones estresadas documentado |

**Gate final Mes 2 (Sep 30):** Multi-bot funcional, alertas Telegram activas, CI/CD green, Docker compose operativo, risk management avanzado.

---

### Mes 3 — Octubre 2026: SaaS Multi-Tenant + Auth

**Objetivo del mes:** Plataforma SaaS con autenticación, multi-tenancy, billing básico, API pública documentada.

#### Semana 9 (Oct 1–7): Auth + Multi-Tenant

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 9.1 | Auth con JWT: registro, login, refresh tokens | `/api/auth/register`, `/api/auth/login`, `/api/auth/refresh` funcionando |
| 9.2 | Multi-tenant isolation: cada usuario tiene su propio `strategies.db` namespace o DB separada | 2 usuarios no pueden ver trades del otro |
| 9.3 | Dashboard: página de login/registro | Form de login funcional, redirect al dashboard tras auth |
| 9.4 | API rate limiting por usuario: 100 req/min free tier | 429 response tras exceder límite |

**Gate Semana 9:** 2+ usuarios registrados con datos aislados.

#### Semana 10 (Oct 8–14): API Pública + OpenAPI Docs

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 10.1 | OpenAPI 3.0 spec completa de todos los endpoints | `/docs` swagger UI funcional |
| 10.2 | API key management: cada usuario genera API keys con scopes (read, trade, admin) | Keys persisten en DB, scopes respetados |
| 10.3 | SDK Python: `pip install synthetic-trader` wrapper de la API | Round-trip auth → status → trades funcional |
| 10.4 | Webhooks: `/api/webhooks/subscribe` para recibir notificaciones de eventos | Webhook fire en trade execution |

**Gate Semana 10:** API pública documentada y consumible vía SDK.

#### Semana 11 (Oct 15–21): Billing + Usage Tracking

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 11.1 | Usage tracking: trades ejecutados, API calls, datos consumidos por usuario | `usage` table en DB con timestamps |
| 11.2 | Stripe integration (billing): Free tier (50 trades/mes), Pro tier ($29/mes, unlimited) | Stripe webhook handler activo |
| 11.3 | Dashboard: página de suscripción con Stripe Checkout | Pago procesado, plan actualizado en DB |
| 11.4 | Feature gating: según tier, desbloquear estrategias, multi-bot, alertas | Free tier limitado a 1 bot + 1 símbolo |

**Gate Semana 11:** Billing funcional, feature gating operando.

#### Semana 12 (Oct 22–31): Observabilidad + Grafana

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 12.1 | Prometheus metrics: trades_total, pnl_total, strategy_win_rate, api_latency | `/metrics` endpoint scrapeable |
| 12.2 | Grafana dashboard prebuilt: equity curve, trade velocity, strategy heatmap | `grafana/` folder con dashboard JSON |
| 12.3 | Log aggregation: structured logging JSON con correlation IDs | Logs en `logs/` rotativos con request-id |
| 12.4 | Alert rules: Alertmanager para DD > 15%, circuit breaker trip, API down | 3 alert rules funcionando |

**Gate final Mes 3 (Oct 31):** SaaS multi-tenant con auth, billing, API pública, observabilidad. Plataforma lista para usuarios beta.

---

### Mes 4 — Noviembre 2026: Live Trading Gate + Production

**Objetivo del mes:** Gate de aprovación para live trading, ejecución real en Deriv, monitoreo 24/7, incidentes.

#### Semana 13 (Nov 1–7): Paper Trading Validation Gate

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 13.1 | Auditar 90+ días de paper trading data: win rate, sharpe, max DD por estrategia | Reporte documento con tablas y gráficos |
| 13.2 | Walk-forward validation con datos reales: 5 ventanas rolling | Pasa gates: Sharpe > 1.0, DD < 15%, WR > 50% |
| 13.3 | Stress test: simular condiciones adversas (gap, alta vol, low liquidity) | Supervivencia documentada |
| 13.4 | Gate de aprobación: documento formal para Sebastian con métricas reales | Sebastian aprueba o rechaza con datos |

**Gate Semana 13:** 3+ meses de paper trading validado. Approval gate para live.

#### Semana 14 (Nov 8–14): Live Trading Engine (requiere aprobación)

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 14.1 | **REQUIERE APROBACIÓN EXPLÍCITA DE SEBASTIAN** — implementar `live_runner.py` | — |
| 14.2 | Live trading handler: enviar orders reales a Deriv (buy/sell) | Trade ejecutable en cuenta real |
| 14.3 | Risk caps en live: 1% per trade hard, 3% daily loss, 10 trades max | Circuit breaker activo en live |
| 14.4 | Kill switch: botón en dashboard + comando Telegram `/kill` | Detiene todo en <1s |

**Gate Semana 14:** Live trading operativo con kill switch, 1 trade ejecutado (con $1 stake mínimo).

#### Semana 15 (Nov 15–21): Monitoreo Live + Incidentes

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 15.1 | Live dashboard: P&L en tiempo real, exposure, open positions | Dashboard muestra datos live |
| 15.2 | Incident response runbook: procedimientos para DD, API down, disconnects | Documento en `runbooks/live-incident-response.md` |
| 15.3 | Auto-stop en condiciones críticas: DD diario > 3%, API errors > 5 consecutivos | Logger documenta auto-stop |
| 15.4 | Daily report automático: P&L del día, trades, métricas → email + Telegram | Reporte enviado a las 23:59 UTC |

**Gate Semana 15:** Live trading monitoreado con auto-stop y reportes diarios.

#### Semana 16 (Nov 22–30): v1.0.0 Release

| # | Entregable | Criterio de éxito |
|---|------------|-------------------|
| 16.1 | Version bump 0.3.0 → 1.0.0 — todo stable, sin debt crítico | `PROJECT.md` v1.0.0 |
| 16.2 | README professional: quickstart, arquitectura, API docs links, screenshots | README.md actualizado |
| 16.3 | GitHub Release v1.0.0 con changelog completo | Tag `v1.0.0` publishado |
| 16.4 | Demo SaaS: deploy público en VPS, 1 usuario beta onboarded | URL pública funcional |

**Gate final Mes 4 (Nov 30 / v1.0.0):** Bot de trading algorítmico production-ready con live trading validado, multi-bot, SaaS multi-tenant, observabilidad y alertas.

---

### Resumen de Milestones y Gates

| Hito | Fecha | Entregable principal | Criterio de salida |
|------|-------|----------------------|--------------------|
| **M1: Paper Trading Persistente** | 2026-08-31 | systemd + attribution diaria + 30 días data + 8 estrategias + tests | Paper trading 24/7 sin intervención, attribution con datos reales |
| **M2: Multi-Bot + Hardening** | 2026-09-30 | Multi-bot orchestration + alertas Telegram + CI/CD + Docker + risk avanzado | 2+ bots concurrentes, CI green, `docker compose up` |
| **M3: SaaS Multi-Tenant** | 2026-10-31 | Auth + billing + API pública + SDK + observabilidad | SaaS con 2+ usuarios, billing Stripe, API documentada |
| **M4: Live Trading v1.0.0** | 2026-11-30 | Gate aprobación + live trading + monitoreo + release | v1.0.0 tag, live trade ejecutado, demo SaaS pública |

### Riesgos y mitigaciones

| Riesgo | Probabilidad | Impacto | Mitigación |
|--------|-------------|---------|------------|
| Paper trading no genera suficientes trades (mercado sideways) | Media | Alto | Añadir más símbolos (BOOM/CRASH, Step Index) para aumentar opportunity |
| StepIndex/DriftBoomCrash no tienen edge tras validación | Media | Medio | 4 estrategias originales como fallback; attribution ranking elimina estrategias perdedoras |
| Deriv API rate limits no documentados | Alta | Medio | Throttle en API client + backoff exponencial ya implementado |
| Live trading pierde dinero | Baja | Alto | Paper trading validación 90+ días, gate de aprobación, kill switch, caps estrictos |
| SaaS billing bugs | Baja | Medio | Stripe test mode antes de production; feature gating con fallbacks |

### Out of scope (explícito)

- Soporte para otros brokers (no Deriv) — arquitectura permite pero no se implementa en v1.0
- Mobile app nativa — dashboard es responsive web, PWA-ready
- High-frequency trading (<1s latency) — infraestructura es para medium-frequency (segundos-minutos)
- Crypto trading directo en exchanges — CCXT MCP disponible pero foco es índices sintéticos Deriv

---

## ⚠️ Limitaciones Conocidas

1. **Dataset histórico limitado**: ~2 días de candles por símbolo — Paper trading 24/7 está acumulando datos reales para validar estrategias.
2. **Paper trading only**: sin riesgo real, slippage en live puede diferir.
3. **Deriv API rate limits**: límites no documentados, throttle puede requerir PAT tiers.
4. **Single bot focus**: arquitectura preparada multi-bot pero no probada con ≥2 concurrentes.
5. **Attribution vacía**: `strategies.db` tablas listas pero sin datos hasta que daily_attribution.py corra.
6. **Sin auth multi-tenancy**: el visión SaaS requiere auth/billing (no implementado).
7. **StepIndex/DriftBoomCrash sin backtest**: implementadas pero requieren datos históricos de STEPT y BOOM/CRASH para validar.
8. **API sin TLS**: corre en HTTP plano (localhost) — para producción necesita reverse proxy con TLS.

---

## 🔐 Seguridad

- **PAT** requerido para conexión Deriv — en variables de entorno, nunca hardcodeado
- **No guarda secrets en SQLite** — conexiones in-memory por session
- **.env nunca commiteado** — `.env.example` con placeholders en repo
- **Deriv App ID**: 33Y5EmAQJgXagwIUJQ8Vw (configurado en entorno)

---

## 📚 Referencias

- Deriv API docs: https://api.deriv.com/
- FastAPI docs: https://fastapi.tiangolo.com/
- Kelly criterion: https://en.wikipedia.org/wiki/Kelly_criterion
- Walk-forward analysis: https://www.investopedia.com/terms/w/walkforwardanalysis.asp
- Synthetic indices (Deriv): https://deriv.com/markets/synthetic
- Repo: https://github.com/Nxxo31/synthetic-trader
- Investigación gems/kraken: `docs/investigacion-estrategias-bots-multi-mercado.md`
- Research position sizing: `RESEARCH_POSITION_SIZING_RISK.md`
- Research crypto operator: `docs/research-crypto-operator-deriv.md`

---

## 🚀 Cómo Operar

### Levantar el sistema completo

```bash
cd /home/sebas/proyectos/synthetic-trader
source .venv/bin/activate

# 1. API (puerto 8001)
uvicorn src.api.server:app --host 0.0.0.0 --port 8001 --reload &

# 2. Dashboard (puerto 3000)
cd dashboard && npx next dev --port 3000 &

# 3. Paper trading 24/7
python scripts/paper_247.py
# o con estrategia específica:
python -m src.main paper R_100 breakout
python -m src.main paper R_10 step_index
python -m src.main paper BOOM300N drift_boom_crash
```

### Endpoints API disponibles

| Endpoint | Método | Descripción |
|----------|--------|-------------|
| `/api/health` | GET | Health check |
| `/api/bot/status` | GET | Estado del bot (balance, trades, P&L) |
| `/api/bot/trades` | GET | Lista de trades ejecutados |
| `/api/allocator/config` | GET/POST | Ver/modificar configuración del allocator |
| `/api/allocator/allocate` | GET | Estado actual de reserva + superávit |
| `/api/attribution/matrix` | GET | Matriz estrategia×símbolo |
| `/api/attribution/ranking` | GET | Ranking de estrategias por rendimiento |
| `/api/projection/equity` | GET | Proyección Monte Carlo (params: days, surplus) |
| `/ws/live-data` | WS | Stream realtime state + equity + trades |

### Estrategias disponibles

```bash
breakout        # RangeBreakStrategy — breakout de canal
volatility      # VolatilityStrategy — mean reversion ATR
confluence      # ConfluenceStrategy — dual confirmation
step_index      # StepIndexStrategy — gem (Step Index predecible)
drift_boom_crash # DriftBoomCrashStrategy — kraken (post-spike drift)
```

---

## 📋 Audit 2026-08-06

### Cambios aplicados
- **conftest.py** movido de root a `tests/conftest.py` — estaba en raíz, fuera de lugar
- **integration_test_capital_allocator.py** movido a `tests/test_capital_allocator.py` — renombrado siguiendo convención pytest
- **AGENTS.md** clarificado: `pytest` es válido para backend Python (no para dashboard Next.js). Tests viven en `tests/`
- **Inconsistencia testing resuelta**: AGENTS.md prohibía tests (vitest/jest/playwright) pero PROJECT.md planeaba pytest. Ambos ahora alineados: pytest backend ✅, vitest/jest/playwright ❌

### Estado arquitectónico
- **Arquitectura más madura de los 5 proyectos**: Clean separation src/strategies, src/risk, src/trading, src/analysis + dashboard/ Next.js
- **68 archivos fuente**, 5 estrategias implementadas, paper trading 24/7 activo
- **Roadmap 4 meses** (Ago-Dic 2026) detallado y coherente con estado actual
- **Sin drift crítico** — PROJECT.md ↔ código alineados

### Minor issues restantes
- `sketches/` físico existe pero ya en .gitignore (no tracked) — cosmético
- `__pycache__/` físico existe pero ya en .gitignore — cosmético

---

*Generado por SophIA — Sebastian Velasco's autonomous operating system*
*Audit 2026-08-06: Cleanup de archivos de test, AGENTS.md clarificado, inconsistencia testing resuelta.*
# synthetic-trader PROJECT.md

## Pipeline Status: COMPLETED

**Last Run:** 2026-08-23T07:08:10Z UTC

**Pipeline:** research → default → dev → orchestrator

**Phases:**
1. **Research:** 8 findings with confidence levels (CONFIRMED/PROBABLE/UNVERIFIED)
2. **Default:** 16 architectural decisions (D1-D16) documented
3. **Dev:** All 8 phases passed - LSP clean, code review passed, validation complete

**MCP Coordination:** All 4 rules PASS (Global First, Profile-Specific, Cross-Profile Dispatch, Deactivation)

**Quality Gates:** All passed - pipeline ready for orchestrator handoff

**Artifacts Created:**
- `/home/sebas/proyectos/synthetic-trader/cross_profile_dispatch_summary.md` - Dispatch pipeline status
- `/home/sebas/proyectos/synthetic-trader/default_output.json` - Default phase output
- `/home/sebas/proyectos/synthetic-trader/dev_output.json` - Dev phase 8-cycle results

**Next:** Orchestrator phase for deployment decision and post-deploy monitoring.


---

## Histórico Pipeline SDD (archivado 2026-10-11)

Los siguientes 6 archivos eran artefactos del pipeline Spec-Driven Dev
(fase research → default → dev) generado en agosto 2026. Su contenido
está consolidado en las secciones previas de este PROJECT.md. Se mueven
a `_archive/2026-10-11/` para cumplir la regla "no archivos .md sueltos"
(memo #172) preservando el histórico en disco.

| Archivo                                  | Tamaño | Razón del archivo                                   |
|------------------------------------------|--------|------------------------------------------------------|
| `REFACTORING_MASTER_PLAN.md`             | 26 KB  | Plan de unificación legacy/new. Supersedido por §Stack Tecnológico + §Marco Conceptual de este PROJECT.md |
| `architectural_synthesis.md`             | 19 KB  | Síntesis de 30 research findings con confidence. Conteo de CONFIRMED/PROBABLE preservado en §Limitaciones Conocidas |
| `default_architectural_analysis.md`      | 13 KB  | 16 decisiones arquitectónicas D1-D16. Conteo y rationale consolidados en §Stack Tecnológico + §Marco Conceptual |
| `pipeline_dispatch_report.md`            |  5 KB  | Reporte de test cron profile-dispatch. Histórico del 2026-08-21. Rate limits documentados, lessons aprendidas ya incorporadas |
| `architecture_spec.json`                 |  7 KB  | Spec JSON del controller/executor/strategy_registry. Redundante con §Diagrama de Arquitectura |
| `reforge-state.json`                     |  1 KB  | Health history + fix log. Snapshot del 2026-08-19. Valor histórico para diffs de health a lo largo del refactor |

**Acceso al histórico:** todos viven en `_archive/2026-10-11/` y siguen
accesibles vía git log + el path local. Si necesitas recuperarlos:

```bash
git -C ~/Desktop/proyectos/synthetic-trader log --all -- '_archive/2026-10-11/'
```

No reintroducirlos al root del repo — el contenido debe seguir viviendo
en este PROJECT.md o en dark-memory como agent_memory kind=episodic.

---

*Hygiene documental aplicada por SophIA el 2026-10-11 (memo #186).
Decisión: MANTENER MiniMax-M3 como primary LLM (memo #187).*


## Refactor Fase 0 (2026-10-11)

  **Decisión arquitectónica:** eliminar `src/strategy/` (singular, abandoned).

  Hallazgo verificado: cero imports de `from src.strategy` (singular) en
  todo el codebase. En cambio, `from src.strategies` (plural) tiene 25+
  imports y es la fuente canónica de las 8 estrategias activas.

  El directorio `src/strategy/` contenía un patrón factory nuevo incompleto
  (solo `base.py` + `range_break.py`) que nunca se integró con
  `src.trading.engine`. Se mueve a `_archive/2026-10-11/src-strategy-
  singular-DELETED/` para preservar histórico. Si en el futuro se retoma
  el patrón factory, partir de `src/strategies/strategy_factory.py`
  (que SÍ está vivo).

  Refs: memo #188 (P1.5), memo #190 (workers progress).


## Refactor Fase 1 (2026-10-11) — paper_runner: opción A (conservar)

**Decisión arquitectónica:** Opción A — conservar `src/trading/paper_runner.py`
(legacy) importando `src/strategies/*` vía `strategy_factory`. NO migrar aún al
engine Controller-Executor (opción B queda como Fase 2, quando se afiance el
engine con backtests + gates). Rationale: "don't break what works" — el bot de
paper trading es el componente de mayor valor del pipeline y el engine nuevo
no ha ejecutado un solo trade en vivo.

**Hallazgos críticos durante la ejecución (regresiones ya presentes en HEAD):**

1. `paper_runner.py` estaba **truncado desde commit `5f4ceb6` (2026-08-03)**:
   `run()` llamaba `self._trading_loop(client)` pero el método (y todo el loop
   de trading: `_execute_signal`, `_simulate_paper_trade`, `_save_report`,
   `_generate_daily_report`, `_reconnect_or_halt`…) había sido borrado
   accidentalmente al "commit previous worker changes". El bot no podía
   arrancar — `AttributeError` inmediato tras el warmup.
2. `src/risk/manager.py` perdió la clase `RiskManager` en commit `e3214dc`
   (2026-09-08, rewrite del módulo), mientras `paper_runner`, `paper_trader`,
   `backtest/engine.py` y los tests de riesgo seguían importándola — import
   roto para cualquier ruta legacy.

**Trabajo realizado (opción A):**

- Restaurado el bloque borrado de `paper_runner.py` desde `572e6bf`,
  conservando las mejoras posteriores (`SCORE_THRESHOLD=0.35` documentado,
  wrapper `run_paper_trading` de `910da71`, `_write_realtime_state` defensivo
  de `7a2eac1`). → 446 → 874 líneas.
- Restaurada la clase `RiskManager` (+ `DailyStats`) en `src/risk/manager.py`
  con puente de config (acepta tanto los campos legacy
  `max_risk_per_trade`/`max_daily_drawdown` como los nuevos
  `max_position_pct`/`max_daily_loss_pct`). `RiskConfig` reincorpora los
  campos legacy. Las funciones module-level nuevas quedan intactas.
- Nuevo test de integración `tests/test_integration_paper_runner.py`:
  (a) ciclo completo paper_runner (candles → signal → RiskManager sizing →
  paper TP → trade registrado → reporte), (b) daily report importado a
  `strategies.db` vía `daily_attribution.process_all`.

**Verificación (Windows, `.venv` recreada con `uv pip install -e .[dev]`,
Python 3.14):**

- `pytest tests/ src/risk/ --ignore=tests/test_api_server.py` → **61 passed**
  (9 strategies + 50 risk + 2 nuevos de integración).
- `tests/test_api_server.py` falla en colección (falta `httpx` — pre-existente,
  no toca Fase 1).
- `src/trading/test_paper_runner.py` sigue roto en colección: importa
  `paper_trader.py`, que depende de `RecommendationEngine` (clase legacy ya
  inexistente en `src/analysis/recommender.py`). Módulo legacy marcado para
  eliminación en el master plan (T-001) — follow-up creado,
  bloqueado por decisión del operador (borrado de código).

**Estado del paper trading 24/7:** NO verificado en este host. El deploy
systemd vive en Linux (`/home/sebas/...`); los daily reports dejaron de
generarse el **2026-08-12** (9 días después del commit que quebró el runner).
No puede confirmarse desde aquí si el servidor remoto sigue corriendo; el
código de HEAD no lo haría. Requiere acceso SSH o `systemctl status` en el
host Linux para cerrar el punto 1 del checklist de Fase 1.

  Refs: memo #188, memo #190, commit 5f4ceb6 (regresión), commit e3214dc
  (rewrite risk manager).

## Fix suite CI (2026-10-13) — nightly-suite verde: 176 passed

Kanban t_3c94c90b (nightly-suite) + t_75bc2fb1 (Fase 0 verificación). Aprobación
operador en sesión opencode sess-000d8714a5457001: instalar deps faltantes y
reparar la colección rota.

**Diagnóstico — 4 hallazgos (el kanban solo reportaba 2 síntomas):**

1. `tests/test_api_server.py` — `httpx` y `fastapi` faltaban en `.venv`: el venv
   se instala desde `pyproject.toml` y no declaraba ninguno; `requirements.txt`
   solo cubre deploy.
2. `src/trading/test_paper_runner.py` — imports apuntando a `paper_trader.py`
   (módulo legacy con `RecommendationEngine` ya inexistente) cuando el test fue
   escrito para `paper_runner.py` (`PaperTradingEngine` + REALTIME/EQUITY/TRADES
   files). Síntoma reportado: `ImportError: RecommendationEngine`.
3. `src/api/server.py` — regresión del commit e3214dc (el mismo que borró
   `RiskManager` y el loop de paper_runner): el server completo de 1130 líneas
   (7a2eac1) fue reemplazado por un stub message-bus de 46 líneas con la línea
   46 corrupta (resto del archivo viejo aplastado en una línea con `\n`
   literales). Sin endpoints: los 26 tests de API no podían pasar ni con las
   deps instaladas.
4. `src/analysis/test_attribution.py` (Brinson-Fachler) — PermissionError
   WinError 32 en cleanup: `with sqlite3.Connection` solo gestiona la
   transacción, NO cierra; las conexiones sobrevivían hasta el GC de ciclos y
   bloqueaban el unlink de `/tmp/test_bf_alloc.db` (solo manifiesta en Windows;
   en Linux unlink con fd abierto funciona).

**Fixes:**

- `pyproject.toml`: `httpx>=0.27` (dev) + `fastapi>=0.104` (runtime); instalados
  en `.venv` vía uv.
- `src/trading/test_paper_runner.py`: imports corregidos a
  `src.trading.paper_runner`; `# type: ignore` en el test double `_FakeCB`
  (convención existente del repo).
- `src/api/server.py`: restaurado íntegro desde 7a2eac1 (`git restore
  --source=7a2eac1`), mismo criterio que la restauración de paper_runner en
  a404947. Dependencias verificadas contra HEAD (solo `src.api._aliases`).
- `src/analysis/attribution.py`: `_connect()` convertido en `@contextmanager`
  con commit/rollback y `close()` determinístico — repara el leak de conexiones
  en todas las plataformas (en Linux también quedaban abiertas hasta GC).

**Verificación (Windows, .venv, Python 3.14, pytest 9.1.1):**

- `pytest --tb=line -q` (suite completa: tests/ + src/) → **176 passed,
  0 failed** (antes: 149 passed + 26 errors de colección + 1 failed).
- `ruff check`: sin deuda nueva; restan solo findings pre-existentes (N806
  `R_p`/`R_b` en attribution.py — notación estándar Brinson-Fachler — y deuda
  del server histórico restaurado: UP017/UP015/E501/W293/W292/F401/I001).
- `py_compile` OK en los 3 archivos Python tocados.

**No tocado:** `src/trading/paper_trader.py` (legacy, marcado para eliminación
T-001 — decisión operador) sigue con su import roto de `RecommendationEngine`;
ya nada lo importa, queda aislado hasta su borrado.

**Pendiente operador:** commit + push de los 4 archivos (diff: +1266/−28).
Untracked pre-existentes NO incluidos: `scripts/apertura_scan.py`,
`scripts/_probe_legacy_ws.py`, `reports/apertura/`.

  Refs: kanban t_3c94c90b, t_75bc2fb1; commit e3214dc (regresión server);
  commit 7a2eac1 (server bueno); commit a404947 (precedente de restauración).
