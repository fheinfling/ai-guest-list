"""Compliance tests: our code never stores its own copy of a Claude OAuth token,
never copies token bytes between Keychain items, never READS Claude token bytes.

Static check: scan acctsw/ and app/ source for forbidden patterns.
Dynamic check: a fake Keychain backend that RAISES on any get/get_raw/set/set_raw
of ``Claude Code-credentials*`` or an ``acct-switcher`` ``claude:*`` account,
while allowing delete.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest


# --- static compliance check -----------------------------------------------------------------

# Source files to scan (relative to the repo root inferred from this file's location).
_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCAN_DIRS = ["acctsw", "app"]

# Patterns that must not appear in any .py or .mjs source file after step 5.
_FORBIDDEN_PATTERNS = [
    # Token field names that live inside the credential blob — reading or copying these
    # is what compliance/5 forbids.
    r"claudeAiOauth",
    r"api/oauth",
    # Direct Keychain reads of the Claude credential: get_live / get / get_raw for Claude items.
    # (claudehome.load was removed in step 5; claudesync.py was deleted.)
    r"claudehome\.load\b",
    r"claudehome\.save\b",
    r"claudehome\.prepare\b",
    r"claudehome\.mirror_identity\b",
    r"claudehome\.keep_warm\b",
    r"claudehome\.sync_back\b",
    r"claudehome\.prepare_all\b",
    r"claudesync\b",
    r"identity\.ClaudeLiveIdentity\b",
    r"identity\.live_email\b",
    r"identity\.claude_live_identity\b",
    r"identity\.claude_profile_email\b",
    r"from \. import.*\bidentity\b",
    r"import identity\b",
    # Keep-warm was removed in compliance/5.
    r"_start_keep_warm\b",
    r"_KEEP_WARM_LOCK\b",
]

# Source files that are intentionally grandfathered (the deleted modules themselves
# no longer exist; this list is here for documentation only and should stay empty).
_ALLOWLIST: set[str] = set()

# This test file is exempt from scanning itself.
_THIS_FILE = Path(__file__).name


@pytest.mark.parametrize("pattern", _FORBIDDEN_PATTERNS)
def test_no_forbidden_pattern_in_source(pattern):
    """No .py or .mjs source file contains a forbidden Claude-credential pattern."""
    compiled = re.compile(pattern)
    violations: list[str] = []
    for scan_dir in _SCAN_DIRS:
        base = _REPO_ROOT / scan_dir
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if path.name == _THIS_FILE or path.name in _ALLOWLIST:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if compiled.search(line):
                    violations.append(f"{path.relative_to(_REPO_ROOT)}:{lineno}: {line.strip()}")
        for path in base.rglob("*.mjs"):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if compiled.search(line):
                    violations.append(f"{path.relative_to(_REPO_ROOT)}:{lineno}: {line.strip()}")
    assert not violations, (
        f"Pattern {pattern!r} found in source files:\n" + "\n".join(violations)
    )


# --- dynamic compliance check ----------------------------------------------------------------

class _ComplianceKeychain:
    """Fake Keychain that RAISES on any get/set for Claude credential items.

    DELETE is allowed (compliance rule: Keychain access for Claude items is DELETE-ONLY).
    Writes to non-Claude items are silently stored in memory so the rest of the engine works.
    """

    def __init__(self):
        self._store: dict[tuple[str, str], str] = {}

    def _assert_not_claude_read_write(self, service: str, account: str, op: str) -> None:
        is_claude_credentials = (
            service.startswith("Claude Code-credentials")
            or (service == "acct-switcher-test" and account.startswith("claude:"))
        )
        if is_claude_credentials:
            raise AssertionError(
                f"compliance violation: {op!r} of Claude credential item "
                f"({service!r}, {account!r}) is forbidden"
            )

    def get(self, service: str, account: str, *, strict: bool = False) -> str | None:
        self._assert_not_claude_read_write(service, account, "get")
        return self._store.get((service, account))

    def get_raw(self, service: str, account: str, *, strict: bool = False) -> str | None:
        self._assert_not_claude_read_write(service, account, "get_raw")
        return self._store.get((service, account))

    def set(self, service: str, account: str, value: str) -> None:
        self._assert_not_claude_read_write(service, account, "set")
        self._store[(service, account)] = value

    def set_raw(self, service: str, account: str, value: str) -> None:
        self._assert_not_claude_read_write(service, account, "set_raw")
        self._store[(service, account)] = value

    def delete(self, service: str, account: str) -> bool:
        # DELETE is always allowed for Claude items.
        return self._store.pop((service, account), None) is not None


def _make_compliance_ctx(tmp_path):
    """Build a Context backed by the compliance keychain."""
    from acctsw.context import Context
    from acctsw.credlocations import ClaudeCredLocation, CodexCredLocation

    keychain = _ComplianceKeychain()
    cred = {
        "codex": CodexCredLocation(tmp_path / "codex" / "auth.json"),
        "claude": ClaudeCredLocation(keychain, "Claude Code-credentials", "tester"),
    }
    ctx = Context(
        data_dir=tmp_path / ".account-switcher",
        state_file=tmp_path / ".account-switcher" / "state.json",
        backup_dir=tmp_path / ".account-switcher" / "backups",
        keychain=keychain,
        keychain_service="acct-switcher-test",
        cred=cred,
        homes_root=tmp_path / ".account-switcher" / "ch",
        codex_real=tmp_path / "codex",
        claude_real=tmp_path / "claude",
    )
    ctx.ensure_dirs()
    return ctx


def _make_claude_seat(ctx, email: str) -> None:
    """Create a minimal Claude seat in state with a home directory."""
    from acctsw.claudehome import new_home_id
    with ctx.locked():
        state = ctx.load_state()
        home_id = new_home_id()
        seat = state.upsert_seat("claude", email)
        seat["home"] = home_id
        seat["auth"] = {"logged_in": True, "email": email, "checked_at": "2026-01-01T00:00:00Z"}
        state.set_active("claude", email)
        state.save()
    home = ctx.claude_home(email)
    home.mkdir(parents=True, exist_ok=True)


def test_snapshot_get_claude_returns_none(tmp_path):
    """ctx.snapshot_get('claude', email) never touches the Keychain."""
    ctx = _make_compliance_ctx(tmp_path)
    _make_claude_seat(ctx, "a@test.com")
    # Must not raise, must return None.
    result = ctx.snapshot_get("claude", "a@test.com")
    assert result is None


def test_snapshot_set_claude_is_noop(tmp_path):
    """ctx.snapshot_set('claude', email, blob) never writes the Keychain."""
    ctx = _make_compliance_ctx(tmp_path)
    _make_claude_seat(ctx, "a@test.com")
    blob = json.dumps({"claudeAiOauth": {"accessToken": "x", "refreshToken": "y"}})
    # Must not raise.
    ctx.snapshot_set("claude", "a@test.com", blob)


def test_snapshot_delete_claude_does_not_read(tmp_path):
    """ctx.snapshot_delete('claude', email) only deletes — never reads."""
    ctx = _make_compliance_ctx(tmp_path)
    _make_claude_seat(ctx, "a@test.com")
    # Must not raise.
    ctx.snapshot_delete("claude", "a@test.com")


def test_usage_refresh_does_not_read_claude_keychain(tmp_path):
    """usage.refresh_live() never reads Claude Keychain items."""
    from acctsw import usage as usage_mod
    ctx = _make_compliance_ctx(tmp_path)
    _make_claude_seat(ctx, "a@test.com")
    with ctx.locked():
        state = ctx.load_state()
        state.save()
    state = ctx.load_state()
    # Must not raise (compliance keychain raises on any Claude read).
    summary = usage_mod.refresh_live(ctx, "claude", force=True)
    assert "claude" in summary


def test_accounts_add_raises_for_claude(tmp_path):
    """accounts.add() must refuse to add Claude seats (they go via claudeseat.signin)."""
    from acctsw import accounts
    ctx = _make_compliance_ctx(tmp_path)
    with ctx.locked():
        state = ctx.load_state()
        with pytest.raises(Exception, match="claude"):
            accounts.add(ctx, state, "claude", email="a@test.com")


def test_switch_does_not_read_claude_keychain(tmp_path):
    """switch() for Claude never reads credential bytes."""
    from acctsw.switch import switch
    ctx = _make_compliance_ctx(tmp_path)
    _make_claude_seat(ctx, "a@test.com")
    _make_claude_seat(ctx, "b@test.com")
    with ctx.locked():
        state = ctx.load_state()
        # Must not raise on the compliance keychain.
        switch(ctx, state, "claude", "b@test.com", save=True)


# --- end to end: the whole Claude lifecycle never reads or writes a Claude login ---------------

def test_sign_in_launch_limit_hop_usage_poll_and_uninstall_never_touch_a_claude_login(
        ctx, monkeypatch, tmp_path):
    """Claude Code alone reads and writes Claude logins. With a Keychain that fails on any read
    or write of a Claude item, the app still signs seats in, launches, hops on a limit, runs its
    usage poll and uninstalls (purge); deleting items is all it may do."""
    import os
    from datetime import timedelta
    from acctsw import bridge, claudeauth, claudehome, claudeseat, install, launcher as L
    from acctsw.util import iso, now
    from tests.test_claudemigrate import ReadTrap

    folders = {}

    def login(ctx_, home, args=()):          # what `claude auth login` does: write its own item
        ctx_.keychain.inner.set_raw(claudehome.service_name(str(home)),
                                    ctx_.cred["claude"].account, "claude code's own login")
        folders[home.name] = f"{chr(ord('a') + len(folders))}@test"
        return 0

    def status(ctx_, home):
        email = folders.get(home.name) if home is not None else None
        return claudeauth.AuthStatus(email=email, logged_in=email is not None,
                                     subscription_type="team")

    trap = ReadTrap(ctx.keychain)
    monkeypatch.setattr(ctx, "keychain", trap)
    monkeypatch.setattr(ctx.cred["claude"], "keychain", trap)
    monkeypatch.setattr(claudeauth, "login", login)
    monkeypatch.setattr(claudeauth, "status", status)
    monkeypatch.setattr(claudehome, "merge_config", lambda *a, **kw: None)

    assert claudeseat.signin(ctx) == 0 and claudeseat.signin(ctx) == 0
    assert set(ctx.load_state().accounts("claude")) == {"a@test", "b@test"}

    root = ctx._claude_real / "projects" / "p"
    root.mkdir(parents=True)
    reset = int((now() + timedelta(hours=2)).timestamp())
    calls = []

    def spawn(argv, output, on_tick=None, *, env=None):
        calls.append(env["CLAUDE_CONFIG_DIR"])
        if len(calls) == 1:
            sid = argv[argv.index("--session-id") + 1]
            (root / f"{sid}.jsonl").write_text(
                json.dumps({"sessionId": sid, "cwd": os.getcwd()}) + "\n"
                + json.dumps({"timestamp": iso(now()), "isApiErrorMessage": True,
                              "error": "rate_limit",
                              "quotaLimits": {"status": "rejected", "resetsAt": reset}}) + "\n")
            assert on_tick()
            return -15
        return 0

    assert L.run(ctx, "claude", [], spawn=spawn,
                 get=lambda *a: pytest.fail("no network call")) == 0
    assert len(calls) == 2 and calls[0] != calls[1]

    assert bridge.handle(ctx, {"action": "usage"})["ok"]
    before = len(trap.deleted)
    install.uninstall(ctx, purge=True, bin_dir=tmp_path / "bin")
    purged = {service for service, _ in trap.deleted[before:]}
    seat_items = {claudehome.service_name(str(ctx.data_dir / "clh" / h)) for h in folders}
    assert seat_items <= purged                                   # --purge removes seat logins
    assert not any(service in seat_items for service, _ in trap.inner._store)
