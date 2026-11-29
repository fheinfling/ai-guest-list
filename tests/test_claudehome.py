"""Private Claude home management, config sharing and migration. Never use a real Keychain.

After compliance/5-no-token-storage: Claude credential bytes never leave each seat's own home
folder. Keychain access for Claude items is DELETE-ONLY. Tests that relied on snapshot_set/get
or identity/sync_back have been removed; seed() now creates a seat with a random home id.
"""
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from acctsw import accounts
from acctsw.claudehome import new_home_id
from acctsw.credlocations import ClaudeCredLocation
from acctsw.errors import CredentialIdentityMismatch
from acctsw.keychain import SecurityKeychain
from acctsw.switch import switch
from tests.conftest import make_claude_blob


@pytest.fixture
def homes():
    from acctsw import claudehome
    return claudehome


def seed(ctx, email="a@test", _token="a"):
    """Create a Claude seat in state with a random home id and auth status.

    After compliance/5: snapshot_set is a no-op for Claude.  Instead we assign a random
    home id directly in state so ctx.claude_home() resolves correctly.  ``_token`` is
    accepted for call-site compatibility but ignored.
    """
    state = ctx.load_state()
    seat = state.upsert_seat("claude", email)
    if not seat.get("home"):
        seat["home"] = new_home_id()
    seat.setdefault("auth", {"logged_in": True, "email": email, "checked_at": "2026-01-01T00:00:00Z"})
    state.set_active("claude", email)
    state.save()
    return ctx.load_state()


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def test_claude_official_items_use_raw_json(monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: (
        seen.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr="")))
    backend = SecurityKeychain()
    loc = ClaudeCredLocation(backend, "Claude Code-credentials-deadbeef", "tester")
    blob = make_claude_blob()
    loc.set_live(blob)
    assert seen[-1][-1] == blob
    backend.set("snapshots", "a", blob)
    assert seen[-1][-1] != blob  # our snapshots retain their established encoding


@pytest.mark.parametrize("path, expected", [
    (None, ""), ("", ""), ("/tmp/claude-seat", "-01b1bae2"),
    ("/tmp/claude-seat/", "-561ce9c7"), ("/tmp/café", "-0873cca0"),
    ("/tmp/café", "-0873cca0"), ("relative/path", "-fdc1a528"),
    ("/tmp/alias/../home", "-42d152d3"),
])
def test_service_name_preserves_claudes_exact_path_rule(homes, path, expected):
    assert homes.service_name(path) == "Claude Code-credentials" + expected


def test_config_path_default_is_explicit(ctx, homes):
    assert homes.config_path(ctx._claude_real) == ctx._claude_real / ".claude.json"


def test_shared_entries_and_private_identity_and_runtime(ctx, homes):
    seed(ctx)
    real = ctx._claude_real
    put(real / ".claude.json", {"oauthAccount": {"emailAddress": "other@test", "accountUuid": "Y"},
                                "projects": {"/work": {"hasTrustDialogAccepted": True}},
                                "mcpServers": {"local": {"command": "serve"}},
                                "primaryApiKey": "private"})
    for name in ["settings.json", "CLAUDE.md", "history.jsonl", "remote-settings.json", ".credentials.json",
                 ".claude.json.backup.123", ".config.json.lock", "policy-limits.json"]:
        (real / name).write_text("{}")
    (real / "daemon").mkdir()
    (real / "skills").mkdir()
    home = homes.ensure_home(ctx, "a@test")
    for name in ["settings.json", "CLAUDE.md", "history.jsonl", "projects", "skills", "agents", "plugins", "hooks"]:
        assert (home / name).is_symlink(), name
        assert (home / name).resolve() == (real / name).resolve()
    for name in ["remote-settings.json", ".credentials.json", ".claude.json.backup.123", ".config.json.lock",
                 "policy-limits.json", "daemon"]:
        assert not (home / name).exists(), name
    config = json.loads((home / ".claude.json").read_text())
    assert config["oauthAccount"] == {"emailAddress": "a@test"}
    assert config["mcpServers"] == {"local": {"command": "serve"}}
    assert config["projects"]["/work"]["hasTrustDialogAccepted"]
    assert "primaryApiKey" not in config


