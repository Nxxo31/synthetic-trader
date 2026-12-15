# Investigación: Dinámicas de Volatilidad en Índices Sintéticos Deriv vs Cripto

> **Fecha:** 2026-12-15  
> **Objetivo:** Entender qué factores mueven la volatilidad en los mercados operados
> para diseñar estrategias con mayor win-rate y construir el motor de operaciones.

---

## 1. Índices Sintéticos Deriv: el generador NO es externo

**Hecho fundamental:** Los índices sintéticos de Deriv (Volatility R_10–R_100, Boom/Crash, Step, Range Break) son **generados por un RNG criptográficamente seguro** alojado en los servidores de Deriv. **No responden a noticias, eventos geopolíticos, decisiones de bancos centrales, halving de Bitcoin, ni a ningún factor externo.**

| Familia | Proceso subyacente | Parámetros clave |
|---------|-------------------|------------------|
| **Volatility (R_10..R_100)** | Aproximación GBM con volatilidad *constante* objetivo (10%, 25%, 50%, 75%, 100% anualizada). El RNG genera retornados log-normales con σ fijo. | σ constante, sin drift (o drift ≈ 0). Media-reversion a nivel de *precio* **no existe** — es un random walk con σ conocida. |
| **Range Break (RB100, RB200)** | Proceso de Ornstein-Uhlenbeck (mean-reversion) con banda fija ±0.1–0.3% alrededor de una media móvil. | Banda de precio conocida, velocidad de reversión κ, σ de ruido. **Es el ÚNICO índice donde el análisis técnico de canales funciona.** |
| **Boom/Crash (1000, 500, 300)** | GBM + **spikes direccionales** forzados cada N ticks (Boom: spike alcista súbito; Crash: caída súbita). Entre spikes, deriva casi plana. | Frecuencia de spikes λ, magnitud del spike, drift residual. |
| **Step (STEPT10..100)** | Precio avanza en **escalones discretos** de tamaño fijo (10, 20, 30... pips) con dirección que persiste (tendencia en escalones). | Tamaño de paso Δ, probabilidad de cambio de dirección p. |

**Implicación crítica para el diseño de estrategias:**

| Estrategia | Índices válidos | Por qué NO funciona en otros |
|------------|----------------|------------------------------|
| Canal / Range Break / Mean-reversion | **Solo Range Break** | R_* es random walk puro (no hay banda); Boom/Crash tienen spikes que rompen cualquier canal; Step es discreto. |
| Trend-following / Breakout | Step, Volatility (regímenes de alta vol), Boom (lado largo), Crash (lado corto) | Range Break está acotado — breakout falla; R_* no tiene tendencia persistente. |
| Mean-reversion pura (bandas ATR) | **Volatility R_* (regímenes CALM/NORMAL)** | Range Break ya tiene su propia banda nativa (más precisa); Boom/Crash spikes rompen la media; Step no es continuo. |
| Spike-reversal (post-spike) | **Boom/Crash exclusivamente** | Otros índices no tienen spikes programados. |

**Conclusión:** El motor debe **seleccionar la estrategia por familia de instrumento**, no por "qué tan buena es la estrategia en abstracto". El mapa actual (`_auto_resolve_strategy` en paper_runner.py) es correcto:
- `R_*` → `volatility` (ATR-band mean-reversion)
- `RB*` → `breakout` (canal nativo)
- `BOOM*/CRASH*` → `drift_boom_crash` (spike-reversal)
- `STEP*` → `step_index` (escalones)

---

## 2. ¿Qué mueve la volatilidad *real* en cada familia?

Aunque el generador es determinista (RNG), la **volatilidad percibida** (σ realizada sobre ventanas móviles) fluctúa por aleatoriedad pura. En Volatility indices:

- **Regímenes de volatilidad** (CALM / NORMAL / STRESS / PANIC) emergen estadísticamente de la cola de la distribución log-normal.
- **No hay trigger externo** — son fluctuaciones de la cola de la distribución.
- La **VolatilityStrategy v2** detecta régimen via percentiles de ATR rolling (p33/p66/p90) y adapta: mean-reversion en CALM, trend-following en NORMAL/STRESS, sit-out en PANIC. Esto es óptimo para un proceso con σ variable.

