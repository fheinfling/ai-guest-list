"""Gaps the mutation sweep found in bridge, usage and accounts: each test pins a behaviour a mutant
of the sign-in classifier, the dead-credential backoff, the notices or the crossing actions broke
without any other test noticing."""
import json
from datetime import timedelta

import pytest

from acctsw import accounts, bridge, seatkind
from acctsw import usage as U
from acctsw.usage import SignIn, Usage
from acctsw.util import iso, now
from tests.conftest import make_codex_blob
from tests.test_auto_handoff import probe, seed


def _add(ctx, email):
    ctx.cred["codex"].set_live(make_codex_blob(email))
    accounts.add(ctx, ctx.load_state(), "codex", email=email)


# --- sign-in classifier -----------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    (0, None), (1, 1.0), (0.5, 0.5), (float("inf"), None), (-3, None), (True, None), ("5", None),
    (None, None)])
def test_epoch_ms_accepts_only_positive_finite_numbers(value, expected):
    assert U._epoch_ms(value) == expected


def test_login_usable_answers_a_real_false_for_every_unusable_shape():
    for tool, blob in (("claude", None), ("claude", "not json"), ("claude", "[]"),
                       ("claude", json.dumps({"claudeAiOauth": "x"})),
                       ("claude", json.dumps({})), ("codex", None), ("codex", "[]")):
        assert U.login_usable(tool, blob) is False, (tool, blob)


def test_signin_verdict_is_immutable():
    verdict = SignIn(False)
    with pytest.raises(Exception):
        verdict.signed_out = True


def test_a_codex_seat_is_not_judged_by_a_claude_home_that_happens_to_exist(ctx):
    _add(ctx, "a@x.com")
    home = ctx.claude_home("a@x.com")
    home.mkdir(parents=True, exist_ok=True)
    (home / ".acctsw-quarantined").write_text("")
    blob = make_codex_blob("a@x.com")
    assert U._signin_for(ctx, "codex", "a@x.com", blob) == (
        SignIn(False), U._credential_digest(blob), blob)


# --- dead-credential backoff ------------------------------------------------------------------

def test_dead_unchanged_is_exactly_bounded_by_max_backoff():
    at = now()

    def prev(age, **extra):
        return {"error": "no_token", "dead_credential_digest": "d",
                "last_attempted_at": iso(at - timedelta(seconds=age)), **extra}
    assert U._dead_unchanged(prev(U.MAX_BACKOFF_SECONDS - 1), "d", at) is True
    assert U._dead_unchanged(prev(U.MAX_BACKOFF_SECONDS), "d", at) is False
    assert U._dead_unchanged(prev(10), "other", at) is False
    assert U._dead_unchanged(prev(10), None, at) is False
    assert U._dead_unchanged({"error": "network", "dead_credential_digest": "d",
                              "last_attempted_at": iso(at)}, "d", at) is False
    assert U._dead_unchanged({"error": "no_token", "dead_credential_digest": "d"}, "d", at) is False
    assert U._dead_unchanged(None, "d", at) is False


def test_error_streak_counts_consecutive_transient_failures(ctx):
    _add(ctx, "a@x.com")
    state = ctx.load_state()
    streaks = []
    for _ in range(3):
        U.store_fetch(state, "codex", "a@x.com", Usage(error="network", fetched_at=iso(now())))
        streaks.append(state.get_seat("codex", "a@x.com")["usage"]["error_streak"])
    assert streaks == [1, 2, 3]


# --- crossings --------------------------------------------------------------------------------

def _two_plans(ctx, first="team", second="plus"):
    _add(ctx, "a@x.com")
    _add(ctx, "b@x.com")
    state = ctx.load_state()
    state.get_seat("codex", "a@x.com")["plan"] = first
    state.get_seat("codex", "b@x.com")["plan"] = second
    state.save()


def _approvals(ctx):
    return ctx.load_state().data["tools"]["codex"].get("crossings", {}).get("approvals", {})


