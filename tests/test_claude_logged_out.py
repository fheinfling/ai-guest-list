"""A supervised Claude child that shows its own "Not logged in · Please run /login" banner.

Whatever the cause (another tool rewrote or deleted the seat's item, an old engine left it base64, a
race), the seat usually still has a good login: put it back where THAT child reads it, as raw JSON,
and restart on the same seat with resume. Only a seat with no usable login takes the dead-seat hop.
"""
import json

import pytest

from acctsw import accounts, claudehome, claudesync
from acctsw import launcher as L
from acctsw.keychain import _encode
from tests.conftest import make_claude_blob, strip_settings_arg
from tests.test_usage import claude_ok_body

BANNER = "⏺ Not logged in · Please run /login\n".encode()


def setup(ctx):
    for email, token in [("b@test", "b"), ("a@test", "a")]:
        ctx.cred["claude"].set_live(make_claude_blob().replace('"x"', json.dumps(token)))
        accounts.add(ctx, ctx.load_state(), "claude", email=email)
    assert ctx.load_state().active("claude") == "a@test"


def _item(ctx, env):
    """The exact item a child with this env reads: keyed by its CLAUDE_CONFIG_DIR string."""
    return claudehome.service_name(env["CLAUDE_CONFIG_DIR"]), ctx.cred["claude"].account


def _ok(seen):
    def get(url, headers, timeout):
        seen.append(headers["Authorization"])
        return 200, claude_ok_body()
    return get


# --- detection --------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Not logged in · Please run /login",
    "⏺ Not logged in · Please run /login\n",
    "  ⎿  Not logged in · Please run /login\n> ",
    "? for shortcuts                     Not logged in · Run /login",
    "\x1b[31mNot logged in\x1b[39m · Run \x1b[1m/login\x1b[22m\r\n",
    "Not logged in · Please run\n/login\n",              # wrapped by the terminal
    "Not logged in • Run /login   ",                     # a different separator glyph
    "Login expired · Please run /login\n",
    "OAuth token revoked · Please run /login\n",
    "Missing API key · Run /login\n",
])
def test_detects_claude_logged_out_banners(text):
    assert L.detect_logged_out("claude", text)


@pytest.mark.parametrize("text", [
    "you are not logged in, please run /login to fix it",
    "If it says you're not logged in · run /login and retry",
    "the banner reads Not logged in · Please run /login.",
    "Claude showed `Not logged in · Run /login` in the status line",
    'assert detect("Not logged in · Please run /login")',
    "Not logged in · Please run /login to continue",
    "It said: Not logged in · Run /login\n",
    "Not logged in. Please run /login\n",
    "Then: Please run /login\n",
    "12 + Not logged in · Please run /login\n",
])
def test_prose_about_being_logged_out_is_not_the_banner(text):
    assert not L.detect_logged_out("claude", text)
    assert L.detect_event("claude", text) is None


def test_logged_out_banner_is_claude_only():
    assert not L.detect_logged_out("codex", "Not logged in · Run /login\n")


@pytest.mark.parametrize("damage", ["wiped", "no_snapshot"])
def test_seat_without_a_usable_login_takes_the_dead_seat_hop(ctx, damage):
    setup(ctx)
    calls, msgs = [], []
    wiped = json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": "", "expiresAt": 0}})

    def spawn(argv, output, on_tick=None, *, env=None):
        calls.append((argv, env["CLAUDE_CONFIG_DIR"]))
        if len(calls) == 1:
            if damage == "wiped":   # Claude's own verdict on the bytes it held (invalid_grant)
                ctx.keychain.set_raw(*_item(ctx, env), wiped)
            else:
                ctx.keychain.delete(*_item(ctx, env))
                if damage == "no_snapshot":
                    ctx.keychain.delete(ctx.keychain_service, ctx.snapshot_key("claude", "a@test"))
            assert output(BANNER)
            return 1
        assert strip_settings_arg(argv) == ["claude", "--resume", "s1", "continue"]
        return 0

    def get(url, headers, timeout):
        return (401, "") if headers["Authorization"] == "Bearer a" else (200, claude_ok_body())

    assert L.run(ctx, "claude", ["--session-id", "s1"], spawn=spawn, get=get,
                 notify=msgs.append) == 0
    assert [home for _, home in calls] == [str(ctx.claude_home(e)) for e in ("a@test", "b@test")]
    assert any("sign in again" in m and "hopping to b@test" in m for m in msgs)
    if damage == "wiped":
        assert ctx.keychain.get_raw(claudehome.service_name(str(ctx.claude_home("a@test"))),
                                    ctx.cred["claude"].account) == wiped   # never overwritten


