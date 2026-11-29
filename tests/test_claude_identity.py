"""Claude identity tests that remain valid after profile-endpoint removal.

Profile-call-based ownership tests removed as of compliance/4-seat-homes:
identity now comes from claudeauth.status, not the /api/oauth/profile endpoint.
"""
import json
import subprocess
import types

import pytest

from acctsw import accounts, bridge, identity, usage
from acctsw.errors import CannotIdentify
from tests.conftest import make_claude_blob


def _blob(token="tok-g", refresh="tok-refresh-g"):
    data = json.loads(make_claude_blob())
    data["claudeAiOauth"].update(accessToken=token, refreshToken=refresh, expiresAt=1)
    return json.dumps(data)


def _seats(ctx):
    for email, token in (("b@x.com", "tok-b"), ("g@x.com", "tok-g")):
        ctx.cred["claude"].set_live(_blob(token))
        accounts.add(ctx, ctx.load_state(), "claude", email=email)
    return ctx.load_state()


@pytest.fixture
def profile(ctx, monkeypatch):
    ctx.claude_bin = "fake-claude"
    calls, cli_calls = [], []

    def stale_label(argv, **_kwargs):
        cli_calls.append(argv)
        return types.SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            {"loggedIn": True, "email": "b@x.com", "subscriptionType": "max"}))

    def get(url, headers, timeout):
        calls.append((url, headers, timeout))
        return 200, json.dumps({"account": {"email": "g@x.com"}})

    monkeypatch.setattr(subprocess, "run", stale_label)
    monkeypatch.setattr(usage, "claude_user_agent", lambda _bin=None: "claude-code/test")
    monkeypatch.setattr(usage, "_default_get", get)
    monkeypatch.setattr(usage, "_default_post", lambda *_args: pytest.fail("no refresh allowed"))
    return calls, cli_calls


@pytest.mark.parametrize("response", [
    (401, '{"account":{"email":"g@x.com"}}'),
    (403, '{"account":{"email":"g@x.com"}}'),
    (201, '{"account":{"email":"g@x.com"}}'),
    (0, ""),
    OSError("tok-g-rotated transport failure"),
    TimeoutError("tok-g-rotated timeout"),
    (200, "not json"), (200, None), (200, "[]"),
    (200, '{"account": []}'), (200, '{"account": null}'),
    (200, '{}'), (200, '{"account": {}}'),
    (200, '{"account": {"email": null}}'),
    (200, '{"account": {"email": 7}}'),
    (200, '{"account": {"email": ""}}'),
    (200, '{"account": {"email": "   "}}'),
], ids=["expired", "revoked", "not-200", "network", "exception", "timeout",
        "malformed", "no-body", "list", "account-list", "account-null", "no-account",
        "no-email", "email-null", "email-number", "email-empty", "email-blank"])
def test_unknown_profile_never_writes_any_seat(ctx, monkeypatch, profile, response):
    state = _seats(ctx)
    ctx.cred["claude"].set_live(_blob("tok-g-rotated"))
    before_store = dict(ctx.keychain._store)
    before_state = ctx.state_file.read_bytes()

    def get(*_args):
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(usage, "_default_get", get)
    assert identity.claude_live_identity(ctx).email is None
    assert accounts.reconcile_claude(ctx, state) is None
    with pytest.raises(CannotIdentify, match="could not determine"):
        accounts.add(ctx, state, "claude")
    assert ctx.keychain._store == before_store
    assert ctx.state_file.read_bytes() == before_state
    assert profile[1] == []


def test_missing_token_is_unknown_without_request(ctx, profile):
    # With no live credentials, identity is unknown and no network request is made.
    resolved = identity.claude_live_identity(ctx)
    assert resolved.blob is None
    assert resolved.email is None
    assert profile == ([], [])
    assert accounts.reconcile_claude(ctx, ctx.load_state()) is None
    assert not ctx.state_file.exists()
