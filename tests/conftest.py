"""Shared fixtures: an isolated engine Context backed by a temp dir + in-memory keychain.

No unit test ever touches the real ~/.codex/auth.json or the real macOS Keychain.
"""
import base64
import json
import socket

import pytest

from acctsw import paths as P
from acctsw import install as install_mod
from acctsw.context import Context


def make_codex_blob(email: str, account_id: str | None = None, *,
                    user_id: str | None = None) -> str:
    """A minimal auth.json whose id_token JWT carries the given email. ``account_id`` is the ChatGPT
    account/workspace; it DEFAULTS to a distinct per-email id so separate seats model separate
    subscriptions — pass the SAME id to model one subscription. ``user_id`` is the PERSON inside it
    (what the fingerprint keys on): two seats with one account_id and DIFFERENT user ids model
    Team/Business colleagues, the same user_id models one login twice. Omitting it reproduces a
    pre-user-id blob, where the fingerprint falls back to the account id."""
    claims: dict = {"email": email}
    if user_id is not None:
        claims["https://api.openai.com/auth"] = {"chatgpt_account_id": account_id,
                                                 "chatgpt_user_id": user_id}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    id_token = f"header.{payload}.sig"
    return json.dumps({"auth_mode": "ChatGPT", "tokens": {"id_token": id_token, "access_token": "a",
                       "refresh_token": "r", "account_id": account_id or f"acct:{email}"}})


def make_claude_blob(sub: str = "max") -> str:
    return json.dumps({"claudeAiOauth": {"accessToken": "x", "refreshToken": "y",
                       "expiresAt": 0, "scopes": [], "subscriptionType": sub}})


@pytest.fixture(autouse=True)
def _isolate_tool_config_dirs(tmp_path, monkeypatch):
    """Point the TOOL config dirs at tmp for every test, not just the data store.

    `headroom._config_dir` reads the module-level `paths.CODEX_HOME` / `CLAUDE_CONFIG_DIR`, so a test
    that reaches cleanup without patching them edits the DEVELOPER'S REAL ~/.codex/config.toml and
    ~/.claude/settings.json — on a machine with legacy routing that is a real surgical cleanup of
    real files, using a tmp store that has none of the real backups. Autouse so no future test can
    forget; tests needing to inspect these dirs still monkeypatch them explicitly.
    """
    monkeypatch.setattr(P, "CODEX_HOME", tmp_path / "_home_codex")
    monkeypatch.setattr(P, "CLAUDE_CONFIG_DIR", tmp_path / "_home_claude")
    # Supervision status is included in every bridge snapshot. Keep both its read-only rc probe and
    # toggle/bootstrap writes inside tmp so no test ever inspects or edits the developer's shell rc.
    monkeypatch.setattr(install_mod, "BIN_DIR", tmp_path / "_home_local" / "bin")
    monkeypatch.setattr(install_mod.Path, "home", classmethod(lambda cls: tmp_path / "_home"))
    # ensure_launchers probes a kept wrapper by RUNNING it. Tests opt in with an explicit `probe=`
    # (fake wrappers in tmp only), so no test executes a fixture wrapper by accident.
    monkeypatch.setattr(install_mod, "_probe_engine", lambda exe: None)
    monkeypatch.setattr(install_mod, "_WRAPPER_DRIFT", None)


@pytest.fixture(autouse=True)
def _planless_fixture_seats_share_a_kind(request, monkeypatch):
    """Most fixture seats are stored without a plan, and the tests built on them model ordinary
    same-kind hops. seatkind rightly treats a missing plan as unknown, and every move involving an
    unknown kind as a business/personal crossing that needs approval. Give a MISSING plan one shared
    kind here so those tests keep exercising what they were written for. A named plan (even an
    unrecognized one) keeps its real kind, and tests marked ``crossings`` see the real rule."""
    if request.node.get_closest_marker("crossings"):
        return
    from acctsw import seatkind
    real = seatkind.kind

    def kind(seat):
        plan = seat.get("plan") if isinstance(seat, dict) else seat
        return "personal" if plan is None or plan == "" else real(seat)
    monkeypatch.setattr(seatkind, "kind", kind)


