"""Tests for acctsw.claudeusage — reading status-line recordings into Usage objects.

All files are created under tmp_path; nothing touches the real filesystem or the Anthropic API.
"""
import json
import os
import stat
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from acctsw.util import parse_iso

from acctsw.claudeusage import read, to_usage, collect, gc, _epoch_to_iso
from acctsw.usage import Usage, Window, LIMIT_PCT


# --- helpers ------------------------------------------------------------------------------------

def _make_ctx(tmp_path: Path):
    """Minimal stand-in for Context."""
    class _Ctx:
        data_dir = tmp_path
    return _Ctx()


def _now_epoch() -> int:
    return int(time.time())


def _future_epoch(hours: float = 2.0) -> int:
    return int(time.time() + hours * 3600)


def _past_epoch(hours: float = 2.0) -> int:
    return int(time.time() - hours * 3600)


def _write_session(ctx, seat_id: str, session_id: str, rate_limits: dict, *,
                   recorded_at: int | None = None, extra: dict | None = None) -> Path:
    """Create a synthetic session file."""
    seat_dir = ctx.data_dir / "claude-usage" / seat_id
    seat_dir.mkdir(parents=True, exist_ok=True)
    path = seat_dir / f"{session_id}.json"
    data = {
        "session_id": session_id,
        "rate_limits": rate_limits,
        "recorded_at": recorded_at or _now_epoch(),
    }
    if extra:
        data.update(extra)
    path.write_text(json.dumps(data))
    os.chmod(path, 0o600)
    return path


# --- _epoch_to_iso ------------------------------------------------------------------------------

def test_epoch_to_iso_converts_integer():
    result = _epoch_to_iso(0)
    assert result == "1970-01-01T00:00:00+00:00"


def test_epoch_to_iso_converts_float():
    result = _epoch_to_iso(1_789_000_000.0)
    assert result is not None
    assert "2026" in result or "2027" in result  # sanity: it's in this era


def test_epoch_to_iso_returns_none_for_bool():
    assert _epoch_to_iso(True) is None
    assert _epoch_to_iso(False) is None


def test_epoch_to_iso_returns_none_for_string():
    assert _epoch_to_iso("not a number") is None


# --- read() -------------------------------------------------------------------------------------

def test_read_returns_none_when_no_files(tmp_path):
    ctx = _make_ctx(tmp_path)
    assert read(ctx, "seat-nonexistent") is None


def test_read_returns_the_one_file(tmp_path):
    ctx = _make_ctx(tmp_path)
    _write_session(ctx, "seat-a", "sess-1", {"five_hour": {"used_percentage": 25.0,
                                                           "resets_at": _future_epoch()}})
    result = read(ctx, "seat-a")
    assert isinstance(result, dict)
    assert result["session_id"] == "sess-1"


def test_read_returns_newest_of_multiple_sessions(tmp_path):
    ctx = _make_ctx(tmp_path)
    # Older recording
    _write_session(ctx, "seat-b", "sess-old", {}, recorded_at=_past_epoch(5))
    # Newer recording
    _write_session(ctx, "seat-b", "sess-new", {"five_hour": {}}, recorded_at=_now_epoch())
    result = read(ctx, "seat-b")
    assert result is not None
    assert result["session_id"] == "sess-new"


def test_read_ignores_non_json_files(tmp_path):
    ctx = _make_ctx(tmp_path)
    seat_dir = ctx.data_dir / "claude-usage" / "seat-c"
    seat_dir.mkdir(parents=True)
    (seat_dir / "broken.json").write_text("not valid json {{{")
    result = read(ctx, "seat-c")
    assert result is None


# --- to_usage() ---------------------------------------------------------------------------------

def test_to_usage_both_windows(tmp_path):
    reading = {
        "rate_limits": {
            "five_hour": {"used_percentage": 23.5, "resets_at": _future_epoch()},
            "seven_day": {"used_percentage": 15.0, "resets_at": _future_epoch(24 * 7)},
        }
    }
    u = to_usage(reading)
    assert u.ok is True
    assert "5h" in u.windows
    assert "weekly" in u.windows
    assert u.windows["5h"].used_pct == pytest.approx(23.5)
    assert u.windows["weekly"].used_pct == pytest.approx(15.0)
    assert u.windows["5h"].resets_at is not None


def test_to_usage_absent_windows_returns_ok():
    reading = {"rate_limits": {}}
    u = to_usage(reading)
    assert u.ok is True
    assert u.windows == {}


def test_to_usage_drops_expired_windows():
    """A window whose resets_at is in the past must be dropped."""
    reading = {
        "rate_limits": {
            "five_hour": {"used_percentage": 100.0, "resets_at": _past_epoch(1)},
            "seven_day": {"used_percentage": 50.0, "resets_at": _future_epoch(24)},
        }
    }
    u = to_usage(reading)
    assert "5h" not in u.windows      # expired — dropped
    assert "weekly" in u.windows      # still in the future


