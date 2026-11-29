"""Resolve the account identity (email) of the *currently live* creds for a tool.

- Codex: decode the id_token JWT inside the live ``auth.json``.
- Claude: identity comes from ``claudeauth.status`` only (step 4+). The OAuth profile
  endpoint is no longer called; ``claude_profile_email`` and ``claude_live_identity``
  are stubs retained for step-5 callers that have not yet been migrated.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .context import Context

if TYPE_CHECKING:
    from .usage import HttpGet


@dataclass(frozen=True)
class ClaudeLiveIdentity:
    """Identity answer retained for callers not yet migrated to claudeauth.status.

    blob and email are always None after step 4; retained so switch.py and bridge.py
    that pass ClaudeLiveIdentity through compile without changes.
    """
    blob: str | None
    email: str | None
    retry_after: float | None = None


def live_email(ctx: Context, tool: str) -> str | None:
    if tool == "codex":
        blob = ctx.cred["codex"].get_live()
        return ctx.cred["codex"].email_of(blob) if blob else None
    if tool == "claude":
        return claude_live_identity(ctx).email
    raise ValueError(f"unknown tool: {tool}")


def claude_live_identity(ctx: Context, *, email: str | None = None,
                         get: HttpGet | None = None) -> ClaudeLiveIdentity:
    """Stub: Claude identity is now resolved via claudeauth.status, not the profile endpoint.

    Returns ClaudeLiveIdentity(None, None) so callers that still read .blob/.email get
    None rather than stale data, and the reconcile_claude guard in switch.py no-ops.
    """
    return ClaudeLiveIdentity(None, None)


def claude_profile_email(blob: str, claude_bin: str | None = None,
                         *, get: HttpGet | None = None, on_retry_after=None) -> str | None:
    """Stub: the OAuth /profile endpoint is no longer called (step 4+).

    Returns None so callers that still invoke this get an inconclusive answer rather than
    hitting the network. Remove usages in step 5.
    """
    return None