@pytest.fixture(autouse=True)
def _clear_process_start_caches():
    """Drop the pid → ``ps`` start-time caches around every test.

    Both caches are keyed on ``os.getpid()``, which in production is the supervisor's own pid and a
    value that never changes — so caching it is correct there. Under pytest every test shares one
    pid, so a test that monkeypatches ``_proc_start`` to return a fake start leaves that fake in the
    cache after its monkeypatch is undone. A later test then writes the fake into a session
    heartbeat while the real ``ps`` reports the true start, the two disagree, and a live session
    reads as dead — a failure that only appears when the files run in the same process, and points
    at the wrong module when it does.
    """
    from acctsw import appalive, session
    for cache in (session._START_CACHE, appalive._START_CACHE):
        cache.clear()
    yield
    for cache in (session._START_CACHE, appalive._START_CACHE):
        cache.clear()


@pytest.fixture
def ctx(tmp_path):
    c = Context.for_test(tmp_path)
    c.ensure_dirs()
    return c


@pytest.fixture(autouse=True)
def _no_background_auth_refresh(request, monkeypatch):
    """Only dedicated poll tests start background auth refresh workers."""
    if not request.node.get_closest_marker("keep_warm_poll"):
        from acctsw import bridge
        monkeypatch.setattr(bridge, "_start_auth_refresh", lambda _ctx: None)


@pytest.fixture(autouse=True)
def _claude_store_already_migrated(request, monkeypatch):
    """Test stores start migrated; the migration has its own tests (test_claudemigrate)."""
    if request.module.__name__.endswith("test_claudemigrate"):
        return
    from acctsw import claudemigrate
    monkeypatch.setattr(claudemigrate, "done", lambda ctx: True)


@pytest.fixture(autouse=True)
def _never_run_the_real_claude_auth(request, monkeypatch):
    """`claude auth status/login` must never reach the installed Claude binary from a test: a test
    that needs an answer fakes claudeauth.status/login (or subprocess.run) itself. The claudeauth
    unit tests fake subprocess.run and check which binary is chosen, so they keep the real lookup."""
    from acctsw import claudeauth
    if request.module.__name__.endswith("test_claudeauth"):
        return
    monkeypatch.setattr(claudeauth, "_claude_exe", lambda ctx: "/nonexistent/claude-in-tests")


def strip_settings_arg(argv: list) -> list:
    """Remove the '--settings <json>' pair injected by the launcher's status-line hook.

    Use in test assertions that check the exact argv passed to spawn:
        assert strip_settings_arg(argv) == ["claude", "--session-id", ...]
    """
    if len(argv) >= 3 and argv[1] == "--settings":
        return [argv[0], *argv[3:]]
    return argv


def write_claude_recording(ctx, email: str, used_pct: float = 100.0,
                           future_reset_secs: float = 3600.0) -> None:
    """Write a fake status-line recording for a Claude seat.

    Call this before spawning Claude in a test to simulate the status-line hook having
    reported usage, so _claude_recording_says() returns "confirmed" (used_pct >= 100) or
    "dismissed" (used_pct < 90) instead of "unknown".
    """
    import time as _time
    import json as _json
    seat_id = ctx.claude_home(email).name
    seat_dir = ctx.data_dir / "claude-usage" / seat_id
    seat_dir.mkdir(parents=True, exist_ok=True)
    recording = {
        "recorded_at": _time.time(),
        "rate_limits": {
            "five_hour": {
                "used_percentage": used_pct,
                "resets_at": _time.time() + future_reset_secs,
            }
        },
    }
    (seat_dir / "test-session.json").write_text(_json.dumps(recording))


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """HTTP tests inject transports or urllib handlers; no test may open a real connection."""
    def offline(*_args, **_kwargs):
        raise OSError("network disabled in tests")
    monkeypatch.setattr(socket, "create_connection", offline)
