"""Claude Code status-line hook and usage recording.

Claude Code's ``--settings '{"statusLine":{"type":"command","command":"..."}}'`` calls our
command with a JSON payload on stdin before each prompt render. We use this to:

1. Record the live rate-limit windows for the seat to a small JSON file (``claude-usage/``),
   without ever holding the store lock — status-line calls are frequent.
2. Chain to the user's own statusLine command (from their project or global settings) so their
   custom prompt still works, feeding it the same stdin bytes and printing its stdout.

The recursion guard is essential: if our settings_arg command is somehow also the user's
configured command, we must not loop forever. Our own command is an ``acctsw`` executable
followed by the ``statusline`` subcommand; other tools' ``... statusline`` commands (for example
``npx ccusage statusline``) are the user's and are chained normally.

Design note: ``run_statusline`` takes all I/O as explicit parameters so unit tests can exercise
it without a real subprocess, real filesystem, or a real Context.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

_SUBCOMMAND = "statusline"      # the CLI subcommand word (used in the recursion guard)
_EXE = "acctsw"
# An unchanged reading is still rewritten this often, so ``recorded_at`` says how fresh it is.
HEARTBEAT_S = 60


# --- core logic (pure, testable) ----------------------------------------------------------------

def _extract_recording(data: dict) -> dict:
    """Distill the fields we persist from the full status-line payload."""
    rate_limits: dict = {}
    raw_rl = data.get("rate_limits")
    if isinstance(raw_rl, dict):
        for key in ("five_hour", "seven_day"):
            win = raw_rl.get(key)
            if not isinstance(win, dict):
                continue
            rec: dict = {}
            used = win.get("used_percentage")
            if isinstance(used, (int, float)) and not isinstance(used, bool):
                rec["used_percentage"] = float(used)
            resets = win.get("resets_at")
            if isinstance(resets, (int, float)) and not isinstance(resets, bool):
                rec["resets_at"] = int(resets)
            if rec:
                rate_limits[key] = rec
    result: dict = {"rate_limits": rate_limits}
    for field in ("session_id", "transcript_path", "version"):
        v = data.get(field)
        if isinstance(v, str) and v:
            result[field] = v
    return result


def _record(seat_id: str, recording: dict, *, usage_dir: Path) -> None:
    """Write usage data to ``<usage_dir>/<seat_id>/<session_id>.json`` atomically, 0600.

    Skips the write when the values haven't changed since last time (excluding ``recorded_at``)
    and the file was written within ``HEARTBEAT_S`` — readers judge staleness by ``recorded_at``.
    """
    import time
    session_id = recording.get("session_id")
    if not session_id:
        return  # no session id means we can't name the file — skip
    seat_dir = usage_dir / seat_id
    target = seat_dir / f"{session_id}.json"
    # Read existing to check whether anything changed.
    existing: dict = {}
    try:
        existing = json.loads(target.read_bytes())
    except Exception:
        pass
    comparable_new = {k: v for k, v in recording.items() if k != "recorded_at"}
    comparable_old = {k: v for k, v in existing.items() if k != "recorded_at"}
    last = existing.get("recorded_at")
    fresh = (isinstance(last, (int, float)) and not isinstance(last, bool)
             and time.time() - last < HEARTBEAT_S)
    if comparable_new == comparable_old and fresh:
        return  # unchanged and recently confirmed — no I/O needed
    to_write = dict(recording)
    to_write["recorded_at"] = int(time.time())
    from .util import atomic_write_text
    atomic_write_text(target, json.dumps(to_write, indent=2), mode=0o600)


def _read_settings_statusline(path: Path) -> dict | None:
    """Read ``statusLine`` from a Claude settings JSON file; return the dict or None."""
    try:
        data = json.loads(path.read_bytes())
        sl = data.get("statusLine")
        if isinstance(sl, dict) and sl.get("type") == "command":
            return sl
    except Exception:
        pass
    return None


def _find_user_statusline(data: dict, *, claude_real: Path) -> dict | None:
    """Find the user's existing statusLine config in project or global settings.

    Look-up order (first match wins):
      1. ``<workspace>/.claude/settings.local.json``
      2. ``<workspace>/.claude/settings.json``
      3. ``<claude_real>/settings.json`` (the shared ``~/.claude/settings.json``)

    The project is ``workspace.project_dir`` (where Claude Code was launched), falling back to
    ``workspace.current_dir`` and then ``cwd``.
    """
    workspace = data.get("workspace")
    workspace = workspace if isinstance(workspace, dict) else {}
    project_dir: Path | None = None
    for v in (workspace.get("project_dir"), workspace.get("current_dir"), data.get("cwd")):
        if isinstance(v, str) and v:
            candidate = Path(v)
            if candidate.is_dir():
                project_dir = candidate
                break
    if project_dir is not None:
        for name in ("settings.local.json", "settings.json"):
            sl = _read_settings_statusline(project_dir / ".claude" / name)
            if sl is not None:
                return sl
    return _read_settings_statusline(claude_real / "settings.json")


def _is_own_command(command: str) -> bool:
    """True when ``command`` invokes our own statusline subcommand (recursion guard).

    Matches ``acctsw statusline ...`` and ``/full/path/acctsw statusline ...`` only: the
    executable's name must be ``acctsw`` and the next word the ``statusline`` subcommand.
    """
    import shlex
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = command.split()
    return len(parts) >= 2 and Path(parts[0]).name == _EXE and parts[1] == _SUBCOMMAND


def run_statusline(
    seat_id: str,
    raw: bytes,
    *,
    usage_dir: Path,
    claude_real: Path,
    _run: Callable = subprocess.run,
) -> bytes:
    """Process one status-line tick: record usage, chain to user command.

    Parameters
    ----------
    seat_id:
        The seat identifier (passed as ``--seat`` by the launcher).
    raw:
        The raw stdin bytes received from Claude Code.
    usage_dir:
        ``~/.account-switcher/claude-usage/``.
    claude_real:
        The shared Claude config dir (``~/.claude``).
    _run:
        Injectable subprocess runner for tests.

    Returns the bytes that should be written to stdout (the user command's output, or b"").
    Never raises.
    """
    try:
        data = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
    except Exception:
        data = {}

    # 1. Record.
    try:
        recording = _extract_recording(data)
        _record(seat_id, recording, usage_dir=usage_dir)
    except Exception:
        pass  # recording failure must never kill the status line

    # 2. Chain to user command.
    try:
        user_sl = _find_user_statusline(data, claude_real=claude_real)
        if user_sl is None:
            return b""
        command = user_sl.get("command", "")
        if not isinstance(command, str) or not command.strip():
            return b""
        if _is_own_command(command):
            return b""  # recursion guard
        result = _run(
            command,
            shell=True,
            input=raw,
            capture_output=True,
            timeout=10,
        )
        return result.stdout or b""
    except Exception:
        return b""


# --- settings injection -----------------------------------------------------------------------

def _user_padding(claude_real: Path) -> int | None:
    """Read ``statusLine.padding`` from the shared Claude settings, if set."""
    sl = _read_settings_statusline(claude_real / "settings.json")
    if sl is None:
        return None
    padding = sl.get("padding")
    if isinstance(padding, int) and not isinstance(padding, bool) and padding >= 0:
        return padding
    return None


def settings_arg(ctx, seat_id: str) -> str:
    """Return the JSON string for ``claude --settings`` that injects the status-line hook.

    Includes the user's existing ``padding`` preference if set, so their UI layout is preserved.
    """
    import shlex
    from . import install
    exe = str(install.BIN_DIR / _EXE)
    command = f"{shlex.quote(exe)} {_SUBCOMMAND} --seat {shlex.quote(seat_id)}"
    settings: dict = {"statusLine": {"type": "command", "command": command}}
    try:
        padding = _user_padding(ctx._claude_real)
        if padding is not None:
            settings["statusLine"]["padding"] = padding
    except Exception:
        pass
    return json.dumps(settings)
