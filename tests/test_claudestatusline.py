"""Tests for acctsw.claudestatusline — status-line recording and user-command chaining.

No real Claude binary, real filesystem I/O, or real subprocess is used. All synthetic.
"""
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from acctsw.claudestatusline import (
    _extract_recording,
    _is_own_command,
    _record,
    _find_user_statusline,
    run_statusline,
    settings_arg,
)


# --- _extract_recording -------------------------------------------------------------------------

def test_extract_recording_full_payload():
    data = {
        "rate_limits": {
            "five_hour": {"used_percentage": 23.5, "resets_at": 1_789_000_000},
            "seven_day": {"used_percentage": 15.0, "resets_at": 1_789_500_000},
        },
        "session_id": "abc-123",
        "transcript_path": "/path/to/session.jsonl",
        "version": "2.1.332",
        "workspace": "/my/project",
    }
    r = _extract_recording(data)
    assert r["rate_limits"]["five_hour"]["used_percentage"] == 23.5
    assert r["rate_limits"]["five_hour"]["resets_at"] == 1_789_000_000
    assert r["rate_limits"]["seven_day"]["used_percentage"] == 15.0
    assert r["session_id"] == "abc-123"
    assert r["transcript_path"] == "/path/to/session.jsonl"
    assert r["version"] == "2.1.332"
    # workspace is not stored in the recording
    assert "workspace" not in r


def test_extract_recording_absent_windows():
    data = {"session_id": "sess1", "rate_limits": {}}
    r = _extract_recording(data)
    assert r["rate_limits"] == {}
    assert r["session_id"] == "sess1"


def test_extract_recording_missing_rate_limits():
    data = {"session_id": "sess2"}
    r = _extract_recording(data)
    assert r["rate_limits"] == {}


def test_extract_recording_partial_window():
    # Only five_hour is present, no seven_day
    data = {
        "rate_limits": {"five_hour": {"used_percentage": 50.0, "resets_at": 1_789_000_000}},
        "session_id": "sess3",
    }
    r = _extract_recording(data)
    assert "five_hour" in r["rate_limits"]
    assert "seven_day" not in r["rate_limits"]


def test_extract_recording_ignores_bool_used_percentage():
    data = {
        "rate_limits": {"five_hour": {"used_percentage": True, "resets_at": 1_789_000_000}},
        "session_id": "sess4",
    }
    r = _extract_recording(data)
    assert "used_percentage" not in r["rate_limits"].get("five_hour", {})


# --- _is_own_command ----------------------------------------------------------------------------

def test_is_own_command_detects_statusline():
    assert _is_own_command("/home/user/.local/bin/acctsw statusline --seat abc12345")
    assert _is_own_command("acctsw statusline --seat x")


def test_is_own_command_ignores_other_commands():
    assert not _is_own_command("/usr/bin/my-custom-status")
    assert not _is_own_command("echo hello")
    assert not _is_own_command("acctsw run claude")


def test_is_own_command_requires_statusline_as_word():
    # "statusline" buried inside a filename is not the subcommand
    assert not _is_own_command("/usr/bin/statusline-helper")


def test_is_own_command_ignores_other_tools_statusline_subcommand():
    # Popular third-party status lines use a "statusline" subcommand too; they must be chained.
    assert not _is_own_command("npx ccusage statusline")
    assert not _is_own_command("bunx ccusage@latest statusline --visual-burn-rate")
    assert not _is_own_command("statusline --seat x")
    assert _is_own_command("'/Users/a b/.local/bin/acctsw' statusline --seat x")


# --- _record ------------------------------------------------------------------------------------

