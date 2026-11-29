"""Tests for acctsw.claudetranscript — structured limit signals from Claude session JSONL.

All paths are under tmp_path; no real ~/.claude files are read.
Synthetic JSONL rows match the verified shape from production logs.
"""
import json
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from acctsw.claudetranscript import (
    LimitHit,
    Revoked,
    AuthFailed,
    TranscriptWatcher,
    classify_row,
    find_transcript,
)


# --- synthetic row builders ----------------------------------------------------------------

SPAWN_TS = "2026-11-01T10:00:00.000Z"
BEFORE_SPAWN_TS = "2026-11-01T09:59:00.000Z"
AFTER_SPAWN_TS = "2026-11-01T10:05:00.000Z"

SPAWN_DT = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)

RESET_EPOCH = 1_762_000_000  # arbitrary future-ish epoch for tests


def _limit_hit_row(*, status="rejected", resets_at=RESET_EPOCH,
                   rate_limit_type="five_hour", timestamp=AFTER_SPAWN_TS) -> dict:
    return {
        "type": "assistant",
        "timestamp": timestamp,
        "isApiErrorMessage": True,
        "error": "rate_limit",
        "apiError": "usage_limit_reached",
        "apiErrorStatus": 429,
        "quotaLimits": {
            "status": status,
            "resetsAt": resets_at,
            "rateLimitType": rate_limit_type,
            "overageStatus": "none",
            "upgradePaths": [],
        },
    }


def _revoked_row(timestamp=AFTER_SPAWN_TS) -> dict:
    return {
        "type": "assistant",
        "timestamp": timestamp,
        "isApiErrorMessage": True,
        "error": "oauth_org_not_allowed",
        "apiErrorStatus": 403,
    }


def _auth_failed_row(timestamp=AFTER_SPAWN_TS) -> dict:
    return {
        "type": "assistant",
        "timestamp": timestamp,
        "isApiErrorMessage": True,
        "error": "authentication_failed",
        "apiErrorStatus": 401,
    }


def _user_row(text="hello", timestamp=AFTER_SPAWN_TS) -> dict:
    return {"type": "user", "timestamp": timestamp, "message": {"content": text}}


def _lines(*rows) -> bytes:
    return b"\n".join(json.dumps(r).encode() for r in rows) + b"\n"


def _write_jsonl(path: Path, *rows) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_lines(*rows))
    return path


# --- classify_row -------------------------------------------------------------------------------

def test_classify_row_limit_hit_basic():
    row = _limit_hit_row()
    evt = classify_row(row)
    assert isinstance(evt, LimitHit)
    assert evt.reset_at == RESET_EPOCH
    assert evt.window == "five_hour"


def test_classify_row_seven_day_window():
    row = _limit_hit_row(rate_limit_type="seven_day", resets_at=1_770_000_000)
    evt = classify_row(row)
    assert isinstance(evt, LimitHit)
    assert evt.window == "seven_day"
    assert evt.reset_at == 1_770_000_000


def test_classify_row_ignores_non_rejected_status():
    row = _limit_hit_row(status="pending")
    evt = classify_row(row)
    assert evt is None   # non-quota 429 — ignore


def test_classify_row_revoked():
    evt = classify_row(_revoked_row())
    assert isinstance(evt, Revoked)


def test_classify_row_auth_failed():
    evt = classify_row(_auth_failed_row())
    assert isinstance(evt, AuthFailed)


def test_classify_row_ignores_normal_row():
    evt = classify_row(_user_row())
    assert evt is None


def test_classify_row_ignores_non_api_error():
    row = {"isApiErrorMessage": False, "error": "rate_limit", "quotaLimits": {"status": "rejected"}}
    assert classify_row(row) is None


def test_classify_row_handles_missing_quota_limits():
    row = {"isApiErrorMessage": True, "error": "rate_limit"}
    assert classify_row(row) is None   # quotaLimits absent — not a quota 429


def test_classify_row_limit_hit_no_resets_at():
    row = _limit_hit_row()
    del row["quotaLimits"]["resetsAt"]
    evt = classify_row(row)
    assert isinstance(evt, LimitHit)
    assert evt.reset_at is None   # absent — None is fine


