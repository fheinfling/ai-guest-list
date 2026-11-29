"""Structured limit signals read from Claude Code's own session JSONL.

Claude Code 2.1.319–2.1.332 writes API errors — including quota-limit 429s — directly into the
session JSONL under ``~/.claude/projects/<slug>/<session-uuid>.jsonl``, including subagent files
at ``~/.claude/projects/<slug>/<session-uuid>/subagents/*.jsonl``.  Reading that file turns "the
status bar turned red" into a typed fact with the exact reset timestamp attached.

Verified row shape (observed in 51 rows)::

    {
        "isApiErrorMessage": true,
        "error": "rate_limit",
        "apiError": "usage_limit_reached",
        "apiErrorStatus": 429,
        "quotaLimits": {
            "status": "rejected",
            "resetsAt": <epoch-seconds>,
            "rateLimitType": "five_hour",
            "overageStatus": "...",
            ...          # other keys vary; parse defensively
        }
    }

Also observed::

    {"isApiErrorMessage": true, "error": "oauth_org_not_allowed", ...}  # 403, subscription lapsed
    {"isApiErrorMessage": true, "error": "authentication_failed", ...}  # login expired

Rows not matching any of the above are silently ignored.  ``quotaLimits`` keys beyond those
documented here (``upgradePaths``, ``lowPriority*``, ``overageStatus``) vary between versions
and are always ignored.

Design is modelled on ``rollout.RolloutWatcher``:
- Never raises (a watcher that crashes on a stray byte kills the supervisor).
- Incremental reads: each ``poll()`` reads only bytes appended since the previous call.
- Re-seeks the tail if a file is rotated or truncated.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .util import parse_iso

# How much of the tail to re-read on first attach, so an event written between spawn and
# discovery is not missed.
TAIL_BYTES = 65_536
MAX_TICK_BYTES = 1 << 20     # read cap per poll so a huge append can't stall the supervisor


# --- typed events -------------------------------------------------------------------------------

@dataclass(frozen=True)
class LimitHit:
    """The seat's quota was rejected (429 with status:"rejected")."""
    reset_at: float | None = None   # epoch seconds when the window resets; None = unknown
    window: str | None = None       # e.g. "five_hour", "seven_day"; None = unknown


@dataclass(frozen=True)
class Revoked:
    """The seat's subscription is lapsed / org not allowed (error:"oauth_org_not_allowed")."""


@dataclass(frozen=True)
class AuthFailed:
    """The login has expired (error:"authentication_failed")."""


TranscriptEvent = LimitHit | Revoked | AuthFailed


# --- row classification -------------------------------------------------------------------------

