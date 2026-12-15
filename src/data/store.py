"""CandleStore — acumulación continua de velas en Parquet (dataset de entrenamiento).

Cada fetch del runner (o del MCP/API) se añade al almacén: el dataset crece
automáticamente mientras el bot opera, que es la base del análisis estadístico
y del futuro entrenamiento ("datos que se van anidando").

Garantías:
  * Dedupe por ``epoch`` — re-fetches solapados no duplican filas.
  * Escritura atómica (temp + os.replace) — un crash nunca corrompe el store.
  * Format-agnostic de lectura: acepta DataFrames con/sin columna ``datetime``.
  * Escalable: lee el parquet existente una vez por append (para ~millones de
    filas de velas 1m esto sigue siendo < 1 s; el downgrade a parquet
    particionado por mes queda como evolución).
"""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

REQUIRED_COLS = {"epoch", "open", "high", "low", "close"}


class CandleStore:
    """Almacén acumulativo de velas OHLC por símbolo/granularidad."""

    def __init__(self, data_dir: str | Path = "data"):
        self.data_dir = Path(data_dir)
        self.candles_dir = self.data_dir / "candles"
        self.candles_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, symbol: str, granularity: int) -> Path:
        return self.candles_dir / f"{symbol}_candles_{granularity}s.parquet"

    def load(self, symbol: str, granularity: int = 60) -> pd.DataFrame:
        """Carga el dataset acumulado (vacío si no existe)."""
        path = self._path(symbol, granularity)
        if not path.exists():
            return pd.DataFrame(columns=sorted(REQUIRED_COLS))
        df = pd.read_parquet(path)
        return df.sort_values("epoch").reset_index(drop=True)

    def append(self, symbol: str, granularity: int, new_df: pd.DataFrame) -> pd.DataFrame:
        """Añade velas nuevas (dedupe por epoch) y persiste atómicamente.

        Returns: DataFrame mergeado (existente + nuevas, deduped, ordenado).
        """
        if new_df is None or new_df.empty:
            return self.load(symbol, granularity)

        missing = REQUIRED_COLS - set(new_df.columns)
        if missing:
            raise ValueError(f"DataFrame sin columnas requeridas: {missing}")

        incoming = new_df[list(REQUIRED_COLS)].copy()
        incoming["epoch"] = pd.to_numeric(incoming["epoch"], errors="coerce")
        incoming = incoming.dropna(subset=["epoch"])
        incoming["epoch"] = incoming["epoch"].astype("int64")

        existing = self.load(symbol, granularity)
        merged = (
            pd.concat([existing[list(REQUIRED_COLS)], incoming])
            .drop_duplicates(subset=["epoch"], keep="last")
            .sort_values("epoch")
            .reset_index(drop=True)
        )
        added = len(merged) - len(existing)

        if added > 0:
            self._atomic_write(symbol, granularity, merged)
            logger.debug("CandleStore %s@%ss: +%d velas (total %d)",
                         symbol, granularity, added, len(merged))
        return merged

    def _atomic_write(self, symbol: str, granularity: int, df: pd.DataFrame) -> None:
        path = self._path(symbol, granularity)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp.parquet")
        os.close(fd)
        try:
            df.to_parquet(tmp, index=False)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def stats(self, symbol: str, granularity: int = 60) -> dict:
        """Resumen del dataset: filas, rango temporal, última vela."""
        df = self.load(symbol, granularity)
        if df.empty:
            return {"rows": 0, "first_epoch": None, "last_epoch": None, "last_close": None}
        return {
            "rows": len(df),
            "first_epoch": int(df["epoch"].iloc[0]),
            "last_epoch": int(df["epoch"].iloc[-1]),
            "last_close": float(df["close"].iloc[-1]),
        }
