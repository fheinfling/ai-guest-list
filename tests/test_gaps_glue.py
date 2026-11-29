"""Gap tests from the mutation sweep of seatkind/switch/selection/state."""
from datetime import timedelta

import pytest

from acctsw import seatkind
from acctsw.util import iso, now

pytestmark = pytest.mark.crossings

T = "claude"
W, P, P2 = "w@x", "p@x", "p2@x"


def seats(ctx):
    state = ctx.load_state()
    for email, plan in {W: "Team", P: "Max", P2: "Pro"}.items():
        state.upsert_seat(T, email, plan=plan)
    state.set_active(T, W)
    state.save()
    return ctx.load_state()


def test_live_rejects_junk_and_returns_real_booleans():
    at = now()
    for junk in (None, "always", {"scope": "forever"}, {"scope": "once"},
                 {"scope": "once", "at": "garbage"}):
        assert seatkind._live(junk, at) is False
    assert seatkind._live({"scope": "always"}, at) is True


def test_always_never_expires():
    at = now()
    old = iso(at - timedelta(days=30))
    assert seatkind._live({"scope": "always", "at": old}, at) is True
    assert seatkind._live({"scope": "always"}, at) is True


def test_once_lives_exactly_one_hour():
    at = now()
    rec = lambda age: {"scope": "once", "at": iso(at - age)}  # noqa: E731
    assert seatkind._live(rec(timedelta(minutes=59)), at) is True
    assert seatkind._live(rec(timedelta(hours=1)), at) is False
    assert seatkind._live(rec(timedelta(minutes=61)), at) is False


def test_non_crossing_and_duplicates_return_real_false(ctx):
    state = seats(ctx)
    assert seatkind.crosses(state, T, P, P2) is False
    assert seatkind.crosses(state, T, None, P) is False
    assert seatkind.request(state, T, P, P2, "1") is False
    assert seatkind.request(state, T, W, P, "1") is True
    assert seatkind.request(state, T, W, P, "1") is False
    assert seatkind.consume(state, T, W, P) is False, "no approval: nothing to spend"
    assert seatkind.consume(state, T, P, P2) is True


def test_request_dedup_needs_the_whole_triple(ctx):
    state = seats(ctx)
    assert seatkind.request(state, T, W, P, "1")
    assert seatkind.request(state, T, W, P, "2"), "another session, same move: its own question"
    assert seatkind.request(state, T, P, W, "1"), "other direction, same session"
    state.data["tools"][T]["crossings"]["requests"].clear()
    seatkind.request(state, T, W, P, "1")
    state.upsert_seat(T, "p3@x", plan="Max")
    assert seatkind.request(state, T, W, "p3@x", "1"), "same origin and session, other target"


def test_approve_and_deny_close_the_directions_requests(ctx):
    state = seats(ctx)
    seatkind.request(state, T, W, P, "1")
    seatkind.request(state, T, P, W, "1")
    seatkind.approve(state, T, W, P, "once")
    assert [(r["from"], r["to"]) for r in seatkind.pending(state, T)] == [(P, W)]
    seatkind.request(state, T, W, P, "2")
    seatkind.deny(state, T, W, P)
    assert [(r["from"], r["to"]) for r in seatkind.pending(state, T)] == [(P, W)]
    assert not seatkind.approved(state, T, W, P)


def test_chosen_and_withdraw_on_a_state_without_crossings(ctx):
    state = seats(ctx)
    seatkind.chosen(state, T, W, P)
    seatkind.withdraw(state, T, "1")
    assert "crossings" not in state.data["tools"][T]


def test_chosen_closes_open_requests_and_spends_once_only(ctx):
    state = seats(ctx)
    seatkind.request(state, T, W, P, "1")
    seatkind.approve(state, T, W, P, "once")
    seatkind.request(state, T, W, P, "2")
    seatkind.chosen(state, T, W, P)
    assert seatkind.pending(state, T) == []
    assert not seatkind.approved(state, T, W, P)
    seatkind.approve(state, T, P, W, "always")
    seatkind.chosen(state, T, P, W)
    assert seatkind.approved(state, T, P, W), "an always the user gave stays"


def test_pending_ignores_malformed_requests(ctx):
    state = seats(ctx)
    at = now()
    state.data["tools"][T]["crossings"] = {"approvals": {}, "requests": [
        "junk", None, {"to": P, "at": iso(at)}, {"from": W, "at": iso(at)},
        {"from": W, "to": P, "at": "garbage"}, {"from": W, "to": P},
    ]}
    assert seatkind.pending(state, T, at) == []


def test_pending_request_ttl_is_twelve_hours(ctx):
    state = seats(ctx)
    at = now()
    state.data["tools"][T]["crossings"] = {"approvals": {}, "requests": [
        {"from": W, "to": P, "session_id": "1", "at": iso(at - timedelta(hours=12))}]}
    assert len(seatkind.pending(state, T, at)) == 1, "exactly at the TTL is still open"
    assert seatkind.pending(state, T, at + timedelta(minutes=30)) == [], "past it, long gone"


@pytest.mark.parametrize("newest_first", [True, False])
def test_pending_keeps_the_oldest_ask_per_direction(ctx, newest_first):
    state = seats(ctx)
    at = now()
    old, new = iso(at - timedelta(hours=2)), iso(at - timedelta(hours=1))
    reqs = [{"from": W, "to": P, "session_id": "a", "at": old},
            {"from": W, "to": P, "session_id": "b", "at": new}]
    state.data["tools"][T]["crossings"] = {
        "approvals": {}, "requests": reqs[::-1] if newest_first else reqs}
    assert [r["at"] for r in seatkind.pending(state, T, at)] == [old]
