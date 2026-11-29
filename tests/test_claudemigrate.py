"""The one-time move to Claude seats whose tokens the app never reads, stores or copies."""
import json

import pytest

from acctsw import claudeauth, claudehome, claudemigrate
from tests.conftest import make_claude_blob

ACCOUNT = None  # filled from ctx in each test


def _legacy_seat(ctx, email, *, plan="Max"):
    """A seat as the token-copying versions left it: hashed folder with its own login, the app's
    snapshot copy, no seat["home"]."""
    state = ctx.load_state()
    state.upsert_seat("claude", email, plan=plan)
    state.save()
    folder = claudehome.home_dir(email, ctx.data_dir / "clh")
    folder.mkdir(parents=True, mode=0o700)
    (folder / ".acctsw-seeded").write_text("")
    raw = getattr(ctx.keychain, "inner", ctx.keychain)     # set up behind the trap
    raw.set_raw(claudehome.service_name(str(folder)), ctx.cred["claude"].account,
                make_claude_blob())
    raw.set_raw(ctx.keychain_service, ctx.snapshot_key("claude", email), "copy")
    return folder


def _status(by_folder, stock=None):
    def status(ctx, home):
        if home is None:
            return stock
        email = by_folder.get(home.name)
        return claudeauth.AuthStatus(email=email, logged_in=email is not None,
                                     subscription_type="team")
    return status


class ReadTrap:
    """Fails the test if the migration reads or writes any Claude item; deleting is allowed."""

    def __init__(self, inner):
        self.inner = inner
        self.deleted = []

    def _claude(self, service, account):
        return service.startswith("Claude Code-credentials") or str(account).startswith(
            ("claude:", "__factory__:claude"))

    def get(self, service, account, **kw):
        assert not self._claude(service, account), f"read {service}/{account}"
        return self.inner.get(service, account, **kw)

    get_raw = get

    def set(self, service, account, value):
        assert not self._claude(service, account), f"wrote {service}/{account}"
        return self.inner.set(service, account, value)

    set_raw = set

    def delete(self, service, account):
        self.deleted.append((service, account))
        return self.inner.delete(service, account)


@pytest.fixture
def trap(ctx, monkeypatch):
    t = ReadTrap(ctx.keychain)
    monkeypatch.setattr(ctx, "keychain", t)
    monkeypatch.setattr(ctx.cred["claude"], "keychain", t)
    return t


def test_keeps_every_folder_and_login_and_drops_only_the_apps_copies(ctx, trap):
    a = _legacy_seat(ctx, "a@test")
    b = _legacy_seat(ctx, "b@test", plan="Team")
    trap.inner.set_raw(ctx.keychain_service, "__factory__:claude", "factory")
    assert claudemigrate.run(ctx, status=_status({a.name: "a@test", b.name: "b@test"}))
    state = ctx.load_state()
    for email, folder in (("a@test", a), ("b@test", b)):
        seat = state.get_seat("claude", email)
        assert seat["home"] == folder.name and folder.is_dir()          # recorded, not renamed
        assert seat["signin"]["signed_out"] is False
        assert trap.inner.get_raw(claudehome.service_name(str(folder)),
                                  ctx.cred["claude"].account) is not None  # the seat's own login
        assert trap.inner.get_raw(ctx.keychain_service, ctx.snapshot_key("claude", email)) is None
        assert not (folder / ".acctsw-seeded").exists()
    assert trap.inner.get_raw(ctx.keychain_service, "__factory__:claude") is None
    assert state.data["tools"]["claude"]["compliance"] == claudemigrate.DONE


def test_a_signed_out_or_foreign_folder_marks_sign_in_again_and_keeps_the_seat(ctx, trap):
    a = _legacy_seat(ctx, "a@test")
    b = _legacy_seat(ctx, "b@test")
    claudemigrate.run(ctx, status=_status({b.name: "someone-else@test"}))
    state = ctx.load_state()
    assert set(state.accounts("claude")) == {"a@test", "b@test"}
    assert state.get_seat("claude", "a@test")["signin"]["signed_out"] is True
    assert state.get_seat("claude", "b@test")["signin"]["signed_out"] is True
    assert a.is_dir() and b.is_dir()


def test_stock_login_duplicating_a_signed_in_seat_is_deleted_with_a_notice(ctx, trap):
    a = _legacy_seat(ctx, "a@test")
    stock = ctx.cred["claude"]
    trap.inner.set_raw(stock.service, stock.account, make_claude_blob())
    claudemigrate.run(ctx, status=_status(
        {a.name: "a@test"}, stock=claudeauth.AuthStatus(email="A@test", logged_in=True)))
    assert trap.inner.get_raw(stock.service, stock.account) is None
    assert (stock.service, stock.account) in trap.deleted
    assert ctx.load_state().data["tools"]["claude"]["pending_notice"] == claudemigrate.STOCK_NOTICE


@pytest.mark.parametrize("stock_email, folder_ok", [
    ("personal@test", True),    # plain `claude` is signed in to an account that is no seat
    ("a@test", False),          # the seat's own folder is signed out: stock is the only login
])
def test_any_other_stock_login_is_left_alone(ctx, trap, stock_email, folder_ok):
    a = _legacy_seat(ctx, "a@test")
    stock = ctx.cred["claude"]
    trap.inner.set_raw(stock.service, stock.account, "users-own")
    claudemigrate.run(ctx, status=_status(
        {a.name: "a@test"} if folder_ok else {},
        stock=claudeauth.AuthStatus(email=stock_email, logged_in=True)))
    assert trap.inner.get_raw(stock.service, stock.account) == "users-own"
    assert "pending_notice" not in ctx.load_state().data["tools"]["claude"]


def test_runs_once_and_is_cheap_afterwards(ctx, trap):
    a = _legacy_seat(ctx, "a@test")
    calls = []

    def status(ctx_, home):
        calls.append(home)
        return claudeauth.AuthStatus(email="a@test", logged_in=True) if home else None

    assert claudemigrate.run(ctx, status=status) is True
    n = len(calls)
    assert claudemigrate.run(ctx, status=status) is False
    assert len(calls) == n and claudemigrate.done(ctx)


def test_old_state_and_settings_are_cleaned(ctx, trap):
    _legacy_seat(ctx, "a@test")
    state = ctx.load_state()
    claude = state.data["tools"]["claude"]
    claude.update(captured_stock_digest="x", stock_logged_out=True)
    state.get_seat("claude", "a@test")["warm"] = {"at": "x"}
    state.settings()["keep_warm"] = True
    state.save()
    claudemigrate.run(ctx, status=_status({}))
    state = ctx.load_state()
    claude = state.data["tools"]["claude"]
    assert "captured_stock_digest" not in claude and "stock_logged_out" not in claude
    assert "warm" not in state.get_seat("claude", "a@test")
    assert "keep_warm" not in state.settings()


def test_manifest_records_claude_as_not_stored(ctx, trap):
    ctx.backup_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.backup_dir / "manifest.json"
    path.write_text(json.dumps({"entries": {"claude": {"present": True, "email": "a@test"},
                                            "codex": {"present": True}}}))
    claudemigrate.run(ctx, status=_status({}))
    entries = json.loads(path.read_text())["entries"]
    assert entries["claude"] == {"present": False, "reason": "not stored"}
    assert entries["codex"] == {"present": True}
