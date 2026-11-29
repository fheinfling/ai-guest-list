"""Tests for claudeseat: home creation, sign-in lifecycle, auth refresh, plan mapping."""
import json
import subprocess
import types

import pytest

from acctsw import accounts, claudeauth, claudehome, claudeseat
from acctsw.errors import AcctswError, CannotIdentify
from tests.conftest import make_claude_blob


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _status(email="a@test", logged_in=True, subscription_type="max", plan_tier=None,
            login_expires_at=None):
    return claudeauth.AuthStatus(
        email=email, logged_in=logged_in,
        org_id="org-1", org_name="Test Org",
        subscription_type=subscription_type, plan_tier=plan_tier,
        login_expires_at=login_expires_at,
    )


def _fake_login(rc=0):
    """Return a monkeypatch target for claudeauth.login that exits rc immediately.

    On success (rc=0) writes a fake credential to the home's Keychain slot so that
    ensure_home finds the item already populated and skips the migration/restore path.
    """
    def login(ctx, home, args=()):
        if rc == 0:
            # Simulate what `claude auth login` does: write credentials to the seat home.
            svc = claudehome.service_name(str(home))
            ctx.keychain.set_raw(svc, ctx.cred["claude"].account, make_claude_blob())
        return rc
    return login


def _fake_status(result):
    """Return a monkeypatch target for claudeauth.status returning result."""
    def status(ctx, home):
        return result
    return status


# ---------------------------------------------------------------------------
# new_home
# ---------------------------------------------------------------------------

def test_new_home_creates_mode_0700_directory(ctx):
    home = claudeseat.new_home(ctx)
    assert home.exists() and home.is_dir()
    assert oct(home.stat().st_mode & 0o777) == "0o700"


def test_new_home_id_is_8_hex(ctx):
    home = claudeseat.new_home(ctx)
    assert len(home.name) == 8
    int(home.name, 16)  # raises if not valid hex


def test_new_home_is_under_clh_root(ctx):
    home = claudeseat.new_home(ctx)
    assert home.parent == ctx.data_dir / "clh"


def test_new_home_deletes_any_leftover_keychain_item(ctx, monkeypatch):
    # Simulate a leftover Keychain item for the same path.
    deleted = []
    real_delete = ctx.keychain.delete
    monkeypatch.setattr(ctx.keychain, "delete", lambda svc, acct: deleted.append(svc) or real_delete(svc, acct))
    claudeseat.new_home(ctx)
    assert len(deleted) >= 1  # at least the initial cleanup attempt


# ---------------------------------------------------------------------------
# _plan_from_subscription
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sub_type,expected", [
    ("max", "Max"),
    ("pro", "Pro"),
    ("free", "Free"),
    (None, None),
    ("", None),
    ("unknown_tier", "Unknown_Tier"),
])
def test_plan_from_subscription_maps_known_types(sub_type, expected):
    result = claudeseat._plan_from_subscription(sub_type)
    assert result == expected


# ---------------------------------------------------------------------------
# signin — success path
# ---------------------------------------------------------------------------

def test_signin_creates_seat_with_home_and_auth(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status()))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)
    monkeypatch.setattr(claudehome, "mirror_identity", lambda *a, **kw: None)

    rc = claudeseat.signin(ctx)
    assert rc == 0

    state = ctx.load_state()
    assert "a@test" in state.accounts("claude")
    seat = state.get_seat("claude", "a@test")
    assert seat["home"] is not None
    assert len(seat["home"]) == 8
    assert seat["auth"]["email"] == "a@test"
    assert seat["auth"]["logged_in"] is True
    assert state.active("claude") == "a@test"


def test_signin_stores_plan_from_subscription_type(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status(subscription_type="pro")))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)
    monkeypatch.setattr(claudehome, "mirror_identity", lambda *a, **kw: None)

    claudeseat.signin(ctx)
    seat = ctx.load_state().get_seat("claude", "a@test")
    assert seat["plan"] == "Pro"


def test_signin_home_resolves_via_ctx_claude_home(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status()))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)
    monkeypatch.setattr(claudehome, "mirror_identity", lambda *a, **kw: None)

    claudeseat.signin(ctx)
    resolved = ctx.claude_home("a@test")
    seat = ctx.load_state().get_seat("claude", "a@test")
    assert resolved.name == seat["home"]


# ---------------------------------------------------------------------------
# signin — failure path
# ---------------------------------------------------------------------------

def test_signin_removes_home_when_login_fails(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(1))  # nonzero rc
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)
    clh_root = ctx.data_dir / "clh"

    rc = claudeseat.signin(ctx)
    assert rc == 1
    # Home directory must be cleaned up.
    if clh_root.exists():
        homes = list(clh_root.iterdir())
        assert homes == [], f"stale home not removed: {homes}"
    # No seat in state.
    assert not ctx.load_state().accounts("claude")


def test_signin_removes_home_when_status_gives_no_email(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status(email=None, logged_in=False)))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)

    with pytest.raises(CannotIdentify):
        claudeseat.signin(ctx)
    clh_root = ctx.data_dir / "clh"
    if clh_root.exists():
        assert list(clh_root.iterdir()) == []