@pytest.mark.crossings
def test_pending_crossings_carry_names_and_kinds(ctx):
    _two_plans(ctx)
    state = ctx.load_state()
    state.get_seat("codex", "a@x.com")["name"] = "Work"
    state.get_seat("codex", "b@x.com")["name"] = None
    seatkind.request(state, "codex", "a@x.com", "b@x.com", "s1")
    state.save()
    pending = bridge.snapshot_state(ctx)["pending_crossings"]
    assert len(pending) == 1
    assert {k: pending[0][k] for k in ("tool", "from", "to", "from_name", "to_name",
                                       "from_kind", "to_kind")} == {
        "tool": "codex", "from": "a@x.com", "to": "b@x.com", "from_name": "Work",
        "to_name": "b@x.com", "from_kind": "business", "to_kind": "personal"}


@pytest.mark.crossings
def test_pending_crossings_name_a_seat_that_is_gone_by_its_address(ctx):
    _two_plans(ctx)
    state = ctx.load_state()
    seatkind.request(state, "codex", "a@x.com", "b@x.com", "s1")
    state.save()
    state = ctx.load_state()
    state.data["tools"]["codex"]["accounts"].pop("b@x.com")
    state.save()
    pending = bridge._pending_crossings(ctx.load_state(), now())
    assert pending[0]["to_name"] == "b@x.com" and pending[0]["to_kind"] == "unknown"


def _cross(ctx, action, **extra):
    return bridge.handle(ctx, {"action": action, "tool": "codex", "from": "a@x.com",
                               "to": "b@x.com", **extra})


@pytest.mark.crossings
@pytest.mark.parametrize("scope", ["once", "always"])
def test_approve_crossing_persists_the_approval_and_answers_the_question(ctx, scope):
    _two_plans(ctx)
    state = ctx.load_state()
    seatkind.request(state, "codex", "a@x.com", "b@x.com", "s1")
    state.save()
    result = _cross(ctx, "approve_crossing", scope=scope)
    assert result["ok"] is True and result["state"]["pending_crossings"] == []
    assert _approvals(ctx)["a@x.com>b@x.com"]["scope"] == scope
    assert seatkind.approved(ctx.load_state(), "codex", "a@x.com", "b@x.com")
    assert not seatkind.approved(ctx.load_state(), "codex", "b@x.com", "a@x.com")


@pytest.mark.crossings
def test_approve_crossing_defaults_to_once(ctx):
    _two_plans(ctx)
    assert _cross(ctx, "approve_crossing")["ok"] is True
    assert _approvals(ctx)["a@x.com>b@x.com"]["scope"] == "once"


@pytest.mark.crossings
def test_deny_crossing_revokes_an_approval_and_never_grants(ctx):
    _two_plans(ctx)
    assert _cross(ctx, "approve_crossing", scope="always")["ok"] is True
    result = _cross(ctx, "deny_crossing")
    assert result["ok"] is True and "state" in result
    assert "a@x.com>b@x.com" not in _approvals(ctx)
    assert _cross(ctx, "deny_crossing")["ok"] is True
    assert _approvals(ctx) == {}


@pytest.mark.crossings
@pytest.mark.parametrize("message", [
    {"tool": "nope", "from": "a@x.com", "to": "b@x.com"},
    {"tool": "codex", "from": 5, "to": "b@x.com"},
    {"tool": "codex", "from": "a@x.com", "to": None},
    {"tool": "codex", "from": "a@x.com", "to": "a@x.com"},
])
@pytest.mark.parametrize("action", ["approve_crossing", "deny_crossing"])
def test_malformed_crossing_requests_are_refused_without_touching_state(ctx, action, message):
    _two_plans(ctx)
    rev = ctx.load_state().data["rev"]
    assert bridge.handle(ctx, {"action": action, **message}) == {
        "ok": False, "error": "bad crossing request"}
    assert ctx.load_state().data["rev"] == rev and _approvals(ctx) == {}