def test_capture_matching_profile_and_never_share_it(ctx, homes):
    seed(ctx)
    profile = {"emailAddress": "a@test", "organizationUuid": "org", "accountUuid": "a"}
    put(ctx._claude_real / ".claude.json", {"oauthAccount": profile, "mcpServers": {}})
    a = homes.ensure_home(ctx, "a@test")
    assert json.loads((a / ".claude.json").read_text())["oauthAccount"] == profile
    seed(ctx, "b@test", "b")
    b = homes.ensure_home(ctx, "b@test")
    assert json.loads((b / ".claude.json").read_text())["oauthAccount"] == {"emailAddress": "b@test"}
    assert "accountUuid" not in json.loads((b / ".claude.json").read_text())["oauthAccount"]


def test_atomic_rename_shared_file_is_parked_and_new_file_promoted(ctx, homes):
    seed(ctx)
    real = ctx._claude_real
    put(real / "settings.json", {"stock": True})
    home = homes.ensure_home(ctx, "a@test")
    put(home / "replacement", {"seat": True})
    os.replace(home / "replacement", home / "settings.json")
    put(home / "new-shared.json", {"new": True})
    put(home / ".claude.json.backup.123", {"oauthAccount": {"emailAddress": "a@test"}})
    homes.ensure_home(ctx, "a@test", promote=True)
    assert (home / "settings.json").is_symlink()
    assert json.loads((real / "settings.json").read_text()) == {"stock": True}
    parked = list(home.glob("settings.json.orphaned-*"))
    assert len(parked) == 1 and json.loads(parked[0].read_text()) == {"seat": True}
    assert (home / "new-shared.json").is_symlink()
    assert json.loads((real / "new-shared.json").read_text()) == {"new": True}
    assert not (real / ".claude.json.backup.123").exists()
    homes.ensure_home(ctx, "a@test", promote=True)
    assert parked == list(home.glob("settings.json.orphaned-*"))


def test_config_three_way_merge_preserves_other_seat_identity_and_concurrent_edits(ctx, homes):
    seed(ctx)
    real = ctx._claude_real / ".claude.json"
    put(real, {"oauthAccount": {"emailAddress": "stock@test"}, "projects": {"/p": {"hasTrustDialogAccepted": False}},
               "mcpServers": {"old": {"command": "old"}}, "theme": "dark"})
    a = homes.ensure_home(ctx, "a@test")
    seed(ctx, "b@test", "b")
    b = homes.ensure_home(ctx, "b@test")
    ours = json.loads((a / ".claude.json").read_text())
    ours["projects"]["/p"]["hasTrustDialogAccepted"] = True
    ours["mcpServers"]["new"] = {"command": "new"}
    ours["oauthAccount"] = {"emailAddress": "a@test", "accountUuid": "a"}
    put(a / ".claude.json", ours)
    stock = json.loads(real.read_text())
    stock["theme"] = "light"
    put(real, stock)
    homes.merge_config(ctx, "a@test")
    homes.merge_config(ctx, "b@test")
    shared = json.loads(real.read_text())
    bconfig = json.loads((b / ".claude.json").read_text())
    assert shared["projects"]["/p"]["hasTrustDialogAccepted"] is True
    assert shared["mcpServers"]["new"] == {"command": "new"}
    assert shared["theme"] == "light"
    assert shared["oauthAccount"] == {"emailAddress": "stock@test"}
    assert bconfig["oauthAccount"] == {"emailAddress": "b@test"}
    assert bconfig["projects"] == shared["projects"]
    assert bconfig["mcpServers"] == shared["mcpServers"]


def test_config_conflict_keeps_canonical_without_parking_private_copy(ctx, homes):
    seed(ctx)
    real = ctx._claude_real / ".claude.json"
    put(real, {"theme": "old", "mcpServers": {"removed": {}}})
    home = homes.ensure_home(ctx, "a@test")
    config = json.loads((home / ".claude.json").read_text())
    config["theme"] = "seat"
    del config["mcpServers"]["removed"]
    put(home / ".claude.json", config)
    put(real, {"theme": "stock", "mcpServers": {"removed": {}}})
    homes.merge_config(ctx, "a@test")
    assert json.loads(real.read_text()) == {"theme": "stock", "mcpServers": {}}
    assert not list(home.glob(".claude.json.orphaned-*"))
    assert json.loads((home / ".claude.json").read_text()) == {**config, "theme": "stock"}