def test_signin_raises_when_email_mismatches_requested_seat(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status(email="other@test")))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)

    with pytest.raises(AcctswError, match="not a@test"):
        claudeseat.signin(ctx, seat="a@test")


# ---------------------------------------------------------------------------
# refresh_auth_status
# ---------------------------------------------------------------------------

def test_refresh_auth_status_updates_seat_auth_dict(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status()))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)
    monkeypatch.setattr(claudehome, "mirror_identity", lambda *a, **kw: None)
    claudeseat.signin(ctx)

    # Update status to report pro plan.
    monkeypatch.setattr(claudeauth, "status", _fake_status(
        _status(subscription_type="pro", login_expires_at="2027-01-01T00:00:00Z")))
    claudeseat.refresh_auth_status(ctx, "a@test")

    seat = ctx.load_state().get_seat("claude", "a@test")
    assert seat["auth"]["subscription_type"] == "pro"
    assert seat["auth"]["login_expires_at"] == "2027-01-01T00:00:00Z"
    assert seat["plan"] == "Pro"


def test_refresh_auth_status_is_noop_for_missing_seat(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status()))
    # Should not raise.
    claudeseat.refresh_auth_status(ctx, "nonexistent@test")


# ---------------------------------------------------------------------------
# rehome
# ---------------------------------------------------------------------------

def test_rehome_points_seat_at_new_id_and_retires_old(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status()))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)
    monkeypatch.setattr(claudehome, "mirror_identity", lambda *a, **kw: None)
    claudeseat.signin(ctx)

    state = ctx.load_state()
    old_id = state.get_seat("claude", "a@test")["home"]
    new_id = "deadbeef"
    # Create the new home directory.
    (ctx.data_dir / "clh" / new_id).mkdir(parents=True, mode=0o700)

    returned = claudeseat.rehome(ctx, state, "a@test", new_id)
    assert returned == old_id
    assert state.get_seat("claude", "a@test")["home"] == new_id
    # Persist so ctx.claude_home (disk-backed) sees the new mapping.
    state.save()
    assert ctx.claude_home("a@test").name == new_id


def test_rehome_raises_for_unknown_seat(ctx):
    state = ctx.load_state()
    with pytest.raises(AcctswError, match="unknown seat"):
        claudeseat.rehome(ctx, state, "nobody@test", "deadbeef")


# ---------------------------------------------------------------------------
# gc_retired
# ---------------------------------------------------------------------------

def test_gc_retired_removes_deferred_homes(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status()))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)
    monkeypatch.setattr(claudehome, "mirror_identity", lambda *a, **kw: None)
    claudeseat.signin(ctx)

    state = ctx.load_state()
    old_id = state.get_seat("claude", "a@test")["home"]
    old_home = ctx.data_dir / "clh" / old_id

    # Manually add a retired home with no active session.
    state.data.setdefault("_retired_homes", []).append(old_id)
    state.save()

    removed = claudeseat.gc_retired(ctx, state)
    assert removed == 1
    assert not old_home.exists()
    assert "_retired_homes" not in state.data


# ---------------------------------------------------------------------------
# ctx.claude_home — mtime-cached mapping
# ---------------------------------------------------------------------------

def test_claude_home_uses_hash_path_for_legacy_seat_without_home_field(ctx):
    """Seats added before step 4 (no seat["home"]) fall back to hash-based path."""
    state = ctx.load_state()
    state.upsert_seat("claude", "legacy@test")
    assert state.get_seat("claude", "legacy@test").get("home") is None
    state.save()

    path = ctx.claude_home("legacy@test")
    # Legacy path is hash-based, NOT under clh/.
    assert path == claudehome.home_dir("legacy@test", ctx.data_dir / "clh")


def test_claude_home_uses_random_id_for_new_seat(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status()))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)
    monkeypatch.setattr(claudehome, "mirror_identity", lambda *a, **kw: None)
    claudeseat.signin(ctx)

    seat = ctx.load_state().get_seat("claude", "a@test")
    home_id = seat["home"]
    path = ctx.claude_home("a@test")
    assert path == ctx.data_dir / "clh" / home_id


def test_claude_home_cache_invalidated_after_state_change(ctx, monkeypatch):
    monkeypatch.setattr(claudeauth, "login", _fake_login(0))
    monkeypatch.setattr(claudeauth, "status", _fake_status(_status()))
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)
    monkeypatch.setattr(claudehome, "mirror_identity", lambda *a, **kw: None)
    claudeseat.signin(ctx)

    first = ctx.claude_home("a@test")
    # Simulate a state file update by writing a different home_id.
    state = ctx.load_state()
    new_id = "cafebabe"
    (ctx.data_dir / "clh" / new_id).mkdir(parents=True, mode=0o700)
    state.get_seat("claude", "a@test")["home"] = new_id
    state.save()

    second = ctx.claude_home("a@test")
    assert second.name == new_id
    assert second != first