@pytest.mark.crossings
def test_approve_crossing_refuses_an_unknown_scope_but_deny_ignores_scope(ctx):
    _two_plans(ctx)
    assert _cross(ctx, "approve_crossing", scope="forever") == {
        "ok": False, "error": "bad crossing scope: forever"}
    assert _approvals(ctx) == {}
    assert _cross(ctx, "deny_crossing", scope="forever")["ok"] is True


@pytest.mark.crossings
def test_approving_a_move_to_a_seat_that_left_the_list_is_refused(ctx):
    _two_plans(ctx)
    rev = ctx.load_state().data["rev"]
    result = bridge.handle(ctx, {"action": "approve_crossing", "tool": "codex",
                                 "from": "a@x.com", "to": "ghost@x.com"})
    assert result["ok"] is False and result["error"] == "that seat is no longer on the list"
    assert "state" in result and ctx.load_state().data["rev"] == rev and _approvals(ctx) == {}


def _ask(ctx, a, b, sid="s1"):
    with ctx.locked():
        st = ctx.load_state()
        seatkind.request(st, "codex", a, b, session_id=sid)
        st.save()


@pytest.mark.crossings
def test_a_session_whose_seat_was_removed_can_still_be_moved(ctx):
    """Field report: the running session's seat was removed; its "move the other running session?"
    prompt then refused both answers because the FROM seat was gone, so it could never close."""
    _two_plans(ctx)
    _ask(ctx, "a@x.com", "b@x.com")
    with ctx.locked():
        st = ctx.load_state()
        st.remove_seat("codex", "a@x.com")
        st.save()
    assert [r["from"] for r in bridge.handle(ctx, {"action": "status"})["state"]["pending_crossings"]] \
        == ["a@x.com"]
    result = bridge.handle(ctx, {"action": "approve_crossing", "tool": "codex",
                                 "from": "a@x.com", "to": "b@x.com", "scope": "once"})
    assert result["ok"] is True and result["state"]["pending_crossings"] == []
    with ctx.locked():
        assert seatkind.consume(ctx.load_state(), "codex", "a@x.com", "b@x.com")


@pytest.mark.crossings
@pytest.mark.parametrize("gone", ["from", "to"])
def test_not_now_always_closes_the_question(ctx, gone):
    _two_plans(ctx)
    _ask(ctx, "a@x.com", "b@x.com")
    with ctx.locked():
        st = ctx.load_state()
        st.remove_seat("codex", "a@x.com" if gone == "from" else "b@x.com")
        st.save()
    result = bridge.handle(ctx, {"action": "deny_crossing", "tool": "codex",
                                 "from": "a@x.com", "to": "b@x.com"})
    assert result["ok"] is True and result["state"]["pending_crossings"] == []


@pytest.mark.crossings
def test_an_automatic_handoff_across_kinds_spends_its_once_approval(ctx, monkeypatch):
    summary = seed(ctx, spare_count=1)
    probe(monkeypatch)
    state = ctx.load_state()
    seatkind.approve(state, "codex", "seat0@test.example", "seat1@test.example", "once")
    state.save()
    result = bridge._auto_switch_after_usage(ctx, summary)
    assert result and result["status"] == "switched" and result["to"] == "seat1@test.example"
    assert _approvals(ctx) == {}


def test_error_streak_restarts_at_one_after_a_success(ctx):
    _add(ctx, "a@x.com")
    state = ctx.load_state()
    U.store_fetch(state, "codex", "a@x.com",
                  Usage(ok=True, fetched_at=iso(now()), windows={}))
    assert state.get_seat("codex", "a@x.com")["usage"]["error_streak"] == 0
    U.store_fetch(state, "codex", "a@x.com", Usage(error="network", fetched_at=iso(now())))
    assert state.get_seat("codex", "a@x.com")["usage"]["error_streak"] == 1