def test_prose_in_a_live_session_never_restarts_it(ctx):
    setup(ctx)
    calls = []

    def spawn(argv, output, on_tick=None, *, env=None):
        calls.append(argv)
        for line in (b"you are not logged in, please run /login to fix it\n",
                     "the banner reads Not logged in · Please run /login.\n".encode(),
                     "Claude showed `Not logged in · Run /login`\n".encode()):
            assert not output(line)
        return 0

    assert L.run(ctx, "claude", ["--session-id", "s1"], spawn=spawn,
                 get=lambda *a: pytest.fail("prose must not even probe")) == 0
    assert len(calls) == 1




def _auth_status(logged_in_by_home):
    """Fake `claude auth status`: logged in or not, per seat folder name."""
    from acctsw import claudeauth

    def status(ctx, home):
        return claudeauth.AuthStatus(email="x@test",
                                     logged_in=logged_in_by_home.get(home.name, False))
    return status


def test_banner_on_a_seat_still_logged_in_restarts_the_same_seat_without_continue(ctx,
                                                                                  monkeypatch):
    """`claude auth status` says the seat's own folder is still signed in: restart there and
    resume — no token is read or restored, and no automatic prompt is sent."""
    from acctsw import claudeauth
    setup(ctx)
    a = ctx.claude_home("a@test").name
    monkeypatch.setattr(claudeauth, "status", _auth_status({a: True}))
    calls = []

    def spawn(argv, output, on_tick=None, *, env=None):
        calls.append((strip_settings_arg(argv), env["CLAUDE_CONFIG_DIR"]))
        if len(calls) == 1:
            assert output(BANNER)
            return 1
        return 0

    assert L.run(ctx, "claude", ["--session-id", "s1"], spawn=spawn,
                 get=lambda *a: pytest.fail("no network call")) == 0
    assert calls[1] == (["claude", "--resume", "s1"], str(ctx.claude_home("a@test")))


def test_banner_on_a_logged_out_seat_hops_and_continues(ctx, monkeypatch):
    from acctsw import claudeauth
    setup(ctx)
    b = ctx.claude_home("b@test").name
    monkeypatch.setattr(claudeauth, "status", _auth_status({b: True}))
    calls = []

    def spawn(argv, output, on_tick=None, *, env=None):
        calls.append((strip_settings_arg(argv), env["CLAUDE_CONFIG_DIR"]))
        if len(calls) == 1:
            assert output(BANNER)
            return 1
        return 0

    assert L.run(ctx, "claude", ["--session-id", "s1"], spawn=spawn,
                 get=lambda *a: pytest.fail("no network call")) == 0
    assert calls[1] == (["claude", "--resume", "s1", L.AUTO_CONTINUE_PROMPT],
                        str(ctx.claude_home("b@test")))


def test_a_banner_right_after_a_same_seat_restart_takes_the_dead_seat_hop(ctx, monkeypatch):
    """Loop guard: a seat that says "logged in" but keeps showing the banner is left behind."""
    from acctsw import claudeauth
    setup(ctx)
    a, b = ctx.claude_home("a@test").name, ctx.claude_home("b@test").name
    monkeypatch.setattr(claudeauth, "status", _auth_status({a: True, b: True}))
    homes = []

    def spawn(argv, output, on_tick=None, *, env=None):
        homes.append(env["CLAUDE_CONFIG_DIR"])
        if len(homes) <= 2:
            assert output(BANNER)
            return 1
        return 0

    assert L.run(ctx, "claude", ["--session-id", "s1"], spawn=spawn,
                 get=lambda *a: pytest.fail("no network call")) == 0
    assert homes == [str(ctx.claude_home(e)) for e in ("a@test", "a@test", "b@test")]
