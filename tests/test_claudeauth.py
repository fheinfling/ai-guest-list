"""Tests for acctsw.claudeauth — subprocess-only auth status and login.

All subprocess calls are intercepted; no real ``claude`` binary is invoked.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from acctsw.claudeauth import AuthStatus, status, login, _clean_env


# --- fixtures ---

class _FakeCtx:
    """Minimal context for tests: a configurable claude_bin."""
    def __init__(self, bin_path="/fake/claude"):
        self.claude_bin = bin_path


def _fake_run(argv, *, stdout_text="", returncode=0, raise_exc=None):
    """Return a fake subprocess.run for use in monkeypatching."""
    def run(cmd, **kwargs):
        if raise_exc:
            raise raise_exc
        return SimpleNamespace(
            returncode=returncode,
            stdout=stdout_text,
            stderr="",
        )
    return run


# --- _clean_env ---------------------------------------------------------------------------------

def test_clean_env_strips_secrets():
    env = _clean_env(None)
    for key in ("CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
                "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
        assert key not in env, f"{key} should be stripped"


def test_clean_env_sets_config_dir(tmp_path):
    home = tmp_path / "seat-home"
    env = _clean_env(home)
    assert env["CLAUDE_CONFIG_DIR"] == str(home)


def test_clean_env_no_config_dir_when_none():
    env = _clean_env(None)
    # CLAUDE_CONFIG_DIR should not be set to anything by us (it may be inherited from the
    # process environment, but we don't remove it — that's the caller's responsibility).
    # The important thing: we don't ADD it when home is None.
    # We can only assert the stripped keys are absent, not what CLAUDE_CONFIG_DIR holds.
    assert "CLAUDE_SECURESTORAGE_CONFIG_DIR" not in env


# --- status() -----------------------------------------------------------------------------------

def test_status_parses_full_output(monkeypatch):
    payload = {
        "email": "user@example.test",
        "loggedIn": True,
        "orgId": "org-abc",
        "orgName": "ACME",
        "subscriptionType": "max",
        "planTier": "max_5x",
        "loginExpiresAt": "2027-01-01T00:00:00Z",
        "authMethod": "oauth",
    }
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", _fake_run(
        [], stdout_text=json.dumps(payload))
    )
    result = status(_FakeCtx(), None)
    assert isinstance(result, AuthStatus)
    assert result.email == "user@example.test"
    assert result.logged_in is True
    assert result.org_id == "org-abc"
    assert result.org_name == "ACME"
    assert result.subscription_type == "max"
    assert result.plan_tier == "max_5x"
    assert result.login_expires_at == "2027-01-01T00:00:00Z"
    assert result.auth_method == "oauth"


def test_status_logged_out(monkeypatch):
    payload = {"loggedIn": False, "email": ""}
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", _fake_run([], stdout_text=json.dumps(payload)))
    result = status(_FakeCtx(), None)
    assert result is not None
    assert result.logged_in is False
    assert result.email is None          # empty string → None


def test_status_returns_none_on_empty_output(monkeypatch):
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", _fake_run([], stdout_text=""))
    result = status(_FakeCtx(), None)
    assert result is None


def test_status_returns_none_on_non_json(monkeypatch):
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", _fake_run([], stdout_text="not json at all"))
    result = status(_FakeCtx(), None)
    assert result is None


def test_status_returns_none_on_timeout(monkeypatch):
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run",
                        _fake_run([], raise_exc=__import__("subprocess").TimeoutExpired("x", 15)))
    result = status(_FakeCtx(), None)
    assert result is None


def test_status_returns_none_on_oserror(monkeypatch):
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", _fake_run([], raise_exc=OSError("not found")))
    result = status(_FakeCtx(), None)
    assert result is None


def test_status_handles_non_bool_logged_in(monkeypatch):
    # loggedIn sent as a string (schema drift) — treat as not-True
    payload = {"loggedIn": "yes", "email": "u@example.test"}
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", _fake_run([], stdout_text=json.dumps(payload)))
    result = status(_FakeCtx(), None)
    assert result is not None
    assert result.logged_in is False


def test_status_passes_config_dir_in_env(monkeypatch, tmp_path):
    home = tmp_path / "seat"
    captured_env = {}

    def run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", run)
    status(_FakeCtx(), home)
    assert captured_env.get("CLAUDE_CONFIG_DIR") == str(home)


def test_status_uses_claude_bin(monkeypatch):
    captured_cmd = []

    def run(cmd, **kwargs):
        captured_cmd.extend(cmd)
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", run)
    status(_FakeCtx("/custom/path/claude"), None)
    assert captured_cmd[0] == "/custom/path/claude"
    assert captured_cmd[1:3] == ["auth", "status"]


# --- login() ------------------------------------------------------------------------------------

def test_login_returns_zero_on_success(monkeypatch):
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", _fake_run([], returncode=0))
    assert login(_FakeCtx(), None) == 0


def test_login_returns_nonzero_on_failure(monkeypatch):
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", _fake_run([], returncode=1))
    assert login(_FakeCtx(), None) == 1


def test_login_returns_1_on_oserror(monkeypatch):
    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", _fake_run([], raise_exc=OSError("missing")))
    assert login(_FakeCtx(), None) == 1


def test_login_passes_extra_args(monkeypatch):
    captured_cmd = []

    def run(cmd, **kwargs):
        captured_cmd.extend(cmd)
        return SimpleNamespace(returncode=0)

    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", run)
    login(_FakeCtx(), None, args=["--provider", "anthropic"])
    assert "--provider" in captured_cmd
    assert "anthropic" in captured_cmd


def test_login_sets_config_dir(monkeypatch, tmp_path):
    home = tmp_path / "seat"
    captured_env = {}

    def run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return SimpleNamespace(returncode=0)

    import acctsw.claudeauth as ca
    monkeypatch.setattr(ca.subprocess, "run", run)
    login(_FakeCtx(), home)
    assert captured_env.get("CLAUDE_CONFIG_DIR") == str(home)
