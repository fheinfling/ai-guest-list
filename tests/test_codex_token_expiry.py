"""Local Codex access-token expiry is not evidence of a signed-out session."""
import base64
import json
from contextlib import contextmanager
from datetime import timedelta

import pytest

from acctsw import accounts, codexhome, session, usage
from acctsw.util import iso, now
from tests.conftest import make_claude_blob, make_codex_blob
from tests.test_usage import claude_ok_body, codex_ok_body


def _jwt(claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.sig"


def _blob(expiry, *, refresh="refresh-credential"):
    value = json.loads(make_codex_blob("person@example.test"))
    value["tokens"].update(access_token=_jwt({"exp": expiry}), refresh_token=refresh)
    return json.dumps(value)


@pytest.mark.parametrize("blob", [
    None, "invalid", "null", "[]", "{}", '{"tokens": []}',
    '{"tokens": {"access_token": 1}}', '{"tokens": {"access_token": "broken"}}',
    json.dumps({"tokens": {"access_token": _jwt([])}}),
    json.dumps({"tokens": {"access_token": _jwt({})}}),
    *[_blob(expiry) for expiry in [None, True, "1", 0, -1, float("inf"), float("nan")]],
])
def test_unknown_expiry_is_not_proof(blob):
    assert usage._codex_access_token_expired(blob) is False


def test_expiry_boundary_matches_claude(monkeypatch):
    at = now()
    monkeypatch.setattr(usage, "now", lambda: at)
    assert usage._codex_access_token_expired(_blob(at.timestamp())) is True
    assert usage._codex_access_token_expired(_blob(at.timestamp() + 1)) is False


@pytest.mark.parametrize("refresh", [None, "", "refresh-credential"])
def test_expiry_classification_requires_refresh_credential(refresh):
    result = usage._fetch_for("codex", _blob(1, refresh=refresh), lambda *_: (401, "{}"), None)
    assert result.error == ("token_expired" if refresh else "unauthorized")


def test_unexpired_rejection_does_not_trust_provider_prose():
    blob = _blob((now() + timedelta(hours=1)).timestamp())
    result = usage._fetch_for("codex", blob, lambda *_: (401, '{"error":"token expired"}'), None)
    assert result.error == "unauthorized"


@pytest.mark.parametrize("status", [200, 403, 429, 0])
def test_expiry_does_not_override_other_results(status):
    result = usage._fetch_for("codex", _blob(1), lambda *_: (status, codex_ok_body()), None)
    assert result.error != "token_expired"


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("case", ["active", "supervised", "no_refresh", "valid"])
def test_usage_preserves_credentials_when_rotation_is_forbidden(ctx, monkeypatch, live, case):
    email = "person@example.test"
    expiry = (now() + timedelta(hours=1)).timestamp() if case == "valid" else 1
    blob = _blob(expiry, refresh=None if case == "no_refresh" else "refresh-credential")
    state = ctx.load_state()
    seat = state.upsert_seat("codex", email)
    state.set_active("codex", email if case == "active" else None)
    ctx.snapshot_set("codex", email, blob)
    canonical = blob if case == "active" else make_codex_blob("other@example.test")
    ctx.cred["codex"].set_live(canonical)
    state.save()
    monkeypatch.setattr(session, "active_session", lambda *a, **kw:
                        {"email": email} if case == "supervised" else None)

    def no_rotation(*args, **kwargs):
        pytest.fail("usage must not rotate a credential owned by a tool or lacking expiry proof")

    monkeypatch.setattr(usage, "refresh_codex_blob", no_rotation)
    canonical_path = ctx._codex_real / "auth.json"
    canonical_stat = canonical_path.stat()
    monkeypatch.setattr(ctx, "set_live", no_rotation)
    monkeypatch.setattr(ctx.cred["codex"], "set_live", no_rotation)
    get = lambda *_: (401, "{}")
    if live:
        result = usage.refresh_live(ctx, "codex", force=True, get=get)
        state = ctx.load_state()
        seat = state.get_seat("codex", email)
    else:
        result = usage.refresh(ctx, state, "codex", force=True, get=get, post=no_rotation)
    assert result["codex"][email] == ("unauthorized" if case in {"valid", "no_refresh"}
                                       else "token_expired")
    assert not seat.get("auth_error")
    assert accounts._seat_view(seat, active=case == "active", at=now())["needs_login"] is False
    assert ctx.snapshot_get("codex", email) == blob
    assert ctx.cred["codex"].get_live() == canonical
    assert canonical_path.stat().st_mtime_ns == canonical_stat.st_mtime_ns


def test_fresh_usage_clears_expiry_error(ctx):
    state = ctx.load_state()
    email = "person@example.test"
    seat = state.upsert_seat("codex", email)
    expired = usage._fetch_for("codex", _blob(1), lambda *_: (401, "{}"), None)
    usage.store_fetch(state, "codex", email, expired)
    renewed = _blob((now() + timedelta(hours=1)).timestamp())
    fresh = usage._fetch_for("codex", renewed, lambda *_: (200, codex_ok_body()), None)
    usage.store_fetch(state, "codex", email, fresh, blob=renewed)
    assert seat["usage"]["ok"] is True
    assert seat["usage"]["error"] is None
    assert seat["usage"]["error_streak"] == 0


@pytest.fixture
def parked_seat(ctx, monkeypatch):
    email = "person@example.test"
    state = ctx.load_state()
    state.upsert_seat("codex", email)
    state.set_active("codex", None)
    ctx.snapshot_set("codex", email, _blob(1))
    ctx.cred["codex"].set_live(make_codex_blob("other@example.test"))
    state.save()
    canonical = ctx._codex_real / "auth.json"
    before = canonical.read_bytes(), canonical.stat().st_mtime_ns

    def forbidden(*args, **kwargs):
        pytest.fail("parked recovery must never write the shared ~/.codex mirror")

    monkeypatch.setattr(ctx, "set_live", forbidden)
    monkeypatch.setattr(ctx.cred["codex"], "set_live", forbidden)
    real_write = codexhome.atomic_write_text

    def private_write(path, *args, **kwargs):
        assert not path.resolve().is_relative_to(ctx._codex_real.resolve())
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(codexhome, "atomic_write_text", private_write)
    yield email
    assert (canonical.read_bytes(), canonical.stat().st_mtime_ns) == before


def _renewal_response():
    return 200, json.dumps({"access_token": _jwt({"exp": now().timestamp() + 3600}),
                            "refresh_token": "renewed-refresh"})


def test_parked_recovery_writes_once_and_fetches_new_token_outside_lock(ctx, monkeypatch,
                                                                    parked_seat):
    email = parked_seat
    held = False
    writes = []
    posts = []
    real_locked, real_save = ctx.locked, codexhome.save

    @contextmanager
    def locked():
        nonlocal held
        with real_locked():
            held = True
            try:
                yield
            finally:
                held = False

    def save(*args, **kwargs):
        assert held
        writes.append(args[1])
        return real_save(*args, **kwargs)

    def post(url, payload, timeout):
        assert not held
        assert payload["refresh_token"] == "refresh-credential"
        posts.append(url)
        return _renewal_response()

    def get(url, headers, timeout):
        assert not held
        assert headers["Authorization"] == "Bearer " + json.loads(writes[0])["tokens"]["access_token"]
        return 200, codex_ok_body()

    monkeypatch.setattr(ctx, "locked", locked)
    monkeypatch.setattr(codexhome, "save", save)
    result = usage.refresh_live(ctx, "codex", post=post, get=get)
    assert result["codex"][email] == "ok"
    assert len(posts) == len(writes) == 1
    assert ctx.snapshot_get("codex", email) == writes[0]
    stored = ctx.load_state().get_seat("codex", email)["usage"]
    assert stored["ok"] is True
    assert stored["credential_digest"] == usage._credential_digest(writes[0])
    assert stored["error_streak"] == 0


def test_invalidated_current_refresh_token_requires_login_and_backs_off(ctx, parked_seat):
    email = parked_seat
    before = ctx.snapshot_get("codex", email)
    calls = []

    def post(*args):
        calls.append("post")
        return 401, "{}"

    def get(*args):
        calls.append("get")
        return 401, "{}"

    result = usage.refresh_live(ctx, "codex", post=post, get=get)
    assert result["codex"][email] == "token_expired"
    seat = ctx.load_state().get_seat("codex", email)
    assert seat["auth_error"] == "refresh_token_revoked"
    assert accounts._seat_view(seat, active=False, at=now())["needs_login"] is True
    assert seat["usage"]["error_streak"] == 1
    assert ctx.snapshot_get("codex", email) == before
    assert usage.refresh_live(ctx, "codex", force=True, post=post, get=get)["codex"][email] == "cached"
    assert calls == ["post", "get"]


@pytest.mark.parametrize("outcome", ["success", "invalidated"])
@pytest.mark.parametrize("changed_refresh", [True, False])
def test_refresh_race_preserves_other_writer_and_healthy_state(ctx, parked_seat,
                                                             outcome, changed_refresh):
    email = parked_seat
    other_blob = _blob(now().timestamp() + 7200,
                       refresh="other-refresh" if changed_refresh else "refresh-credential")
    after = {}

    def post(*args):
        ctx.snapshot_set("codex", email, other_blob)
        current = ctx.load_state()
        usage.store_fetch(current, "codex", email,
                          usage.Usage(ok=True, fetched_at=iso(now())), blob=other_blob)
        current.save()
        after["state"] = ctx.state_file.read_bytes()
        return _renewal_response() if outcome == "success" else (401, "{}")

    def no_get(*args):
        pytest.fail("losing a refresh race must skip the stale usage GET")

    result = usage.refresh_live(ctx, "codex", post=post, get=no_get)
    assert result["codex"][email] == "refresh_raced"
    stored = ctx.snapshot_get("codex", email)
    if outcome == "success" and not changed_refresh:
        # Different access bytes do not save the refresh token that our successful POST spent.
        assert usage._codex_refresh_token(stored) == "renewed-refresh"
    else:
        assert stored == other_blob
    assert (ctx.codex_home(email) / "auth.json").read_bytes() == stored.encode()
    assert ctx.state_file.read_bytes() == after["state"]
    seat = ctx.load_state().get_seat("codex", email)
    assert not seat.get("auth_error")
    assert seat["usage"]["ok"] is True
    assert accounts._seat_view(seat, active=False, at=now())["needs_login"] is False


@pytest.mark.parametrize("outcome", ["success", "invalidated"])
@pytest.mark.parametrize("change", ["session", "active", "readded", "removed"])
def test_recovery_saves_rotation_but_skips_usage_when_seat_ownership_changes(
        ctx, monkeypatch, parked_seat, outcome, change):
    email = parked_seat
    before = ctx.snapshot_get("codex", email)
    running = None
    monkeypatch.setattr(session, "active_session", lambda *a, **kw: running)

    def post(*args):
        nonlocal running
        current = ctx.load_state()
        if change == "session":
            running = {"email": email}
        elif change == "active":
            current.set_active("codex", email)
        else:
            current.remove_seat("codex", email)
            if change == "readded":
                current.upsert_seat("codex", email)["added_at"] = "new-incarnation"
        current.save()
        return _renewal_response() if outcome == "success" else (401, "{}")

    def get(*args):
        pytest.fail("an ownership skip must not fetch usage for the old job")

    result = usage.refresh_live(ctx, "codex", post=post, get=get)
    assert result["codex"][email] == "stale"
    stored = ctx.snapshot_get("codex", email)
    if outcome == "success":
        assert usage._codex_refresh_token(stored) == "renewed-refresh"
    else:
        assert stored == before
    seat = ctx.load_state().get_seat("codex", email)
    assert not (seat or {}).get("auth_error")


@pytest.mark.parametrize("status,body", [(500, "{}"), (0, ""), (200, "not json")])
def test_recovery_errors_use_existing_usage_backoff(ctx, parked_seat, status, body):
    before = ctx.snapshot_get("codex", parked_seat)
    result = usage.refresh_live(ctx, "codex", post=lambda *_: (status, body),
                                get=lambda *_: (401, "{}"))
    assert result["codex"][parked_seat] == "token_expired"
    seat = ctx.load_state().get_seat("codex", parked_seat)
    assert seat["usage"]["error_streak"] == 1
    assert not seat.get("auth_error")
    assert ctx.snapshot_get("codex", parked_seat) == before


@pytest.mark.parametrize("midflight", [False, True])
def test_recovery_obeys_due_even_when_forced_and_rechecks_at_commit(ctx, parked_seat, midflight):
    email = parked_seat
    before = ctx.snapshot_get("codex", email)
    posts = []

    def recent_usage():
        current = ctx.load_state()
        usage.store_fetch(current, "codex", email, usage.Usage(ok=True, fetched_at=iso(now())),
                          blob=before)
        current.save()

    def post(*args):
        assert midflight, "force must not bypass the parked recovery cadence"
        posts.append(True)
        recent_usage()
        return _renewal_response()

    def get(*args):
        assert not midflight, "a cadence skip must not fetch usage"
        return 401, "{}"

    if not midflight:
        recent_usage()
    result = usage.refresh_live(ctx, "codex", force=True, post=post, get=get)
    assert result["codex"][email] == ("cached" if midflight else "token_expired")
    assert len(posts) == int(midflight)
    if midflight:
        assert usage._codex_refresh_token(ctx.snapshot_get("codex", email)) == "renewed-refresh"
    else:
        assert ctx.snapshot_get("codex", email) == before
    assert not ctx.load_state().get_seat("codex", email).get("auth_error")


def test_overlapping_poll_keeps_spent_token_replacement_for_next_cycle(ctx, monkeypatch,
                                                                     parked_seat):
    email = parked_seat
    at = now()
    monkeypatch.setattr(usage, "now", lambda: at)

    def post(*args):
        # A second poll finishes while the first provider POST is in flight. Its failed usage
        # attempt changes cadence but cannot renew the credential that the first POST spent.
        other = usage.refresh_live(ctx, "codex", post=lambda *_: (500, "{}"),
                                   get=lambda *_: (401, "{}"))
        assert other["codex"][email] == "token_expired"
        return _renewal_response()

    def no_get(*args):
        pytest.fail("the overlapping poll already recorded this cycle's usage attempt")

    assert usage.refresh_live(ctx, "codex", post=post, get=no_get)["codex"][email] == "cached"
    stored = ctx.snapshot_get("codex", email)
    assert usage._codex_refresh_token(stored) == "renewed-refresh"
    monkeypatch.setattr(usage, "now", lambda: at + timedelta(minutes=30))

    def no_post(*args):
        pytest.fail("the next poll must use the saved live token, not spend the dead refresh token")

    def get(url, headers, timeout):
        assert headers["Authorization"] == "Bearer " + json.loads(stored)["tokens"]["access_token"]
        return 200, codex_ok_body()

    assert usage.refresh_live(ctx, "codex", post=no_post, get=get)["codex"][email] == "ok"
    seat = ctx.load_state().get_seat("codex", email)
    assert not seat.get("auth_error")
    assert seat["usage"]["error_streak"] == 0


@pytest.mark.parametrize("failure", ["identity", "disk"])
def test_recovery_write_failure_records_retry_and_continues_poll(ctx, monkeypatch,
                                                               parked_seat, failure):
    email = parked_seat
    before = ctx.snapshot_get("codex", email)
    other = "next@example.test"
    state = ctx.load_state()
    state.upsert_seat("codex", other)
    ctx.snapshot_set("codex", other, make_codex_blob(other))
    state.save()
    real_save = codexhome.save

    def save(saved_email, *args, **kwargs):
        if saved_email == email and failure == "disk":
            raise OSError("disk full")
        return real_save(saved_email, *args, **kwargs)

    def post(*args):
        status, body = _renewal_response()
        data = json.loads(body)
        if failure == "identity":
            data["id_token"] = _jwt({"email": "wrong@example.test"})
        return status, json.dumps(data)

    def get(url, headers, timeout):
        if headers["Authorization"] == "Bearer " + json.loads(before)["tokens"]["access_token"]:
            return 401, "{}"
        return 200, codex_ok_body()

    monkeypatch.setattr(codexhome, "save", save)
    result = usage.refresh_live(ctx, "codex", post=post, get=get)
    assert result["codex"] == {email: "token_expired", other: "ok"}
    seat = ctx.load_state().get_seat("codex", email)
    assert seat["usage"]["error_streak"] == 1
    assert not seat.get("auth_error")
    assert ctx.snapshot_get("codex", email) == before


def test_recovery_preparation_probes_sessions_outside_lock(ctx, monkeypatch, parked_seat):
    held = False
    posted = False
    probes = []
    real_locked = ctx.locked

    @contextmanager
    def locked():
        nonlocal held
        with real_locked():
            held = True
            try:
                yield
            finally:
                held = False

    def active_session(*args, **kwargs):
        # Preparation must not serialize launches behind a ps sweep. The post-POST ownership
        # check still belongs to recovery's credential/state compare-and-swap.
        assert held == posted
        probes.append(held)
        return None

    def post(*args):
        nonlocal posted
        posted = True
        return _renewal_response()

    monkeypatch.setattr(ctx, "locked", locked)
    monkeypatch.setattr(session, "active_session", active_session)
    result = usage.refresh_live(ctx, "codex", post=post, get=lambda *_: (200, codex_ok_body()))
    assert result["codex"][parked_seat] == "ok"
    assert probes == [False, True]


def test_active_expired_codex_without_refresh_still_prompts_login(ctx):
    email = "person@example.test"
    blob = _blob(1, refresh=None)
    state = ctx.load_state()
    state.upsert_seat("codex", email)
    state.set_active("codex", email)
    ctx.snapshot_set("codex", email, blob)
    ctx.cred["codex"].set_live(blob)
    state.save()
    result = usage.refresh_live(ctx, "codex", get=lambda *_: (401, "{}"))
    assert result["codex"][email] == "unauthorized"
    seat = ctx.load_state().get_seat("codex", email)
    assert accounts._seat_view(seat, active=True, at=now())["needs_login"] is True


@pytest.mark.parametrize("mirror", ["other", "missing"])
def test_active_snapshot_only_seat_recovers_and_commits_usage(ctx, monkeypatch, parked_seat, mirror):
    email = parked_seat
    state = ctx.load_state()
    state.set_active("codex", email)
    state.save()
    # The fixture verifies every write stays private and the shared mirror remains untouched.
    if mirror == "missing":
        monkeypatch.setattr(ctx.cred["codex"], "get_live", lambda **kw: None)
    posted = []

    def post(*args):
        posted.append(True)
        return _renewal_response()

    def get(url, headers, timeout):
        renewed = ctx.snapshot_get("codex", email)
        assert usage._codex_refresh_token(renewed) == "renewed-refresh"
        assert headers["Authorization"] == "Bearer " + json.loads(renewed)["tokens"]["access_token"]
        return 200, codex_ok_body()

    result = usage.refresh_live(ctx, "codex", active_only=True, post=post, get=get)
    assert result["codex"][email] == "ok"
    assert posted == [True]
    seat = ctx.load_state().get_seat("codex", email)
    assert seat["usage"]["ok"] is True
    assert seat["usage"]["error_streak"] == 0
    assert seat["usage"]["credential_digest"] == usage._credential_digest(ctx.snapshot_get("codex", email))
    assert not seat.get("auth_error")


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("owner", ["live", "live_case", "session"])
def test_recovery_follows_ownership_even_when_selected_flag_disagrees(ctx, monkeypatch, selected, owner):
    email = "person@example.test"
    blob = _blob(1)
    state = ctx.load_state()
    state.upsert_seat("codex", email)
    state.set_active("codex", email if selected else None)
    ctx.snapshot_set("codex", email, blob)
    mirror = (blob if owner == "live" else make_codex_blob(
        email.upper() if owner == "live_case" else "other@example.test"))
    ctx.cred["codex"].set_live(mirror)
    state.save()
    monkeypatch.setattr(session, "active_session", lambda *a, **kw:
                        {"email": email} if owner == "session" else None)

    def no_post(*args):
        pytest.fail("a live mirror or supervised session owns this refresh token")

    result = usage.refresh_live(ctx, "codex", post=no_post, get=lambda *_: (401, "{}"))
    assert result["codex"][email] == "token_expired"
    assert ctx.snapshot_get("codex", email) == blob


@pytest.mark.parametrize("case", ["claude", "unexpired", "no_refresh", "not_due", "session"])
def test_ineligible_recovery_never_posts(ctx, monkeypatch, case):
    email = "person@example.test"
    tool = "claude" if case == "claude" else "codex"
    blob = (make_claude_blob() if tool == "claude" else _blob(
        now().timestamp() + 3600 if case == "unexpired" else 1,
        refresh=None if case == "no_refresh" else "refresh-credential"))
    state = ctx.load_state()
    state.upsert_seat(tool, email)
    state.set_active(tool, None)
    ctx.snapshot_set(tool, email, blob)
    if tool == "claude":
        ctx.claude_home(email).mkdir(parents=True, exist_ok=True)
        ctx.claude_cred(email).set_live(blob)
    else:
        ctx.cred[tool].set_live(make_codex_blob("other@example.test"))
    if case == "not_due":
        usage.store_fetch(state, tool, email, usage.Usage(ok=True, fetched_at=iso(now())),
                          blob=blob)
    state.save()
    monkeypatch.setattr(session, "active_session", lambda *a, **kw:
                        {"email": email} if case == "session" else None)

    def no_post(*args):
        pytest.fail(f"refresh POST is forbidden for {case}")

    gets = []

    def get(*args):
        gets.append(True)
        return 200, claude_ok_body() if tool == "claude" else codex_ok_body()

    # Force makes even a recently polled seat eligible for GET, but must never bypass the
    # independent refresh-token cadence. Every case therefore reaches job eligibility.
    # Claude OAuth seats return "cached" (no network call); Codex returns "ok".
    result = usage.refresh_live(ctx, tool, force=True, post=no_post, get=get, user_agent="test")
    assert result[tool][email] == ("cached" if tool == "claude" else "ok")
    assert gets == ([] if tool == "claude" else [True])
    # compliance/5: Claude credentials live in per-home keychain items; snapshot_get returns None.
    if tool == "claude":
        assert ctx.claude_cred(email).get_live() == blob
    else:
        assert ctx.snapshot_get(tool, email) == blob
    assert not ctx.load_state().get_seat(tool, email).get("auth_error")


@pytest.mark.parametrize("error", ["token_expired", "network"])
def test_active_usage_due_does_not_shorten_recovery_backoff(ctx, monkeypatch, parked_seat, error):
    email = parked_seat
    before = ctx.snapshot_get("codex", email)
    at = now()
    monkeypatch.setattr(usage, "now", lambda: at)
    monkeypatch.setattr(session, "active_session", lambda *a, **kw: None)
    state = ctx.load_state()
    state.set_active("codex", email)
    previous = {"ok": False, "error": error, "error_streak": 4,
                "last_attempted_at": iso(at - timedelta(minutes=6))}
    state.get_seat("codex", email)["usage"] = previous
    state.save()
    # Active usage errors retry within five minutes, while token recovery retains the
    # gentler parked-seat backoff (forty minutes for this streak), even under force.
    assert usage._due(previous, at, usage.USAGE_MIN_REFRESH_SECONDS, active=True)
    assert not usage._due(previous, at, usage.USAGE_MIN_REFRESH_SECONDS, active=False)

    def no_post(*args):
        pytest.fail("the active GET cadence must not shorten refresh-token backoff")

    result = usage.refresh_live(ctx, "codex", force=True, post=no_post, get=lambda *_: (401, "{}"))
    assert result["codex"][email] == "token_expired"
    assert ctx.snapshot_get("codex", email) == before
    stored = ctx.load_state().get_seat("codex", email)["usage"]
    assert stored["error_streak"] == 5


@pytest.mark.parametrize("active", [False, True])
def test_expired_snapshot_offline_retry_preserves_recovery_deadline(ctx, monkeypatch,
                                                                  parked_seat, active):
    email = parked_seat
    start = now()
    elapsed = 0
    monkeypatch.setattr(usage, "now", lambda: start + timedelta(seconds=elapsed))
    monkeypatch.setattr(session, "active_session", lambda *a, **kw: None)
    before = ctx.snapshot_get("codex", email)
    state = ctx.load_state()
    state.set_active("codex", email if active else None)
    state.save()
    posts, gets = [], []

    def post(url, payload, timeout):
        posts.append((elapsed, payload["refresh_token"]))
        return (0, "") if elapsed == 0 else _renewal_response()

    def get(url, headers, timeout):
        gets.append((elapsed, headers["Authorization"]))
        if elapsed == 0:
            return usage.HttpReply(0, "", None, error="offline")
        # Real usage rejects the locally expired token; a fake 200 hides clock starvation.
        if headers["Authorization"] == "Bearer " + usage.codex_token_account(before)[0]:
            return 401, "{}"
        return 200, codex_ok_body()

    assert usage.refresh_live(ctx, "codex", get=get, post=post)["codex"][email] == "offline"
    previous = ctx.load_state().get_seat("codex", email)["usage"]
    assert previous["error_streak"] == 1
    assert posts == [(0, "refresh-credential")] and len(gets) == 1

    elapsed = 31
    # Exercise the blob-less candidate gate, the locked gate, and the parked active-tick exception.
    for active_only in (False, True):
        result = usage.refresh_live(ctx, "codex", active_only=active_only, get=get, post=post)
        assert result["codex"][email] == "cached"
        assert posts == [(0, "refresh-credential")] and len(gets) == 1
        assert ctx.load_state().get_seat("codex", email)["usage"] == previous
        assert ctx.snapshot_get("codex", email) == before

    elapsed = 301
    if not active:
        result = usage.refresh_live(ctx, "codex", active_only=True, get=get, post=post)
        assert result["codex"][email] == "cached"
        assert posts == [(0, "refresh-credential")] and len(gets) == 1
    result = usage.refresh_live(ctx, "codex", get=get, post=post)
    assert posts == [(0, "refresh-credential"), (301, "refresh-credential")]
    assert result["codex"][email] == "ok"
    assert [at for at, _ in gets] == [0, 301]
    assert gets[1][1] != gets[0][1]
    stored = ctx.load_state().get_seat("codex", email)
    assert not stored.get("auth_error")
    assert stored["usage"]["error_streak"] == 0
    assert usage._codex_refresh_token(ctx.snapshot_get("codex", email)) == "renewed-refresh"


@pytest.mark.parametrize("error", ["offline", "network"])
def test_recovery_rechecks_conservative_transient_backoff_after_post(ctx, monkeypatch,
                                                                  parked_seat, error):
    email = parked_seat
    at = now()
    monkeypatch.setattr(usage, "now", lambda: at)
    monkeypatch.setattr(session, "active_session", lambda *a, **kw: None)

    def post(*args):
        state = ctx.load_state()
        state.get_seat("codex", email)["usage"] = {
            "error": error, "error_streak": 1,
            "last_attempted_at": iso(at - timedelta(seconds=31)),
        }
        state.save()
        return _renewal_response()

    def no_get(*args):
        pytest.fail("recovery commit must respect conservative backoff after an overlapping poll")

    result = usage.refresh_live(ctx, "codex", post=post, get=no_get)
    assert result["codex"][email] == "cached"
    assert usage._codex_refresh_token(ctx.snapshot_get("codex", email)) == "renewed-refresh"


@pytest.mark.parametrize("change, expected", [
    ("login", "stale"), ("keychain", "unreadable"), ("disk", "unreadable"),
])
def test_recovery_saves_spent_token_but_drops_usage_after_mirror_changes(
        ctx, monkeypatch, parked_seat, change, expected):
    email = parked_seat
    before = ctx.snapshot_get("codex", email)
    state_before = ctx.state_file.read_bytes()
    real_get_live = ctx.cred["codex"].get_live
    posted = []

    def mirror(**kwargs):
        if not posted:
            return real_get_live(**kwargs)
        if change == "login":
            return before
        error = usage.KeychainError if change == "keychain" else OSError
        raise error("mirror unreadable after POST")

    def post(url, payload, timeout):
        assert payload["refresh_token"] == "refresh-credential"
        posted.append(True)
        return _renewal_response()

    def no_get(*args):
        pytest.fail("a changed or unreadable mirror must block the usage result")

    monkeypatch.setattr(ctx.cred["codex"], "get_live", mirror)
    result = usage.refresh_live(ctx, "codex", post=post, get=no_get)
    assert result["codex"][email] == expected
    assert posted == [True]
    saved = ctx.snapshot_get("codex", email)
    assert saved != before
    assert usage._codex_refresh_token(saved) == "renewed-refresh"
    assert not usage._codex_access_token_expired(saved)
    assert (ctx.codex_home(email) / "auth.json").read_text() == saved
    assert ctx.state_file.read_bytes() == state_before


@pytest.mark.parametrize("error_type", [usage.KeychainError, OSError])
def test_unreadable_mirror_propagates_and_blocks_recovery(ctx, monkeypatch, parked_seat, error_type):
    email = parked_seat
    before = ctx.snapshot_get("codex", email)
    state_before = ctx.state_file.read_bytes()
    failure = error_type("fake-token-in-unreadable-mirror-diagnostic")

    def mirror(*, strict=False):
        if strict:
            raise failure
        return None  # A lenient reader must not turn an unreadable mirror into absence.

    def forbidden(*args):
        pytest.fail("an unreadable mirror must block refresh POST and usage GET")

    monkeypatch.setattr(ctx.cred["codex"], "get_live", mirror)
    with pytest.raises(error_type) as caught:
        usage._codex_mirror_matches(ctx, email)
    assert caught.value is failure
    result = usage.refresh_live(ctx, "codex", post=forbidden, get=forbidden)
    assert result["codex"][email] == "unreadable"
    assert ctx.snapshot_get("codex", email) == before
    assert ctx.state_file.read_bytes() == state_before


def test_token_expiring_between_preparation_and_eligibility_can_recover(ctx, monkeypatch, parked_seat):
    email = parked_seat
    at = now()
    clock = at
    ctx.snapshot_set("codex", email, _blob(at.timestamp() + 1))
    monkeypatch.setattr(usage, "now", lambda: clock)
    monkeypatch.setattr(session, "active_session", lambda *a, **kw: None)
    real_locked = ctx.locked

    @contextmanager
    def locked():
        nonlocal clock
        # The first lock follows the preparation/session-probe pass, when this token was
        # still valid and had no entry in running_codex. It is expired at eligibility.
        clock = at + timedelta(seconds=2)
        with real_locked():
            yield

    posted = []

    def post(*args):
        posted.append(True)
        return _renewal_response()

    monkeypatch.setattr(ctx, "locked", locked)
    result = usage.refresh_live(ctx, "codex", post=post, get=lambda *_: (200, codex_ok_body()))
    assert result["codex"][email] == "ok"
    assert posted == [True]
    assert usage._codex_refresh_token(ctx.snapshot_get("codex", email)) == "renewed-refresh"