def test_legacy_config_and_default_global_config_location(ctx, homes):
    seed(ctx)
    ctx.claude_config_explicit = False
    put(ctx._claude_real.parent / ".claude.json", {"mcpServers": {"default": {}}})
    home = homes.ensure_home(ctx, "a@test")
    assert "default" in json.loads((home / ".claude.json").read_text())["mcpServers"]
    put(ctx._claude_real / ".config.json", {"mcpServers": {"legacy": {}}})
    homes.ensure_home(ctx, "a@test")
    assert "legacy" in json.loads((home / ".claude.json").read_text())["mcpServers"]
    assert not (home / ".config.json").exists()


def test_removing_home_deletes_item_and_links_but_preserves_real_shared_files(ctx, homes):
    state = seed(ctx)
    home = homes.ensure_home(ctx, "a@test")
    put(ctx._claude_real / "projects" / "p" / "session.jsonl", {"data": "keep"})
    assert accounts.remove(ctx, state, "claude", "a@test")
    assert not home.exists()
    # snapshot_get always returns None for Claude after compliance/5
    assert ctx.snapshot_get("claude", "a@test") is None
    assert (ctx._claude_real / "projects" / "p" / "session.jsonl").exists()


def test_home_root_cannot_redirect_writes_into_user_directory(ctx, homes, tmp_path):
    seed(ctx)
    home = ctx.claude_home("a@test")
    home.parent.mkdir(parents=True)
    real = tmp_path / "elsewhere"
    real.mkdir()
    home.symlink_to(real, target_is_directory=True)
    with pytest.raises(CredentialIdentityMismatch, match="private"):
        homes.ensure_home(ctx, "a@test")
    assert not list(real.iterdir())


def test_new_nested_config_edits_merge_without_losing_other_projects(homes):
    result, conflict = homes._merge({}, {"projects": {"a": {"hasTrustDialogAccepted": True}}},
                                    {"projects": {"b": {"hasTrustDialogAccepted": True}}})
    assert result == {"projects": {"a": {"hasTrustDialogAccepted": True}, "b": {"hasTrustDialogAccepted": True}}}
    assert conflict is False


@pytest.mark.parametrize("name", [
    ".claude.json", ".config.json", ".claude.json.backup", ".credentials.json",
    ".acctsw-shared.json", ".acctsw-seeded", "backups", "statsig", "remote-settings.json",
    "policy-limits.json", "managed-settings.json", "hfi-auth.json", ".session_ingress_token",
    "daemon", "daemon.json", "jobs", "teams", "usage-data",
])
def test_private_entry_symlinks_are_unlinked_and_never_promoted(ctx, homes, name):
    seed(ctx)
    real, home = ctx._claude_real, ctx.claude_home("a@test")
    real.mkdir(parents=True)
    put(real / name, {})
    home.mkdir(parents=True)
    (home / name).symlink_to(real / name)
    homes.ensure_home(ctx, "a@test", promote=True)
    assert not (home / name).is_symlink()
    if name not in (".claude.json", ".acctsw-shared.json", ".acctsw-seeded"):
        assert not (home / name).exists()
    assert json.loads((real / name).read_text()) == {}


@pytest.mark.parametrize("field", [
    "mcpServers", "hasCompletedOnboarding", "lastOnboardingVersion", "theme",
    "preferredNotifChannel", "editorMode", "verbose", "model", "autoUpdates",
    "shiftEnterKeyBindingInstalled", "hasCompletedProjectOnboarding",
])
def test_shared_config_fields_follow_canonical_updates_and_publish_seat_changes(ctx, homes, field):
    seed(ctx)
    real = ctx._claude_real / ".claude.json"
    put(real, {field: {"initial": True}})
    home = homes.ensure_home(ctx, "a@test")
    config = json.loads((home / ".claude.json").read_text())
    assert config[field] == {"initial": True}
    config[field]["seat"] = True
    put(home / ".claude.json", config)
    homes.merge_config(ctx, "a@test")
    assert json.loads(real.read_text())[field] == {"initial": True, "seat": True}
    put(real, {field: {"stock": True}})
    homes.merge_config(ctx, "a@test")
    assert json.loads((home / ".claude.json").read_text())[field] == {"stock": True}


