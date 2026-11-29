"""Convergence tests that do not depend on profile-endpoint ownership proof.

Profile-call-based ownership tests (the majority of this file's original content)
are removed as of compliance/4-seat-homes: identity now comes from claudeauth.status.
"""
import json

import pytest

from acctsw import accounts, bridge, claudehome, identity, usage
from acctsw.errors import MissingSnapshot
from acctsw.keychain import KeychainError

A, B = 'seat-a@example.test', 'seat-b@example.test'


def blob(token, expires=100, refresh=None):
    return json.dumps({'claudeAiOauth': {'accessToken': token,
        'refreshToken': refresh or 'fake-refresh-' + token, 'expiresAt': expires,
        'scopes': ['user:inference'], 'subscriptionType': 'max'}})


@pytest.fixture
def profile(ctx, monkeypatch):
    owners, calls = {}, []
    ctx._fake_profile_calls = calls
    ctx._real_usage_refresh = usage.refresh_live
    monkeypatch.setattr(usage, 'claude_user_agent', lambda *_: 'claude-code/fake')
    def get(url, headers, timeout):
        if getattr(ctx, '_store_lock_held', lambda: False)():
            pytest.fail('profile ran under store lock')
        token = headers['Authorization'].removeprefix('Bearer ')
        calls.append(token)
        owner = owners.get(token)
        return (200, json.dumps({'account': {'email': owner}})) if owner else (401, 'fake expired')
    monkeypatch.setattr(usage, '_default_get', get)
    monkeypatch.setattr(usage, 'refresh_live', lambda *_a, **_kw: {'claude': {}})
    return owners, calls


def seat(ctx, profile, email=A, token='fake-a', expires=100):
    profile[0][token] = email
    value = blob(token, expires)
    ctx.cred['claude'].set_live(value)
    accounts.add(ctx, ctx.load_state(), 'claude', email=email)
    return value


def legacy(ctx, value):
    state = ctx.load_state()
    state.upsert_seat('claude', A)
    state.set_active('claude', A)
    ctx.snapshot_set('claude', A, value)
    state.save()


def test_migration_plan_race_cannot_seed_stale_snapshot(ctx, profile):
    legacy(ctx, blob('fake-initial'))
    claudehome.prepare(ctx, A)
    ctx.snapshot_set('claude', A, blob('fake-replaced'))
    with ctx.locked(), pytest.raises(MissingSnapshot):
        claudehome.ensure_home(ctx, A)
    assert ctx.claude_cred(A).get_live() is None


def test_readd_clears_quarantine_and_pending_verification(ctx, profile):
    old = seat(ctx, profile)
    home = ctx.claude_home(A)
    (home / '.acctsw-quarantined').write_text('1')
    (home / '.acctsw-unverified').write_text('1')
    state = ctx.load_state()
    state.get_seat('claude',A)['auth_error'] = True
    state.save()
    accounts.add(ctx, state, 'claude', email=A, blob=old)
    assert not (home / '.acctsw-quarantined').exists()
    assert not (home / '.acctsw-unverified').exists()
    assert not state.get_seat('claude',A).get('auth_error')
    assert claudehome.load(ctx,A) == old


def test_sync_back_clears_unverified_only_for_proven_exact_owner(ctx, profile):
    value = seat(ctx,profile)
    pending = ctx.claude_home(A) / '.acctsw-unverified'
    pending.write_text('1')
    assert claudehome.sync_back(ctx,ctx.load_state(),A,
        live_identity=identity.ClaudeLiveIdentity(value,A))
    assert not pending.exists()


@pytest.mark.parametrize('operation', ['item-read','item-write','snapshot-read','snapshot-write'])
def test_credential_backend_errors_never_expose_payload(ctx, profile, monkeypatch, operation):
    seat(ctx,profile)
    secret = 'fake-private-keychain-payload'
    def fail(*_, **kwargs):
        raise KeychainError(secret)
    if operation == 'item-read':
        monkeypatch.setattr(ctx.keychain,'get_raw',fail)
        call = ctx.cred['claude'].get_live
    elif operation == 'item-write':
        monkeypatch.setattr(ctx.keychain,'set_raw',fail)
        call = lambda:ctx.claude_cred(A).set_live(blob('fake-new'))
    elif operation == 'snapshot-read':
        monkeypatch.setattr(ctx.keychain,'get',fail)
        call = lambda:ctx.snapshot_get('claude',A)
    else:
        monkeypatch.setattr(ctx.keychain,'set',fail)
        call = lambda:ctx.snapshot_set('claude',A,blob('fake-new'))
    with pytest.raises(KeychainError) as raised:
        call()
    assert secret not in str(raised.value)
    assert raised.value.__suppress_context__


def test_timer_without_registered_seats_does_not_read_stock(ctx, profile, monkeypatch):
    def unexpected():
        pytest.fail('timer read credentials without any registered seat')
    monkeypatch.setattr(ctx.cred['claude'],'get_live',unexpected)
    assert bridge.handle(ctx,{'action':'claude_sync'}) == {'ok':True}
    assert profile[1] == []
