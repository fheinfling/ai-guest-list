"""Run ``claude auth status`` and ``claude auth login`` as subprocesses.

Never stores, copies, or sends Claude OAuth tokens. Both helpers are pure subprocess calls that
read from CLAUDE_CONFIG_DIR; the caller is responsible for supplying the right seat home.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import json
import subprocess


@dataclass(frozen=True)
class AuthStatus:
    """Parsed output of ``claude auth status --json``."""
    email: str | None = None
    logged_in: bool = False
    org_id: str | None = None
    org_name: str | None = None
    subscription_type: str | None = None
    plan_tier: str | None = None
    login_expires_at: str | None = None
    auth_method: str | None = None


def _clean_env(home: Path | None) -> dict:
    """Environment for a ``claude auth`` subprocess.

    Mirrors the cleanup in ``authflows.py:38–48``: harden the interpreter environment, strip
    keys that could redirect Claude to a different credential store, then set CLAUDE_CONFIG_DIR
    to the seat's home so each seat's login state is read and written independently.
    """
    from .procenv import harden_env
    env = harden_env()
    for key in ("CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
                "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
        env.pop(key, None)
    if home is not None:
        env["CLAUDE_CONFIG_DIR"] = str(home)
    else:
        # The stock login (~/.claude), even when called from a terminal running on a seat.
        env.pop("CLAUDE_CONFIG_DIR", None)
    return env


def _claude_exe(ctx) -> str:
    """The real ``claude`` binary, never the ``cl`` wrapper."""
    return ctx.claude_bin or "claude"


def status(ctx, home: Path | None) -> AuthStatus | None:
    """Run ``claude auth status --json`` and return parsed fields.

    Sets ``CLAUDE_CONFIG_DIR=home`` when *home* is not None so the query is scoped to that seat.
    Returns None when the output cannot be parsed (tool not found, non-JSON, timeout, etc.).
    Never raises.
    """
    exe = _claude_exe(ctx)
    env = _clean_env(home)
    try:
        result = subprocess.run(
            [exe, "auth", "status", "--json"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        raw = result.stdout.strip()
        if not raw:
            return None
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    def _str(key: str) -> str | None:
        v = data.get(key)
        return v if isinstance(v, str) and v else None

    def _bool(key: str) -> bool:
        v = data.get(key)
        return bool(v) if isinstance(v, bool) else False

    return AuthStatus(
        email=_str("email"),
        logged_in=_bool("loggedIn"),
        org_id=_str("orgId"),
        org_name=_str("orgName"),
        subscription_type=_str("subscriptionType"),
        plan_tier=_str("planTier"),
        login_expires_at=_str("loginExpiresAt"),
        auth_method=_str("authMethod"),
    )


def login(ctx, home: Path | None, args=()) -> int:
    """Run ``claude auth login`` in the foreground with ``CLAUDE_CONFIG_DIR=home``.

    Returns the subprocess exit code (0 on success). Never raises.
    """
    exe = _claude_exe(ctx)
    env = _clean_env(home)
    try:
        result = subprocess.run([exe, "auth", "login", *args], env=env)
        return result.returncode
    except Exception:
        return 1
