"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  Area,
  CartesianGrid,
  ComposedChart,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { API_BASE } from "@/lib/api";
import styles from "./live.module.css";

/**
 * Live trading console — interact with the bot in real time:
 *  - Deriv connection status (token / demo account / kill switch)
 *  - Live candle chart (public WS data via backend, 5s polling)
 *  - Paper trade panel (CALL/PUT, kill switch + risk caps enforced server-side)
 *  - Demo balance + open positions
 */

interface Candle {
  epoch: number;
  open: number;
  high: number;
  low: number;
  close: number;
}

interface DerivStatus {
  token_configured: boolean;
  account?: string;
  is_demo?: boolean;
  mode: string;
  kill_switch: { active: boolean; reason?: string };
}

interface SymbolInfo {
  symbol: string;
  display_name: string;
  market: string;
  exchange_is_open?: number | boolean;
}

interface TradeResult {
  trade: string;
  contract_id?: number;
  buy_price?: number;
  payout?: number;
  longcode?: string;
  balance_before?: number;
}

interface BalanceResp {
  balance?: number;
  currency?: string;
  account?: string;
  demo?: boolean;
}

const GRANULARITIES = [
  { value: 60, label: "1m" },
  { value: 300, label: "5m" },
  { value: 900, label: "15m" },
  { value: 3600, label: "1h" },
];

// Synthetic indices + crypto defaults (full list via /api/deriv/symbols)
const DEFAULT_SYMBOLS = [
  "R_10", "R_25", "R_50", "R_75", "R_100",
  "RB100", "BOOM1000", "CRASH1000", "STPRNG", "STEPT10",
];