def _epoch(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def classify_row(obj: dict) -> TranscriptEvent | None:
    """Turn one parsed transcript line into an event, or None when it carries no signal.

    Pure and total: every branch tolerates missing keys and wrong types.
    """
    if not isinstance(obj, dict) or not obj.get("isApiErrorMessage"):
        return None
    error = obj.get("error")
    if not isinstance(error, str):
        return None
    if error == "rate_limit":
        quota = obj.get("quotaLimits")
        if not isinstance(quota, dict) or quota.get("status") != "rejected":
            return None  # non-quota 429 — ignore
        return LimitHit(
            reset_at=_epoch(quota.get("resetsAt")),
            window=quota.get("rateLimitType") if isinstance(quota.get("rateLimitType"), str) else None,
        )
    if error == "oauth_org_not_allowed":
        return Revoked()
    if error == "authentication_failed":
        return AuthFailed()
    return None


# --- discovery helper ---------------------------------------------------------------------------

def find_transcript(projects_dir: Path, session_id: str) -> Path | None:
    """Find the JSONL for *session_id* under ``projects_dir/*/<session_id>.jsonl``.

    Scans one level deep; returns the first match or None.
    """
    try:
        for path in Path(projects_dir).glob(f"*/{session_id}.jsonl"):
            return path
    except Exception:
        pass
    return None


# --- the watcher --------------------------------------------------------------------------------

class _FileReader:
    """Incremental byte reader for one JSONL file.  Re-seeks if the file is replaced."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._inode: int | None = None
        self._offset: int = 0
        self._partial: bytes = b""

    def _seek_tail(self) -> None:
        """Position at the start of the last TAIL_BYTES, aligned to a line boundary."""
        self._partial = b""
        st = os.stat(self.path)
        self._inode = st.st_ino
        start = max(0, st.st_size - TAIL_BYTES)
        if start:
            with open(self.path, "rb") as f:
                f.seek(start)
                head = f.read(TAIL_BYTES)
            cut = head.find(b"\n")
            start = st.st_size if cut < 0 else start + cut + 1
        self._offset = start

    def read_lines(self) -> list[bytes]:
        """Return complete lines appended since the previous call.  Never raises."""
        try:
            if self._inode is None:
                self._seek_tail()
            st = os.stat(self.path)
            if st.st_ino != self._inode or st.st_size < self._offset:
                self._seek_tail()
                st = os.stat(self.path)
            if st.st_size <= self._offset:
                return []
            with open(self.path, "rb") as f:
                f.seek(self._offset)
                data = f.read(min(st.st_size - self._offset, MAX_TICK_BYTES))
            self._offset += len(data)
            chunks = (self._partial + data).split(b"\n")
            self._partial = chunks.pop()   # incomplete last line — completed on a later poll
            return [c for c in chunks if c.strip()]
        except Exception:
            return []


class TranscriptWatcher:
    """Tails a Claude session JSONL and its subagent files, emitting typed events.

    Incremental reads: each ``poll()`` reads only bytes appended since the previous call, so
    an event is delivered exactly once regardless of how many times ``poll()`` is called.

    Rows timestamped before *spawn_time* are ignored so a resumed session's historical errors
    (from a previous limit that caused the hop) are not re-delivered.

    *path* may be None if the transcript has not yet been located; ``poll()`` returns [] until
    a path is provided via ``attach()``.
    """

    def __init__(self, path: Path | None, spawn_time: datetime) -> None:
        self._spawn_time = spawn_time
        self._main: _FileReader | None = _FileReader(path) if path is not None else None
        self._subagents: dict[Path, _FileReader] = {}
        self._subagents_dir: Path | None = None
        self._requeued: list[TranscriptEvent] = []
        if path is not None:
            self._subagents_dir = path.parent / path.stem / "subagents"

    def attach(self, path: Path) -> None:
        """Set or update the transcript path (e.g. once received from the status-line)."""
        if self._main is None or self._main.path != path:
            self._main = _FileReader(path)
            self._subagents = {}
            self._subagents_dir = path.parent / path.stem / "subagents"

    def _scan_subagents(self) -> None:
        """Discover new subagent files; existing readers keep their offsets."""
        if self._subagents_dir is None:
            return
        try:
            entries = list(self._subagents_dir.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.suffix == ".jsonl" and entry not in self._subagents:
                self._subagents[entry] = _FileReader(entry)

    def _honoured(self, row: dict) -> bool:
        """True if this row is from the current session (not a resumed history)."""
        ts = row.get("timestamp")
        if not isinstance(ts, str):
            return True   # no timestamp — honour defensively
        at = parse_iso(ts)
        return at is None or at >= self._spawn_time

    def _process_line(self, raw: bytes) -> TranscriptEvent | None:
        raw = raw.strip()
        if not raw:
            return None
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return None
        if not self._honoured(obj):
            return None
        return classify_row(obj)

    def requeue(self, events: list[TranscriptEvent]) -> None:
        """Give events back so the next ``poll()`` returns them first (a caller that only
        inspected them for one kind must not swallow the others)."""
        self._requeued = list(events) + self._requeued

    def poll(self) -> list[TranscriptEvent]:
        """Return events from bytes appended since the previous poll (requeued ones first).

        Never raises; returns [] when no path is attached or no events are present.
        """
        events: list[TranscriptEvent] = self._requeued
        self._requeued = []
        try:
            if self._main is None:
                return events
            # Main session file.
            for raw in self._main.read_lines():
                evt = self._process_line(raw)
                if evt is not None:
                    events.append(evt)
            # Subagent files.
            self._scan_subagents()
            for reader in list(self._subagents.values()):
                for raw in reader.read_lines():
                    evt = self._process_line(raw)
                    if evt is not None:
                        events.append(evt)
            return events
        except Exception:
            return events

    def close(self) -> None:
        """No-op — each poll opens/closes files, so nothing outlives a poll."""
        self._subagents.clear()