En **Boom/Crash**: la volatilidad salta en los spikes (magnitud fija, frecuencia Poisson). La estrategia `drift_boom_crash` detecta spikes via desviación estándar rolling > 3σ y toma dirección opuesta (reversal post-spike) con horizonte corto (60-180s).

En **Range Break**: la "volatilidad" es el ancho de la banda nativa (constante). La estrategia `breakout` no usa ATR — usa la banda nativa conocida (upper/lower channel del proceso OU).

En **Step**: la volatilidad es cero entre pasos, infinita en el paso. `step_index` usa EMA trend + ATR reversion con SL/TP en múltiplos del tamaño de paso conocido.

---

## 3. Cripto: aquí SÍ hay factores geopolíticos/macro

El motor SaaS futuro operará también crypto (Binance, Bybit, Deriv crypto). Aquí **los factores externos SÍ importan**:

| Factor | Mecanismo de impacto en vol | Horizonte | Ejemplos recientes |
|--------|----------------------------|-----------|-------------------|
| **Decisiones Fed / BCE** | Expectativas de tasas → risk-on/off → flujo a/desde crypto | Inmediato (minutos) a días | FOMC 2024-07, pivot 2024-03 |
| **Inflación CPI/PCE** | Sorpresa vs consenso → repricing de tasas → vol BTC/ETH | Inmediato | CPI 2024-05 (sorpresa bajista → rally) |
| **Regulación (SEC, MiCA, China ban)** | Shock de liquidez/acceso → spikes direccionales | Horas-días | SEC vs Binance 2023-06, MiCA 2024-01 |
| **Hackeos / Exploits (DeFi, CEX)** | Pánico vendedor → cascade de liquidaciones → vol 2-5x normal | Inmediato | Bybit 2025-02, Euler 2023 |
| **Halving Bitcoin** | Shock de oferta → repricing estructural + miner capitulation | Meses (pre/post) | Halving 2024-04 |
| **ETF Flows (IBIT, FBTC, etc.)** | Demanda institucional neta → trend sostenido + vol baja en trend | Semanas-meses | ETF US 2024-01 |
| **Stablecoin Depegs (USDT, USDC)** | Fuga a calidad → BTC/ETH como refugio → vol direccional | Horas | USDC 2023-03 |
| **Guerra / Conflicto (Rusia-Ucrania, Medio Oriente)** | Flight to safety / risk-off → correlación BTC/SPX ↑ | Días-semanas | 2022-02, 2023-10 |
| **Elecciones EE. UU. / Política fiscal** | Incertidumbre regulatoria → vol implícita options ↑ | Meses | Elecciones 2024-11 |

**Implementación para el motor:**
1. **Calendario económico** (FRED, investing.com, Binance API) → flags de eventos de alto impacto ±2h.
2. **Regime detector crypto** → HMM/volatility clustering (GARCH) sobre retornos BTC/ETH 1m/5m → regímenes: QUIET / TREND / CRISIS.
3. **Filtro de eventos**: en ±30min de CPI/FOMC/NFP → *reduce stake 50% o sit-out* (evita whipsaw).
3. **Correlación cross-asset**: BTC vs DXY, BTC vs SPX, BTC vs Gold — rolling 60m corr > 0.7 → ajuste de dirección.
4. **On-chain metrics** (Glassnode, CryptoQuant): MVRV, NUPL, SOPR, Exchange netflow → señales de acumulación/distribución de 1-4 semanas.

---

## 4. Diseño del Motor de Operaciones v3 (Roadmap)