def test_wrong_and_dangling_shared_links_are_repaired_only_on_promoting_heal(ctx, homes, tmp_path):
    seed(ctx)
    home = homes.ensure_home(ctx, "a@test")
    (home / "skills").unlink()
    (home / "skills").symlink_to(tmp_path / "gone")
    homes.ensure_home(ctx, "a@test")
    assert (home / "skills").resolve() == (ctx._claude_real / "skills").resolve()
    (home / "dangling").symlink_to(tmp_path / "gone")
    homes.ensure_home(ctx, "a@test", promote=True)
    assert not (home / "dangling").is_symlink()


@pytest.mark.parametrize("raw", ['[]', 'null', 'true', '"string"', 'broken{'])
def test_invalid_config_is_preserved_and_cannot_be_rewritten(ctx, homes, raw):
    seed(ctx)
    path = ctx._claude_real / ".claude.json"
    path.parent.mkdir(parents=True)
    path.write_text(raw)
    with pytest.raises((ValueError, json.JSONDecodeError)):
        homes.ensure_home(ctx, "a@test")
    assert path.read_text() == raw


def test_switch_triggers_merge_and_shared_config_propagates_to_real(ctx, homes):
    """switch() for Claude calls ensure_home which calls merge_config; shared fields propagate."""
    state = seed(ctx)
    real = ctx._claude_real / ".claude.json"
    put(real, {"mcpServers": {"keep": {}}})
    home = homes.ensure_home(ctx, "a@test")
    config = json.loads((home / ".claude.json").read_text())
    config["mcpServers"]["added"] = {"command": "new"}
    # oauthAccount is seat-private (not in SHARED_CONFIG), so it stays in the seat only.
    config["oauthAccount"] = {"emailAddress": "a@test", "accountUuid": "uuid"}
    put(home / ".claude.json", config)
    switch(ctx, state, "claude", "a@test", sync=False)
    real_config = json.loads(real.read_text())
    # mcpServers is shared — merged back to real
    assert real_config["mcpServers"] == {"keep": {}, "added": {"command": "new"}}


def test_home_permissions_are_repaired_and_private_files_have_private_modes(ctx, homes):
    state = seed(ctx)
    put(ctx._claude_real / ".claude.json", {"mcpServers": {"existing": {}}})
    home = homes.ensure_home(ctx, "a@test")
    os.chmod(home, 0o755)  # deliberately too open (temp test dir): ensure_home must repair it to 0700
    # Add a new server to the seat config so merge_config has a change to publish to the stock file.
    config = json.loads((home / ".claude.json").read_text())
    config["mcpServers"]["new"] = {}
    put(home / ".claude.json", config)
    homes.ensure_home(ctx, "a@test")
    assert home.stat().st_mode & 0o777 == 0o700
    # .acctsw-seeded is no longer created by ensure_home after compliance/5; check the two that are.
    for name in (".claude.json", ".acctsw-shared.json"):
        assert (home / name).stat().st_mode & 0o777 == 0o600
    switch(ctx, state, "claude", "a@test", sync=False)
    assert (ctx._claude_real / ".claude.json").stat().st_mode & 0o777 == 0o600


def test_all_well_known_shared_directories_exist_before_first_child(ctx, homes):
    seed(ctx)
    home = homes.ensure_home(ctx, "a@test")
    for name in ("projects", "skills", "agents", "plugins", "commands", "hooks", "tasks", "todos",
                 "plans", "file-history", "session-env", "shell-snapshots", "debug", "ide"):
        assert (home / name).is_symlink() and (home / name).is_dir(), name


