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
KILL_FLAG_FILE = PROJECT_ROOT / "realtime" / "kill_switch.json"

_REPLACE_RETRIES = 5      # Windows: reader may hold the file open momentarily
_REPLACE_BACKOFF_S = 0.01


def _atomic_write(payload: dict) -> None:
    """Atomically write the flag payload, retrying on Windows file locks."""
    KILL_FLAG_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(KILL_FLAG_FILE.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        last_err: Exception | None = None
        for attempt in range(_REPLACE_RETRIES):
            try:
                os.replace(tmp, KILL_FLAG_FILE)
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
    if not KILL_FLAG_FILE.exists():
        return {"active": False, "ts": datetime.now(timezone.utc).isoformat()}
    try:
        data = json.loads(KILL_FLAG_FILE.read_text(encoding="utf-8"))
        return data if data.get("active") else {"active": False}
    except Exception:
        # Corrupt flag → fail safe: treat as killed
        return {
            "active": True,
            "reason": "corrupt kill flag file",
            "source": "kill_switch.is_killed",
        }
