"""Read Claude usage from status-line recordings.

The status-line hook writes one JSON file per session under
``~/.account-switcher/claude-usage/<seat-id>/<session-id>.json``.  This module reads those
files and converts them to the ``usage.Usage`` shape so the launcher's existing limit detection
(``store_fetch``, ``_apply_limit``) can work without polling the Anthropic usage endpoint.

Window keys and ``used_pct`` semantics match ``usage.parse_claude`` exactly:
  - ``"5h"``     ← ``rate_limits.five_hour``
  - ``"weekly"`` ← ``rate_limits.seven_day``
  - ``used_pct`` = ``used_percentage`` (a 0–100 used fraction, NOT remaining).

Windows whose ``resets_at`` timestamp is in the past are dropped — the seat can be used again
and the stale percentage would falsely block it.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .util import iso, now

# How old a session file must be before gc() removes it.
_GC_AGE_DAYS = 8


def _usage_dir(ctx) -> Path:
    return ctx.data_dir / "claude-usage"


# --- reading individual session files ---------------------------------------------------------

def _read_file(path: Path) -> dict | None:
    """Read and parse one session file; return None on any error."""
    try:
        return json.loads(path.read_bytes())
    except Exception:
        return None


def read(ctx, seat_id: str) -> dict | None:
    """Return the most-recently-recorded reading for *seat_id*, or None if none exist."""
    seat_dir = _usage_dir(ctx) / seat_id
    try:
        entries = list(seat_dir.iterdir())
    except OSError:
        return None
    best: dict | None = None
    best_at: float = -1.0
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        d = _read_file(entry)
        if not isinstance(d, dict):
            continue
        recorded_at = d.get("recorded_at")
        if isinstance(recorded_at, (int, float)) and not isinstance(recorded_at, bool):
            at = float(recorded_at)
        else:
            at = entry.stat().st_mtime
        if at > best_at:
            best_at = at
            best = d
    return best


# --- converting a reading to usage.Usage ------------------------------------------------------

def _epoch_to_iso(value: Any) -> str | None:
    """Convert an epoch-seconds integer to ISO 8601, or return None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def to_usage(reading: dict, at: datetime | None = None) -> "usage_mod.Usage":
    """Convert a status-line recording to ``usage.Usage``.

    Drops windows whose ``resets_at`` is in the past relative to *at* (defaults to now).
    Returns ``Usage(ok=True)`` even with no windows — an empty reading is not an error.
    ``fetched_at`` is when the status line recorded the reading, not when it was read here, so
    a parked seat's last reading shows its real age.
    """
    from . import usage as usage_mod
    at = at or now()
    at_epoch = at.timestamp()
    windows: dict[str, usage_mod.Window] = {}
    raw_rl = reading.get("rate_limits")
    if isinstance(raw_rl, dict):
        mapping = (("five_hour", "5h"), ("seven_day", "weekly"))
        for src_key, dst_key in mapping:
            win = raw_rl.get(src_key)
            if not isinstance(win, dict):
                continue
            # Drop windows that have already reset.
            resets_epoch = win.get("resets_at")
            if (isinstance(resets_epoch, (int, float)) and not isinstance(resets_epoch, bool)
                    and float(resets_epoch) <= at_epoch):
                continue
            used = win.get("used_percentage")
            used_pct: float | None = None
            if isinstance(used, (int, float)) and not isinstance(used, bool):
                used_pct = float(used)
            resets_iso = _epoch_to_iso(resets_epoch)
            windows[dst_key] = usage_mod.Window(used_pct=used_pct, resets_at=resets_iso)
    recorded = _epoch_to_iso(reading.get("recorded_at"))
    return usage_mod.Usage(ok=True, windows=windows, fetched_at=recorded or iso(at))


# --- seat-level and cross-seat collection -----------------------------------------------------

def collect(ctx) -> dict[str, "usage_mod.Usage"]:
    """Return ``{seat_id: Usage}`` for every seat that has at least one session file.

    Missing or unreadable seats are silently omitted.
    """
    base = _usage_dir(ctx)
    result: dict = {}
    try:
        seat_dirs = [e for e in base.iterdir() if e.is_dir()]
    except OSError:
        return result
    at = now()
    for seat_dir in seat_dirs:
        reading = read(ctx, seat_dir.name)
        if reading is not None:
            result[seat_dir.name] = to_usage(reading, at)
    return result


# --- garbage collection -----------------------------------------------------------------------

def gc(ctx) -> int:
    """Remove session files older than ``_GC_AGE_DAYS`` days. Returns the count removed."""
    base = _usage_dir(ctx)
    cutoff = time.time() - _GC_AGE_DAYS * 86400
    removed = 0
    try:
        seat_dirs = [e for e in base.iterdir() if e.is_dir()]
    except OSError:
        return 0
    for seat_dir in seat_dirs:
        try:
            entries = list(seat_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    return removed