export default function LivePage() {
  // Status
  const [status, setStatus] = useState<DerivStatus | null>(null);
  const [symbols, setSymbols] = useState<string[]>(DEFAULT_SYMBOLS);

  // Chart
  const [symbol, setSymbol] = useState("R_100");
  const [granularity, setGranularity] = useState(60);
  const [candles, setCandles] = useState<Candle[]>([]);
  const [chartError, setChartError] = useState<string | null>(null);

  // Trading
  const [stake, setStake] = useState("1.00");
  const [duration, setDuration] = useState("60");
  const [durationUnit, setDurationUnit] = useState("s");
  const [balance, setBalance] = useState<BalanceResp | null>(null);
  const [lastTrade, setLastTrade] = useState<TradeResult | null>(null);
  const [tradeMsg, setTradeMsg] = useState<{ text: string; kind: "ok" | "err" | "info" } | null>(null);
  const [placing, setPlacing] = useState(false);

  const tradingEnabled = status?.token_configured && !status?.kill_switch?.active;
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // Status + symbols on mount
  useEffect(() => {
    (async () => {
      try {
        const r = await fetch(`${API_BASE}/api/deriv/status`, { cache: "no-store" });
        setStatus(await r.json());
      } catch {
        setStatus(null);
      }
      try {
        const r = await fetch(`${API_BASE}/api/deriv/symbols`, { cache: "no-store" });
        const data = await r.json();
        if (Array.isArray(data) && data.length > 0) {
          // Prefer synthetics + crypto for the selector
          const filtered = data.filter(
            (s: SymbolInfo) =>
              s.market?.includes("synthetic") || s.market?.includes("cryptocurrency")
          );
          setSymbols(filtered.map((s: SymbolInfo) => s.symbol).slice(0, 60));
        }
      } catch {
        /* keep defaults */
      }
    })();
  }, []);

  // Candle polling (5s)
  const fetchCandles = useCallback(async () => {
    try {
      const r = await fetch(
        `${API_BASE}/api/deriv/candles/${symbol}?granularity=${granularity}&count=120`,
        { cache: "no-store" }
      );
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const data = await r.json();
      if (Array.isArray(data) && data.length > 0) {
        setCandles(data);
        setChartError(null);
      }
    } catch (e) {
      setChartError(e instanceof Error ? e.message : "Error de conexión");
    }
  }, [symbol, granularity]);

  useEffect(() => {
    fetchCandles();
    if (pollRef.current) clearInterval(pollRef.current);
    pollRef.current = setInterval(fetchCandles, 5000);
    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
    };
  }, [fetchCandles]);

  // Balance when trading enabled
  useEffect(() => {
    if (!status?.token_configured) return;
    (async () => {
      try {
        const r = await fetch(`${API_BASE}/api/deriv/balance`, { cache: "no-store" });
        if (r.ok) setBalance(await r.json());
      } catch {
        /* balance optional */
      }
    })();
  }, [status?.token_configured, lastTrade]);

  const placeTrade = async (contractType: "CALL" | "PUT") => {
    setPlacing(true);
    setTradeMsg(null);
    try {
      const r = await fetch(`${API_BASE}/api/trade/paper`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          symbol,
          contract_type: contractType,
          stake: parseFloat(stake) || 1.0,
          duration: parseInt(duration) || 60,
          duration_unit: durationUnit,
        }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
      setLastTrade(data);
      setTradeMsg({ text: `Trade colocado: ${data.longcode || contractType}`, kind: "ok" });
    } catch (e) {
      setTradeMsg({ text: e instanceof Error ? e.message : "Error desconocido", kind: "err" });
    } finally {
      setPlacing(false);
    }
  };

  const toggleKill = async () => {
    try {
      const action = status?.kill_switch?.active ? "clear-kill" : "kill";
      await fetch(`${API_BASE}/api/bot/${action}`, { method: "POST" });
      const r = await fetch(`${API_BASE}/api/deriv/status`, { cache: "no-store" });
      setStatus(await r.json());
    } catch {
      /* ignore */
    }
  };

  const chartData = candles.map((c) => ({
    ...c,
    time: new Date(c.epoch * 1000).toLocaleTimeString("es-ES", {
      hour: "2-digit",
      minute: "2-digit",
    }),
  }));
  const last = candles[candles.length - 1];

  return (
    <div className={styles.page}>
      <div className={styles.header}>
        <h1 className={styles.title}>
          Live Console <span className={styles.titleAccent}>— Deriv</span>
        </h1>
        <button
          className={status?.kill_switch?.active ? styles.btnGhost : styles.btnKill}
          onClick={toggleKill}
        >
          {status?.kill_switch?.active ? "Reactivar trading" : "KILL SWITCH"}
        </button>
      </div>

      <div className={styles.statusBar}>
        <span className={`${styles.chip} ${status ? styles.chipOk : styles.chipDanger}`}>
          ● Backend {status ? "conectado" : "sin conexión"}
        </span>
        <span className={`${styles.chip} ${status?.token_configured ? styles.chipOk : styles.chipWarn}`}>
          {status?.token_configured
            ? `Token OK ${status.is_demo ? "· DEMO" : "· REAL"}`
            : "Token no configurado"}
        </span>
        {status?.account && <span className={styles.chip}>{status.account}</span>}
        <span
          className={`${styles.chip} ${
            status?.kill_switch?.active ? styles.chipDanger : styles.chipOk
          }`}
        >
          {status?.kill_switch?.active ? "KILL SWITCH ACTIVO" : "Trading habilitado"}
        </span>
        {balance?.balance != null && (
          <span className={styles.chip}>
            Balance: ${Number(balance.balance).toFixed(2)} {balance.currency}
          </span>
        )}
      </div>

      <div className={styles.grid}>
        <div className={styles.card}>
          <div className={styles.controls}>
            <div>
              <label className={styles.label}>Símbolo</label>
              <select
                className={styles.select}
                value={symbol}
                onChange={(e) => setSymbol(e.target.value)}
              >
                {symbols.map((s) => (
                  <option key={s} value={s}>{s}</option>
                ))}
              </select>
            </div>
            <div>
              <label className={styles.label}>Timeframe</label>
              <select
                className={styles.select}
                value={granularity}
                onChange={(e) => setGranularity(Number(e.target.value))}
              >
                {GRANULARITIES.map((g) => (
                  <option key={g.value} value={g.value}>{g.label}</option>
                ))}
              </select>
            </div>
            {last && (
              <div style={{ alignSelf: "flex-end" }}>
                <span className={styles.balanceValue} style={{ fontSize: 20 }}>
                  {last.close.toFixed(2)}
                </span>
                <span className={styles.balanceMeta} style={{ marginLeft: 6 }}>
                  último cierre
                </span>
              </div>
            )}
          </div>

          <div className={styles.chartWrapper}>
            {chartError && (
              <p className={styles.hint}>Chart sin datos: {chartError}</p>
            )}
            {chartData.length > 0 && (
              <Chart data={chartData} />
            )}
          </div>
        </div>

        <div>
          <div className={styles.card}>
            <h3 className={styles.cardTitle}>Trade Paper (cuenta demo)</h3>
            <div className={styles.tradeRow}>
              <div style={{ flex: 1 }}>
                <label className={styles.label}>Stake USD</label>
                <input
                  className={styles.input}
                  style={{ width: "100%" }}
                  value={stake}
                  onChange={(e) => setStake(e.target.value)}
                  inputMode="decimal"
                />
              </div>
              <div style={{ flex: 1 }}>
                <label className={styles.label}>Duración</label>
                <input
                  className={styles.input}
                  style={{ width: "100%" }}
                  value={duration}
                  onChange={(e) => setDuration(e.target.value)}
                  inputMode="numeric"
                />
              </div>
              <div>
                <label className={styles.label}>Unidad</label>
                <select
                  className={styles.select}
                  value={durationUnit}
                  onChange={(e) => setDurationUnit(e.target.value)}
                >
                  <option value="s">seg</option>
                  <option value="m">min</option>
                  <option value="h">hora</option>
                  <option value="d">día</option>
                </select>
              </div>
            </div>

            <div className={styles.tradeButtons}>
              <button
                className={styles.btnUp}
                disabled={!tradingEnabled || placing}
                onClick={() => placeTrade("CALL")}
              >
                ▲ UP (CALL)
              </button>
              <button
                className={styles.btnDown}
                disabled={!tradingEnabled || placing}
                onClick={() => placeTrade("PUT")}
              >
                ▼ DOWN (PUT)
              </button>
            </div>

            <p className={styles.hint}>
              Máx {Number(status?.risk_rules?.max_stake_pct ?? 0.02) * 100}% del balance por
              trade · daily loss {Number(status?.risk_rules?.daily_loss_limit_pct ?? 0.05) * 100}% ·
              solo cuenta demo.
            </p>

            {tradeMsg && (
              <div className={`${styles.feedback} ${
                tradeMsg.kind === "ok" ? styles.feedbackOk : styles.feedbackErr
              }`}>
                {tradeMsg.text}
              </div>
            )}

            {lastTrade?.contract_id && (
              <div className={`${styles.feedback} ${styles.feedbackInfo}`}>
                Contract #{lastTrade.contract_id} · buy {lastTrade.buy_price} · payout{" "}
                {lastTrade.payout}
              </div>
            )}
          </div>

          <div className={`${styles.card} ${styles.sectionGap}`}>
            <h3 className={styles.cardTitle}>Cuenta</h3>
            <div className={styles.balanceValue}>
              {balance?.balance != null ? `$${Number(balance.balance).toFixed(2)}` : "—"}
            </div>
            <div className={styles.balanceMeta}>
              {balance?.account ?? "sin token"} · {balance?.demo ? "DEMO" : "—"}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

/* Candlestick-ish chart: last-price line + high/low band via recharts */
function Chart({ data }: { data: Array<Candle & { time: string }> }) {
  return (
    <ResponsiveContainer width="100%" height="100%">
      <ComposedChart data={data} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
        <CartesianGrid stroke="#21262d" />
        <XAxis dataKey="time" tick={{ fill: "#8b949e", fontSize: 11 }} minTickGap={40} />
        <YAxis
          domain={["auto", "auto"]}
          tick={{ fill: "#8b949e", fontSize: 11 }}
          width={70}
        />
        <Tooltip
          contentStyle={{ background: "#161b22", border: "1px solid #30363d", color: "#e8eaed" }}
        />
        <Area
          type="monotone"
          dataKey="close"
          stroke="none"
          fill="#1a7f37"
          fillOpacity={0.12}
        />
        <Line type="monotone" dataKey="close" stroke="#3fb950" dot={false} strokeWidth={2} />
        <Line type="monotone" dataKey="high" stroke="#238636" dot={false} strokeWidth={1} strokeDasharray="4 4" />
        <Line type="monotone" dataKey="low" stroke="#b62324" dot={false} strokeWidth={1} strokeDasharray="4 4" />
      </ComposedChart>
    </ResponsiveContainer>
  );
}