def test_classify_row_ignores_other_errors():
    row = {"isApiErrorMessage": True, "error": "unknown_error_type"}
    assert classify_row(row) is None


def test_classify_row_ignores_non_dict():
    assert classify_row("not a dict") is None  # type: ignore[arg-type]
    assert classify_row(None) is None  # type: ignore[arg-type]


# --- find_transcript ----------------------------------------------------------------------------

def test_find_transcript_locates_file(tmp_path):
    projects = tmp_path / "projects"
    slug = projects / "-Users-me-Work"
    slug.mkdir(parents=True)
    expected = slug / "abc12345-0000-0000-0000-000000000000.jsonl"
    expected.write_text("{}\n")
    result = find_transcript(projects, "abc12345-0000-0000-0000-000000000000")
    assert result == expected


def test_find_transcript_returns_none_when_not_found(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    result = find_transcript(projects, "nonexistent-id")
    assert result is None


def test_find_transcript_handles_missing_projects_dir(tmp_path):
    result = find_transcript(tmp_path / "projects", "some-id")
    assert result is None


# --- TranscriptWatcher --------------------------------------------------------------------------

def _watcher(path=None, spawn=SPAWN_DT) -> TranscriptWatcher:
    return TranscriptWatcher(path, spawn)


def test_watcher_returns_empty_without_path():
    w = _watcher(path=None)
    assert w.poll() == []


def test_watcher_attaches_and_reads_limit_hit(tmp_path):
    p = tmp_path / "sess.jsonl"
    _write_jsonl(p, _limit_hit_row())
    w = _watcher(p)
    events = w.poll()
    assert len(events) == 1
    assert isinstance(events[0], LimitHit)
    assert events[0].window == "five_hour"


def test_watcher_ignores_rows_before_spawn(tmp_path):
    p = tmp_path / "sess.jsonl"
    # Write a limit-hit row with a timestamp BEFORE the spawn time
    _write_jsonl(p, _limit_hit_row(timestamp=BEFORE_SPAWN_TS))
    w = _watcher(p)
    events = w.poll()
    assert events == []   # row predates spawn — must be ignored


def test_watcher_honours_rows_without_timestamp(tmp_path):
    p = tmp_path / "sess.jsonl"
    row = _limit_hit_row()
    del row["timestamp"]
    _write_jsonl(p, row)
    w = _watcher(p)
    events = w.poll()
    # No timestamp = honour defensively
    assert len(events) == 1
    assert isinstance(events[0], LimitHit)


def test_watcher_incremental_reads(tmp_path):
    p = tmp_path / "sess.jsonl"
    p.write_bytes(_lines(_user_row()))
    w = _watcher(p)
    # First poll: nothing interesting
    assert w.poll() == []
    # Append a limit-hit row
    with p.open("ab") as f:
        f.write(_lines(_limit_hit_row()))
    events = w.poll()
    assert len(events) == 1
    assert isinstance(events[0], LimitHit)


def test_watcher_delivers_each_event_once(tmp_path):
    p = tmp_path / "sess.jsonl"
    _write_jsonl(p, _limit_hit_row())
    w = _watcher(p)
    events1 = w.poll()
    events2 = w.poll()   # second poll should see nothing new
    assert len(events1) == 1
    assert events2 == []


def test_watcher_multiple_events_in_one_poll(tmp_path):
    p = tmp_path / "sess.jsonl"
    _write_jsonl(p, _limit_hit_row(), _auth_failed_row())
    w = _watcher(p)
    events = w.poll()
    assert len(events) == 2
    types = {type(e) for e in events}
    assert LimitHit in types
    assert AuthFailed in types


def test_watcher_revoked_event(tmp_path):
    p = tmp_path / "sess.jsonl"
    _write_jsonl(p, _revoked_row())
    w = _watcher(p)
    events = w.poll()
    assert len(events) == 1
    assert isinstance(events[0], Revoked)


def test_watcher_handles_partial_last_line(tmp_path):
    p = tmp_path / "sess.jsonl"
    # Write a complete line followed by a partial (incomplete) line
    complete = json.dumps(_limit_hit_row()).encode()
    partial = json.dumps(_revoked_row()).encode()[:10]  # cut off mid-JSON
    p.write_bytes(complete + b"\n" + partial)
    w = _watcher(p)
    events = w.poll()
    # Only the complete line should be parsed; the partial one is buffered
    assert len(events) == 1
    assert isinstance(events[0], LimitHit)


def test_watcher_scans_subagent_files(tmp_path):
    # Create main session file (no events)
    slug_dir = tmp_path / "projects" / "-Users-work"
    sess_id = "sess-main-0000-0000-0000-000000000000"
    main_path = slug_dir / f"{sess_id}.jsonl"
    _write_jsonl(main_path, _user_row())
    # Create a subagent file with a limit hit
    subagents_dir = slug_dir / sess_id / "subagents"
    sub_path = subagents_dir / "sub-agent-1.jsonl"
    _write_jsonl(sub_path, _limit_hit_row())
    w = _watcher(main_path)
    events = w.poll()
    assert len(events) == 1
    assert isinstance(events[0], LimitHit)


def test_watcher_attach_updates_path(tmp_path):
    p1 = tmp_path / "sess1.jsonl"
    p2 = tmp_path / "sess2.jsonl"
    _write_jsonl(p1, _user_row())
    _write_jsonl(p2, _limit_hit_row())
    w = _watcher(p1)
    w.poll()           # consume p1
    w.attach(p2)       # switch to p2
    events = w.poll()
    assert len(events) == 1
    assert isinstance(events[0], LimitHit)


def test_watcher_never_raises_on_corrupt_file(tmp_path):
    p = tmp_path / "corrupt.jsonl"
    p.write_bytes(b"not json\nnot json either\n{broken:")
    w = _watcher(p)
    events = w.poll()   # must not raise
    assert isinstance(events, list)


def test_watcher_handles_file_truncation(tmp_path):
    p = tmp_path / "sess.jsonl"
    _write_jsonl(p, _limit_hit_row())
    w = _watcher(p)
    w.poll()  # read the initial content
    # Truncate and re-write (simulates rotation)
    p.write_bytes(_lines(_revoked_row()))
    events = w.poll()
    # Should re-seek and read the new content
    assert any(isinstance(e, Revoked) for e in events)


def test_watcher_close_does_not_raise(tmp_path):
    p = tmp_path / "sess.jsonl"
    _write_jsonl(p, _user_row())
    w = _watcher(p)
    w.poll()
    w.close()   # should not raise


def test_watcher_ignores_non_jsonl_subagent_files(tmp_path):
    slug_dir = tmp_path / "projects" / "-Users-work"
    sess_id = "sess-nojsonl"
    main_path = slug_dir / f"{sess_id}.jsonl"
    _write_jsonl(main_path, _user_row())
    subagents_dir = slug_dir / sess_id / "subagents"
    subagents_dir.mkdir(parents=True)
    # A .txt file in the subagents dir — should be ignored
    (subagents_dir / "notes.txt").write_text("hello")
    w = _watcher(main_path)
    # Must not crash and must produce no events
    assert w.poll() == []


def test_requeued_events_come_back_first_on_the_next_poll(tmp_path):
    """A caller that only inspects one kind of event must not swallow the others."""
    from datetime import datetime, timezone
    from acctsw.claudetranscript import AuthFailed, LimitHit, Revoked, TranscriptWatcher
    path = tmp_path / "s.jsonl"
    path.write_text("")
    w = TranscriptWatcher(path, datetime(2000, 1, 1, tzinfo=timezone.utc))
    assert w.poll() == []
    w.requeue([Revoked()])
    w.requeue([AuthFailed()])
    path.write_text(json.dumps({"isApiErrorMessage": True, "error": "rate_limit",
                                "quotaLimits": {"status": "rejected", "resetsAt": 1}}) + "\n")
    events = w.poll()
    assert events[:2] == [AuthFailed(), Revoked()]
    assert isinstance(events[2], LimitHit)
    assert w.poll() == []