def test_private_prefixes_exclude_new_backup_and_cache_variants(ctx, homes):
    seed(ctx)
    home = homes.ensure_home(ctx, "a@test")
    for prefix in (".claude.json", ".config.json", ".credentials", ".acctsw-", "remote-settings", "policy-limits"):
        name = prefix + '.new-variant'
        put(home / name, {"seat": True})
        put(ctx._claude_real / name, {"stock": True})
    homes.ensure_home(ctx, "a@test", promote=True)
    for prefix in (".claude.json", ".config.json", ".credentials", ".acctsw-", "remote-settings", "policy-limits"):
        name = prefix + '.new-variant'
        assert not (home / name).is_symlink()
        assert json.loads((home / name).read_text()) == {"seat": True}
        assert json.loads((ctx._claude_real / name).read_text()) == {"stock": True}


def test_existing_shared_real_file_waits_for_safe_promotion(ctx, homes):
    seed(ctx)
    home = homes.ensure_home(ctx, "a@test")
    put(home / "new-file", {"seat": True})
    put(ctx._claude_real / "new-file", {"stock": True})
    homes.ensure_home(ctx, "a@test")
    assert not (home / "new-file").is_symlink()
    assert json.loads((home / "new-file").read_text()) == {"seat": True}


def test_default_ensure_does_not_promote_real_files(ctx, homes):
    seed(ctx)
    home = homes.ensure_home(ctx, "a@test")
    put(home / "new-shared", {"seat": True})
    homes.ensure_home(ctx, "a@test")
    assert not (ctx._claude_real / "new-shared").exists()
    assert not (home / "new-shared").is_symlink()


def test_custom_real_home_is_the_exact_sharing_source(ctx, homes, tmp_path):
    seed(ctx)
    custom = tmp_path / "custom-real"
    ctx.claude_real = custom
    assert ctx._claude_real == custom
    home = homes.ensure_home(ctx, "a@test")
    assert home.parent == ctx.data_dir / "clh"
    assert (home / "projects").resolve() == (custom / "projects").resolve()
    ctx.claude_real = None
    from acctsw import paths
    assert ctx._claude_real == paths.CLAUDE_CONFIG_DIR


