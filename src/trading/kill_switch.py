"""Kill switch — external halt mechanism shared by API, MCP server and paper runner.

Design: a JSON flag file under ``realtime/`` is the single source of truth for
"trading must stop". Any surface (dashboard button, MCP tool, manual edit) can
raise it; the paper runner checks it every loop iteration and halts cleanly.

Durability notes (code review 2026-12-14):
  * Activate/deactivate are ATOMIC (temp file + os.replace) — never unlink, so
    deactivation cannot race a concurrent re-activation (lost-update).
  * os.replace on Windows raises PermissionError if another process holds the
    file open (the runner polls is_killed every iteration) — writes retry
    with short backoff instead of failing the emergency stop.
  * A corrupt flag file is treated as ACTIVE (fail safe), and fsync lands the
    content before the replace so a crash cannot lose the flag.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
# Permite override via env var (para sesiones aisladas).
# Se resuelve en cada llamada — no al import — porque ``scripts/paper_session.py``
# fija KILL_FLAG_FILE DESPUÉS de que el módulo ya fue importado por otro
# proceso (o por el propio runner vía import diferido). Resolverlo al import
# dejaba a todas las sesiones compartiendo el flag global y elaislamiento
# por --state-dir era ficticio.
_DEFAULT_KILL_FLAG_FILE = PROJECT_ROOT / "realtime" / "kill_switch.json"

# Constante de módulo — se mantiene por compatibilidad con los tests que la
# monkeypatchean (tests/test_deriv_mcp_and_live.py). La resolución real la
# hace ``kill_flag_file()``, que prioriza la variable de entorno para que el
# aislamiento por sesión (``--state-dir``) no dependa del orden de import.
KILL_FLAG_FILE = Path(os.environ.get("KILL_FLAG_FILE", _DEFAULT_KILL_FLAG_FILE))

_REPLACE_RETRIES = 5      # Windows: reader may hold the file open momentarily
_REPLACE_BACKOFF_S = 0.01


def kill_flag_file() -> Path:
    """Ruta activa del flag file.

    Prioridad: variable de entorno ``KILL_FLAG_FILE`` (aislamiento por
    sesión) → constante de módulo (monkeypatch en tests) → default global.
    """
    env = os.environ.get("KILL_FLAG_FILE")
    if env:
        return Path(env)
    if KILL_FLAG_FILE != _DEFAULT_KILL_FLAG_FILE:
        return KILL_FLAG_FILE
    return _DEFAULT_KILL_FLAG_FILE


def _atomic_write(payload: dict) -> None:
    """Atomically write the flag payload, retrying on Windows file locks."""
    flag_file = kill_flag_file()
    flag_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(flag_file.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        last_err: Exception | None = None
        for attempt in range(_REPLACE_RETRIES):
            try:
                os.replace(tmp, flag_file)
                return
            except PermissionError as e:  # Windows: reader holds the file
                last_err = e
                time.sleep(_REPLACE_BACKOFF_S * (attempt + 1))
        raise last_err if last_err else RuntimeError("kill switch write failed")
    except Exception:
        # Never leave orphaned temp files behind on failure
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def set_kill(reason: str = "manual", source: str = "api") -> dict:
    """Activate the kill switch (atomic write, lock-retried)."""
    payload = {
        "active": True,
        "reason": reason,
        "source": source,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    _atomic_write(payload)
    return payload


def clear_kill() -> dict:
    """Deactivate via atomic overwrite (never unlink — avoids the TOCTOU
    window where a concurrent activation would be lost)."""
    payload = {"active": False, "ts": datetime.now(timezone.utc).isoformat()}
    _atomic_write(payload)
    return payload


def is_killed() -> dict:
    """Return the current kill state. ``{"active": False}`` when clear."""
    flag_file = kill_flag_file()
    if not flag_file.exists():
        return {"active": False, "ts": datetime.now(timezone.utc).isoformat()}
    try:
        data = json.loads(flag_file.read_text(encoding="utf-8"))
        return data if data.get("active") else {"active": False}
    except Exception:
        # Corrupt flag → fail safe: treat as killed
        return {
            "active": True,
            "reason": "corrupt kill flag file",
            "source": "kill_switch.is_killed",
        }