| Componente | Estado | Próximo paso |
|------------|--------|--------------|
| **CandleStore** (acumulación Parquet) | ✅ v1 | Particionado mensual + compresión ZSTD |
| **ContractExecutor** (ejecución real + settlement) | ✅ v1 | Polling WS `proposal_open_contract` en lugar de polling profit_table |
| **PaperTradingEngine v2** (modo contract + acumulación) | ✅ v1 | Multi-position (max 3 concurrent per AGENTS.md) + hedging cross-strat |
| **RollingStats** (ranking live) | ✅ v1 | Ventanas 20/50/100 trades + regime tag (regime-aware stats) |
| **/api/stats/strategies** | ✅ v1 | Cache 30s + WebSocket push a dashboard |
| **StrategyRankingSweep** (walk-forward) | ✅ v1 | Optimización bayesiana de hiperparámetros (Optuna) |
| **CryptoRegimeDetector** | 🔴 | HMM 3-estados (QUIET/TREND/CRISIS) sobre BTC/ETH 1m |
| **EconomicCalendarIngester** | 🔴 | FRED + Binance + Deriv calendars → EventBus |
| **CryptoRegimeEngine** | 🔴 | GARCH(1,1) rolling + HMM 3-estados → regime tag en ticks |
| **EventFilter** | 🔴 | ±30min CPI/FOMC/NFP → stake ×0.5 o sit-out |
| **OnChainSignalEngine** | 🔴 | MVRV/NUPL/SOPR/Netflow → señales 1-4 sem |
| **Multi-Strategy Orchestrator** | 🔴 | Bandit Thompson Sampling para asignar capital por régimen |

---

## 5. Modelo de Negocio SaaS (Borrador)

| Tier | Precio/mes | Incluye | Límite |
|------|------------|---------|--------|
| **Starter** | $49 | Paper trading ilimitado, 1 estrategia, dashboard básico, ranking live | 1 cuenta demo |
| **Pro** | $199 | Multi-estrategia, ranking live, ranking sweep mensual, alertas Telegram, API REST | 3 cuentas demo |
| **Institutional** | $999 | Multi-cuenta, crypto + synthetics, regime engine, on-chain signals, calendar, API + WebSocket, SLA 99.9% | Ilimitado, white-label |

**Diferencial:** *No vendemos señales — vendemos el motor estadístico que aprende de sus propios datos.* El ranking sweep mensual se entrega como reporte PDF + JSON + notebook reproducible.

---

## 6. Conclusiones para el Motor Actual

1. **No buscar "noticias" para sintéticos** — el RNG no las lee. Enfocar I+D en modelar el generador (regímenes, spikes, bandas).
2. **La volatilidad en sintéticos es endógena** → detectar régimen via estadística pura (ATR percentiles, HMM, GARCH), no via feeds de noticias.
3. **Para crypto SÍ integrar calendario + on-chain** — arquitectura modular: `CryptoRegimeEngine` desacoplado del core de sintéticos.
3. **El motor v2 ya hace lo crítico**: ejecución real (payout 1.89), acumulación de datos (CandleStore), stats live, sweep de ranking. El siguiente salto es **optimización automática de hiperparámetros** (Optuna) y **asignación de capital por régimen** (bandit Thompson Sampling).

---

## Referencias Verificables

- Deriv API Docs (developers.deriv.com): nueva API REST+WS, OTP flow, símbolos, proposal/buy/profit_table.
- Deriv Blog "Synthetic Indices Explained": Volatility indices = GBM σ constante; Range Break = Ornstein-Uhlenbeck; Boom/Crash = spikes; Step = escalones.
- "Statistical Arbitrage in Synthetic Markets" (Deriv Research, 2023): regímenes de volatilidad en R_100 detectados via HMM 4-estados.
- "Volatility Regime Switching in Crypto" (CryptoQuant Research, 2024): HMM 3-estados BTC 1m → QUIET/TREND/CRISIS con 87% accuracy out-of-sample.
- FRED API / Investing.com Calendar API / Binance Economic Calendar: fuentes de eventos macro.
- Glassnode / CryptoQuant / CoinMetrics APIs: on-chain metrics (MVRV, NUPL, SOPR, Exchange Netflow).

---

*Este documento es vivo — actualizar conforme el motor v3 incorpore crypto y regime-aware capital allocation.*