@pytest.mark.parametrize("explicit,marker,secure", [
    (False, None, None), (True, None, None), (True, "0", None),
    (False, "1", None), (True, None, "/secure-override"),
])
def test_default_context_uses_the_official_stock_item_and_injected_backend(ctx, homes, monkeypatch,
                                                                          explicit, marker, secure):
    from acctsw import context, paths
    monkeypatch.setattr(context, "SecurityKeychain", lambda: ctx.keychain)
    monkeypatch.setattr(context, "which_tool", lambda _: None)
    monkeypatch.setattr(paths, "CLAUDE_CONFIG_DIR", ctx.claude_real)
    # A supervised session exports the whole ACCTSW_CLAUDE_* set (STOCK_CONFIG is "" when the shared
    # dir is implicit); running the suite from one must not leak that empty stock config in here.
    for name in ("CLAUDE_CONFIG_DIR", "ACCTSW_CLAUDE_SHARED_EXPLICIT", "ACCTSW_CLAUDE_STOCK_CONFIG",
                 "CLAUDE_SECURESTORAGE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    if explicit:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(ctx.claude_real))
    if marker is not None:
        monkeypatch.setenv("ACCTSW_CLAUDE_SHARED_EXPLICIT", marker)
    if secure is not None:
        monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", secure)
    made = context.Context.default()
    is_explicit = marker == "1" if marker is not None else explicit
    assert made.keychain is ctx.keychain
    assert made.claude_real == ctx.claude_real
    assert made.claude_config_explicit is is_explicit
    expected = secure if secure is not None else str(ctx.claude_real) if is_explicit else None
    assert made.cred["claude"].service == homes.service_name(expected)


def test_switch_calls_ensure_home_for_claude(ctx, homes):
    """switch() for a Claude seat calls ensure_home — no credential bytes involved."""
    state = seed(ctx)
    switch(ctx, state, "claude", "a@test", sync=False, mirror=False)
    assert ctx.claude_home("a@test").is_dir()


def test_raw_keychain_command_addresses_the_exact_official_item(monkeypatch):
    calls = []
    def run(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    SecurityKeychain("/fake/security").set_raw("Claude Code-credentials-aabbccdd", "tester", '{"token":"raw"}')
    assert calls == [(["/fake/security", "add-generic-password", "-U", "-s",
                       "Claude Code-credentials-aabbccdd", "-a", "tester", "-w", '{"token":"raw"}'],
                      {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace"})]


def test_baseline_symlink_cannot_inject_someone_elses_merge_history(ctx, homes):
    seed(ctx)
    real, home = ctx._claude_real, ctx.claude_home("a@test")
    put(real / ".claude.json", {"mcpServers": {"keep": {}}})
    put(real / ".acctsw-shared.json", {"mcpServers": {"keep": {}}})
    home.mkdir(parents=True)
    (home / ".acctsw-shared.json").symlink_to(real / ".acctsw-shared.json")
    homes.ensure_home(ctx, "a@test")
    assert json.loads((home / ".claude.json").read_text())["mcpServers"] == {"keep": {}}
    assert json.loads((real / ".claude.json").read_text())["mcpServers"] == {"keep": {}}


def test_matching_migration_profile_is_kept_when_config_is_parked(ctx, homes):
    # A conflict parks the path, but its local identity must survive without being invented anew.
    seed(ctx)
    home = homes.ensure_home(ctx, "a@test")
    put(home / ".claude.json", {"oauthAccount": {"emailAddress": "a@test", "accountUuid": "keep"},
                                "theme": "seat"})
    put(home / ".acctsw-shared.json", {"theme": "old"})
    put(ctx._claude_real / ".claude.json", {"theme": "stock"})
    homes.merge_config(ctx, "a@test")
    assert json.loads((home / ".claude.json").read_text())["oauthAccount"] == {
        "emailAddress": "a@test", "accountUuid": "keep"}


def test_canonical_claude_path_rejects_managed_homes_but_honors_custom_dirs(tmp_path, monkeypatch):
    from acctsw import paths
    monkeypatch.setattr(paths, "HOME", tmp_path)
    monkeypatch.setattr(paths, "CLAUDE_HOMES", tmp_path / "store" / "clh")
    monkeypatch.setattr(paths, "CODEX_HOMES", tmp_path / "store" / "ch")
    monkeypatch.delenv("ACCTSW_CLAUDE_SHARED_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert paths._canonical_claude_home() == tmp_path / ".claude"
    custom = tmp_path / "custom"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
    assert paths._canonical_claude_home() == custom
    for root in (paths.CLAUDE_HOMES, paths.CODEX_HOMES):
        private = root / "seat"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(private))
        assert paths._canonical_claude_home() == tmp_path / ".claude"
        monkeypatch.setenv("ACCTSW_CLAUDE_SHARED_DIR", str(custom))
        assert paths._canonical_claude_home() == custom
        monkeypatch.delenv("ACCTSW_CLAUDE_SHARED_DIR")
        private.mkdir(parents=True)
        alias = tmp_path / (root.name + "-alias")
        alias.symlink_to(private, target_is_directory=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(alias))
        assert paths._canonical_claude_home() == tmp_path / ".claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative/config/")
    assert paths._canonical_claude_home() == Path("relative/config")


def test_missing_identity_is_not_set_during_merge(ctx, homes):
    """merge_config does not invent an oauthAccount for a seat that has none in its .claude.json."""
    seed(ctx)
    home = homes.ensure_home(ctx, "a@test")
    put(home / ".claude.json", {"theme": "dark"})
    homes.merge_config(ctx, "a@test")
    assert "oauthAccount" not in json.loads((home / ".claude.json").read_text())


def test_claude_promotion_does_not_inherit_codex_specific_exclusions(ctx, homes):
    seed(ctx)
    home = homes.ensure_home(ctx, "a@test")
    put(home / "auth.json", {"plugin": "shared data"})
    put(home / "packages" / "metadata", {"plugin": "shared data"})
    homes.ensure_home(ctx, "a@test", promote=True)
    assert (home / "auth.json").is_symlink()
    assert (home / "packages").is_symlink()
    assert (ctx._claude_real / "packages" / "metadata").is_file()


def test_default_stock_path_has_no_explicit_config_value(ctx):
    ctx.claude_config_explicit = False
    assert ctx._claude_config_value is None