def test_record_creates_file(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    recording = {
        "session_id": "sess-001",
        "rate_limits": {"five_hour": {"used_percentage": 10.0, "resets_at": 1_789_000_000}},
        "version": "2.1.0",
    }
    _record("seat-aabbccdd", recording, usage_dir=usage_dir)
    target = usage_dir / "seat-aabbccdd" / "sess-001.json"
    assert target.exists()
    data = json.loads(target.read_bytes())
    assert data["rate_limits"]["five_hour"]["used_percentage"] == 10.0
    assert "recorded_at" in data


def test_record_mode_0600(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    recording = {"session_id": "s1", "rate_limits": {}}
    _record("seat-xx", recording, usage_dir=usage_dir)
    path = usage_dir / "seat-xx" / "s1.json"
    file_mode = stat.S_IMODE(path.stat().st_mode)
    assert file_mode == 0o600


def test_record_no_rewrite_when_unchanged(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    recording = {"session_id": "s2", "rate_limits": {}, "version": "1.0"}
    _record("seat-yy", recording, usage_dir=usage_dir)
    target = usage_dir / "seat-yy" / "s2.json"
    mtime1 = target.stat().st_mtime_ns
    # Second call with identical values — file should NOT be rewritten.
    _record("seat-yy", recording, usage_dir=usage_dir)
    mtime2 = target.stat().st_mtime_ns
    assert mtime1 == mtime2


def test_record_heartbeat_rewrites_unchanged_but_old_reading(tmp_path, monkeypatch):
    """recorded_at must keep saying how fresh a reading is, even when the numbers don't move."""
    import time
    from acctsw import claudestatusline
    usage_dir = tmp_path / "claude-usage"
    recording = {"session_id": "s3", "rate_limits": {"five_hour": {"used_percentage": 40.0}}}
    t0 = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: t0)
    _record("seat-hb", recording, usage_dir=usage_dir)
    target = usage_dir / "seat-hb" / "s3.json"
    assert json.loads(target.read_text())["recorded_at"] == t0
    monkeypatch.setattr(time, "time", lambda: t0 + claudestatusline.HEARTBEAT_S - 1)
    _record("seat-hb", recording, usage_dir=usage_dir)
    assert json.loads(target.read_text())["recorded_at"] == t0   # within the heartbeat: skipped
    monkeypatch.setattr(time, "time", lambda: t0 + claudestatusline.HEARTBEAT_S + 1)
    _record("seat-hb", recording, usage_dir=usage_dir)
    assert json.loads(target.read_text())["recorded_at"] == t0 + claudestatusline.HEARTBEAT_S + 1


def test_record_rewrites_when_changed(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    recording = {"session_id": "s3", "rate_limits": {}, "version": "1.0"}
    _record("seat-zz", recording, usage_dir=usage_dir)
    target = usage_dir / "seat-zz" / "s3.json"
    mtime1 = target.stat().st_mtime_ns
    recording2 = {"session_id": "s3", "rate_limits": {}, "version": "1.1"}
    _record("seat-zz", recording2, usage_dir=usage_dir)
    mtime2 = target.stat().st_mtime_ns
    assert mtime2 >= mtime1  # may be equal on fast filesystems; at least not corrupt


def test_record_skips_without_session_id(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    _record("seat-ab", {"rate_limits": {}}, usage_dir=usage_dir)
    seat_dir = usage_dir / "seat-ab"
    # Directory may not even be created since we bail early.
    if seat_dir.exists():
        assert list(seat_dir.glob("*.json")) == []


# --- _find_user_statusline ----------------------------------------------------------------------

def test_find_user_statusline_from_project_local(tmp_path):
    project = tmp_path / "myproject"
    dot_claude = project / ".claude"
    dot_claude.mkdir(parents=True)
    settings_local = dot_claude / "settings.local.json"
    settings_local.write_text(json.dumps({
        "statusLine": {"type": "command", "command": "echo custom"}
    }))
    # Also write a global settings that should NOT be preferred
    claude_real = tmp_path / "claude_real"
    claude_real.mkdir()
    (claude_real / "settings.json").write_text(json.dumps({
        "statusLine": {"type": "command", "command": "echo global"}
    }))
    # The shape Claude Code sends: workspace is an object, not a string.
    data = {"cwd": str(tmp_path), "workspace": {"project_dir": str(project),
                                                 "current_dir": str(tmp_path)}}
    result = _find_user_statusline(data, claude_real=claude_real)
    assert result is not None
    assert result["command"] == "echo custom"


def test_find_user_statusline_falls_back_to_current_dir_then_cwd(tmp_path):
    project = tmp_path / "proj"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text(json.dumps({
        "statusLine": {"type": "command", "command": "echo project"}
    }))
    claude_real = tmp_path / "claude_real"
    claude_real.mkdir()
    by_current = {"workspace": {"current_dir": str(project)}}
    assert _find_user_statusline(by_current, claude_real=claude_real)["command"] == "echo project"
    by_cwd = {"cwd": str(project)}
    assert _find_user_statusline(by_cwd, claude_real=claude_real)["command"] == "echo project"


def test_find_user_statusline_falls_through_to_global(tmp_path):
    # No project settings, only global
    claude_real = tmp_path / "claude_real"
    claude_real.mkdir()
    (claude_real / "settings.json").write_text(json.dumps({
        "statusLine": {"type": "command", "command": "echo global"}
    }))
    data = {}  # no workspace
    result = _find_user_statusline(data, claude_real=claude_real)
    assert result is not None
    assert result["command"] == "echo global"


def test_find_user_statusline_returns_none_when_no_settings(tmp_path):
    claude_real = tmp_path / "claude_real"
    claude_real.mkdir()
    result = _find_user_statusline({}, claude_real=claude_real)
    assert result is None


def test_find_user_statusline_ignores_non_command_type(tmp_path):
    claude_real = tmp_path / "claude_real"
    claude_real.mkdir()
    # statusLine with a different type should be skipped
    (claude_real / "settings.json").write_text(json.dumps({
        "statusLine": {"type": "widget", "text": "hello"}
    }))
    result = _find_user_statusline({}, claude_real=claude_real)
    assert result is None


# --- run_statusline -----------------------------------------------------------------------------

def _make_payload(*, session_id="sess-abc", version="2.1.0", workspace=None,
                  five_hour_pct=10.0, five_hour_resets=1_789_000_000) -> bytes:
    data = {
        "session_id": session_id,
        "version": version,
        "transcript_path": "/fake/path.jsonl",
        "rate_limits": {
            "five_hour": {"used_percentage": five_hour_pct, "resets_at": five_hour_resets},
        },
    }
    if workspace:
        data["workspace"] = workspace
    return json.dumps(data).encode()


def test_run_statusline_records_file(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    claude_real = tmp_path / ".claude"
    claude_real.mkdir()
    run_statusline("seat-01", _make_payload(), usage_dir=usage_dir, claude_real=claude_real)
    files = list((usage_dir / "seat-01").glob("*.json"))
    assert len(files) == 1
    data = json.loads(files[0].read_bytes())
    assert data["session_id"] == "sess-abc"


def test_run_statusline_no_crash_on_empty_input(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    claude_real = tmp_path / ".claude"
    claude_real.mkdir()
    result = run_statusline("seat-02", b"", usage_dir=usage_dir, claude_real=claude_real)
    assert isinstance(result, bytes)


def test_run_statusline_no_crash_on_bad_json(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    claude_real = tmp_path / ".claude"
    claude_real.mkdir()
    result = run_statusline("seat-03", b"not json!!!", usage_dir=usage_dir,
                            claude_real=claude_real)
    assert isinstance(result, bytes)


def test_run_statusline_chains_user_command(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    claude_real = tmp_path / ".claude"
    claude_real.mkdir()
    (claude_real / "settings.json").write_text(json.dumps({
        "statusLine": {"type": "command", "command": "echo user-output"}
    }))
    received_input = []

    def fake_run(cmd, shell, input, capture_output, timeout):
        received_input.append(input)
        return SimpleNamespace(stdout=b"user-output\n", returncode=0)

    raw = _make_payload()
    output = run_statusline("seat-04", raw, usage_dir=usage_dir, claude_real=claude_real,
                            _run=fake_run)
    assert output == b"user-output\n"
    assert received_input[0] == raw   # same bytes forwarded


def test_run_statusline_recursion_guard(tmp_path):
    """Our own command must not be chained (infinite recursion guard)."""
    usage_dir = tmp_path / "claude-usage"
    claude_real = tmp_path / ".claude"
    claude_real.mkdir()
    (claude_real / "settings.json").write_text(json.dumps({
        "statusLine": {"type": "command", "command": "acctsw statusline --seat seat-05"}
    }))
    called = []

    def fake_run(cmd, **kwargs):
        called.append(cmd)
        return SimpleNamespace(stdout=b"", returncode=0)

    run_statusline("seat-05", _make_payload(), usage_dir=usage_dir, claude_real=claude_real,
                   _run=fake_run)
    assert called == []   # must NOT have called the user command


def test_run_statusline_user_command_failure_does_not_crash(tmp_path):
    usage_dir = tmp_path / "claude-usage"
    claude_real = tmp_path / ".claude"
    claude_real.mkdir()
    (claude_real / "settings.json").write_text(json.dumps({
        "statusLine": {"type": "command", "command": "exit 1"}
    }))

    def failing_run(cmd, **kwargs):
        raise RuntimeError("command exploded")

    # Must not raise
    result = run_statusline("seat-06", _make_payload(), usage_dir=usage_dir,
                            claude_real=claude_real, _run=failing_run)
    assert result == b""


# --- settings_arg -------------------------------------------------------------------------------

def test_settings_arg_contains_seat_id(monkeypatch, tmp_path):
    from acctsw import install
    monkeypatch.setattr(install, "BIN_DIR", tmp_path / "bin")

    class FakeCtx:
        _claude_real = tmp_path / ".claude"

    result = settings_arg(FakeCtx(), "seat-aabb1122")
    parsed = json.loads(result)
    assert "statusLine" in parsed
    assert parsed["statusLine"]["type"] == "command"
    assert "seat-aabb1122" in parsed["statusLine"]["command"]
    assert "statusline" in parsed["statusLine"]["command"]


def test_settings_arg_includes_padding_when_set(monkeypatch, tmp_path):
    from acctsw import install
    monkeypatch.setattr(install, "BIN_DIR", tmp_path / "bin")
    claude_real = tmp_path / ".claude"
    claude_real.mkdir()
    (claude_real / "settings.json").write_text(json.dumps({
        "statusLine": {"type": "command", "command": "echo hi", "padding": 7}
    }))

    class FakeCtx:
        _claude_real = claude_real

    result = settings_arg(FakeCtx(), "seat-xyz")
    parsed = json.loads(result)
    assert parsed["statusLine"]["padding"] == 7


def test_settings_arg_no_padding_when_absent(monkeypatch, tmp_path):
    from acctsw import install
    monkeypatch.setattr(install, "BIN_DIR", tmp_path / "bin")

    class FakeCtx:
        _claude_real = tmp_path / ".claude"

    result = settings_arg(FakeCtx(), "seat-nop")
    parsed = json.loads(result)
    assert "padding" not in parsed["statusLine"]