def test_to_usage_no_rate_limits_key():
    u = to_usage({})
    assert u.ok is True
    assert u.windows == {}


def test_to_usage_ignores_bool_used_percentage():
    reading = {
        "rate_limits": {
            "five_hour": {"used_percentage": True, "resets_at": _future_epoch()},
        }
    }
    u = to_usage(reading)
    assert u.ok is True
    # The window is included but used_pct is None (bool is rejected)
    assert u.windows.get("5h") is not None
    assert u.windows["5h"].used_pct is None


def test_to_usage_at_limit():
    """A reading at exactly LIMIT_PCT should produce a limited Usage."""
    reading = {
        "rate_limits": {
            "five_hour": {"used_percentage": LIMIT_PCT, "resets_at": _future_epoch()},
        }
    }
    u = to_usage(reading)
    assert u.windows["5h"].used_pct == pytest.approx(LIMIT_PCT)


def test_to_usage_respects_given_at():
    """When 'at' is explicitly in the past, windows that reset between then and now are kept."""
    past = datetime.now(timezone.utc) - timedelta(hours=3)
    # This resets_at is 1 hour ago — expired relative to now but NOT relative to 3h ago.
    past_resets = _past_epoch(1)
    reading = {
        "rate_limits": {
            "five_hour": {"used_percentage": 50.0, "resets_at": past_resets},
        }
    }
    # With the actual 'now', this window is expired and would be dropped.
    u_now = to_usage(reading)
    assert "5h" not in u_now.windows
    # With 'at' set 3h ago, the window is still in the future relative to 'at'.
    u_past = to_usage(reading, at=past)
    assert "5h" in u_past.windows


# --- collect() ----------------------------------------------------------------------------------

def test_collect_returns_all_seats(tmp_path):
    ctx = _make_ctx(tmp_path)
    _write_session(ctx, "seat-x1", "s1", {})
    _write_session(ctx, "seat-x2", "s2", {})
    result = collect(ctx)
    assert "seat-x1" in result
    assert "seat-x2" in result
    assert all(isinstance(v, Usage) for v in result.values())


def test_collect_empty_when_no_usage_dir(tmp_path):
    ctx = _make_ctx(tmp_path)
    result = collect(ctx)
    assert result == {}


def test_collect_excludes_non_dir_entries(tmp_path):
    ctx = _make_ctx(tmp_path)
    # Create a file (not a dir) in the claude-usage directory
    usage_dir = ctx.data_dir / "claude-usage"
    usage_dir.mkdir(parents=True)
    (usage_dir / "not-a-seat.txt").write_text("hello")
    _write_session(ctx, "real-seat", "s1", {})
    result = collect(ctx)
    assert "real-seat" in result
    assert "not-a-seat.txt" not in result


# --- gc() ---------------------------------------------------------------------------------------

def test_gc_removes_old_files(tmp_path):
    ctx = _make_ctx(tmp_path)
    path = _write_session(ctx, "seat-gc", "old-sess", {})
    # Back-date to 9 days ago
    nine_days_ago = time.time() - 9 * 86400
    os.utime(path, (nine_days_ago, nine_days_ago))
    removed = gc(ctx)
    assert removed == 1
    assert not path.exists()


def test_gc_keeps_recent_files(tmp_path):
    ctx = _make_ctx(tmp_path)
    path = _write_session(ctx, "seat-gc2", "new-sess", {})
    # 1 day ago — should be kept
    one_day_ago = time.time() - 86400
    os.utime(path, (one_day_ago, one_day_ago))
    removed = gc(ctx)
    assert removed == 0
    assert path.exists()


def test_gc_handles_missing_dir(tmp_path):
    ctx = _make_ctx(tmp_path)
    # No claude-usage dir at all — must not crash
    removed = gc(ctx)
    assert removed == 0


def test_gc_ignores_non_json_files(tmp_path):
    ctx = _make_ctx(tmp_path)
    usage_dir = ctx.data_dir / "claude-usage" / "seat-gc3"
    usage_dir.mkdir(parents=True)
    old_txt = usage_dir / "old.txt"
    old_txt.write_text("hello")
    nine_days_ago = time.time() - 9 * 86400
    os.utime(old_txt, (nine_days_ago, nine_days_ago))
    removed = gc(ctx)
    assert removed == 0  # .txt files are not touched
    assert old_txt.exists()


def test_to_usage_fetched_at_is_the_recording_time():
    """A parked seat's last reading must show its real age, not the time it was read."""
    recorded = int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp())
    reading = {"recorded_at": recorded,
               "rate_limits": {"five_hour": {"used_percentage": 30.0,
                                             "resets_at": recorded + 4 * 3600}}}
    u = to_usage(reading)
    assert parse_iso(u.fetched_at) == datetime.fromtimestamp(recorded, tz=timezone.utc)


def test_to_usage_without_recorded_at_falls_back_to_at():
    at = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    u = to_usage({"rate_limits": {}}, at)
    assert parse_iso(u.fetched_at) == at
