"""Claude seat lifecycle: create homes, sign in, rehome, retire.

All interactions with Claude credentials go through subprocess-only ``claudeauth``; this module
never reads, copies, or stores OAuth tokens. Keychain access is delete-only (cleaning up leftover
items for newly-created homes).

New seats get a random 8-hex home id under ``clh/<id>`` (mode 0700). The id is recorded in
``seat["home"]``; ``ctx.claude_home(email)`` resolves through that mapping.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from . import claudeauth, claudehome
from .accounts import _PLAN_LABELS
from .context import Context
from .errors import AcctswError, CannotIdentify
from .switch import switch
from .util import iso, now

if TYPE_CHECKING:
    from .state import State

log = logging.getLogger(__name__)


def new_home(ctx: Context) -> Path:
    """Create a fresh private home directory for a new Claude seat.

    Returns the path. Deletes any leftover Keychain item for that home (delete-only, never read)
    so a recycled random id cannot inherit stale credentials.
    """
    clh_root = ctx.data_dir / "clh"
    while True:
        home_id = claudehome.new_home_id()
        home = claudehome.home_path(home_id, clh_root)
        if not home.exists():
            break
    home.mkdir(parents=True, mode=0o700)
    os.chmod(home, 0o700)
    # Delete any leftover Keychain item for this exact path (should not exist for a fresh id,
    # but delete-only is safe even when absent).
    svc = claudehome.service_name(str(home))
    try:
        ctx.keychain.delete(svc, ctx.cred["claude"].account)
    except Exception:
        pass
    return home


def signin(ctx: Context, seat: str | None = None, name: str | None = None, args=()) -> int:
    """Full Claude sign-in lifecycle using an isolated random home.

    1. Create a new private home (clh/<8-hex>, mode 0700).
    2. Run ``claude auth login`` inside it.
    3. Run ``claude auth status`` to identify the signed-in account.
    4. Under the store lock: write seat["home"] + seat["auth"] to state, select the seat.
    5. On failure: remove the home directory (the Keychain item is never written by us).

    ``seat`` constrains which email is allowed (error if mismatch). ``args`` are appended to
    ``claude auth login`` (e.g. ``["--provider", "anthropic"]``).
    """
    from . import accounts
    if name is not None:
        name = accounts.normalized_name(name)

    home = new_home(ctx)
    _succeeded = False
    try:
        rc = claudeauth.login(ctx, home, args=args)
        if rc:
            return rc

        auth = claudeauth.status(ctx, home)
        if auth is None or not auth.logged_in or not auth.email:
            raise CannotIdentify(
                "could not identify the signed-in account; no seat was changed")

        email = auth.email
        if seat and email.lower() != seat.lower():
            raise AcctswError(
                f"signed into {email}, not {seat}; no seat was changed. "
                f"To add that account, run `acctsw signin claude` again.")

        with ctx.locked():
            state = ctx.load_state()
            # Canonical email: reuse existing seat's email if case-folded match exists.
            email = next(
                (e for e in state.accounts("claude") if e.lower() == email.lower()), email)

            if name is not None:
                from .accounts import validated_name
                try:
                    validated_name(state, "claude", email, name)
                except AcctswError as e:
                    log.warning("name not applied: %s", e)
                    name = None

            # Write shared config into the new home before saving to state.
            claudehome.merge_config(ctx, email, capture=True, home=home)

            # Build auth dict from status output.
            auth_dict = {
                "email": auth.email,
                "org_id": auth.org_id,
                "subscription_type": auth.subscription_type,
                "plan_tier": auth.plan_tier,
                "logged_in": auth.logged_in,
                "login_expires_at": auth.login_expires_at,
                "checked_at": iso(now()),
            }
            plan = _plan_from_subscription(auth.subscription_type)

            seat_obj = state.upsert_seat("claude", email, name=name, plan=plan)
            seat_obj["home"] = home.name
            seat_obj["auth"] = auth_dict
            if plan:
                seat_obj["plan"] = plan

            # Save state before switch so ctx.claude_home() finds the new home id on disk.
            # (ctx.claude_home reads state via State.load; the in-memory update above is not
            # visible until state.save() is called.)
            state.save()
            # Invalidate the home mapping cache so ctx.claude_home picks up the new entry.
            ctx.__dict__.pop("_claude_home_cache", None)

            state.data["tools"]["claude"].pop("stock_logged_out", None)
            switch(ctx, state, "claude", email, sync=False)

        _succeeded = True
        print(f"✓ seat saved — claude:{email} (now on the floor)")
        return 0

    except AcctswError:
        raise
    except Exception:
        raise AcctswError("sign-in failed — please try again") from None
    finally:
        if not _succeeded:
            # On failure, remove the home we created.
            import shutil
            try:
                shutil.rmtree(home, ignore_errors=True)
            except Exception:
                pass


def _plan_from_subscription(subscription_type: str | None) -> str | None:
    """Map a subscriptionType string to a display plan label."""
    if not subscription_type:
        return None
    return _PLAN_LABELS.get(subscription_type.lower(), subscription_type.title()) or None


def refresh_auth_status(ctx: Context, email: str) -> None:
    """Refresh seat["auth"] from ``claude auth status`` for the given seat.

    Runs the subprocess OUTSIDE the store lock, then acquires the lock for the write.
    Safe to call from background threads. No-op if the seat does not exist.
    """
    home = ctx.claude_home(email)
    auth = claudeauth.status(ctx, home)
    if auth is None:
        return
    auth_dict = {
        "email": auth.email,
        "org_id": auth.org_id,
        "subscription_type": auth.subscription_type,
        "plan_tier": auth.plan_tier,
        "logged_in": auth.logged_in,
        "login_expires_at": auth.login_expires_at,
        "checked_at": iso(now()),
    }
    plan = _plan_from_subscription(auth.subscription_type)
    with ctx.locked():
        state = ctx.load_state()
        seat = state.get_seat("claude", email)
        if seat is None:
            return
        seat["auth"] = auth_dict
        if plan:
            seat["plan"] = plan
        state.save()


def rehome(ctx: Context, state: "State", email: str, new_id: str) -> str:
    """Point a seat at a new home id, retiring the old one.

    Returns the old home id (or the new id if no prior home existed).
    """
    seat = state.get_seat("claude", email)
    if seat is None:
        raise AcctswError(f"unknown seat: claude:{email}")
    old_id = seat.get("home")
    seat["home"] = new_id
    ctx.__dict__.pop("_claude_home_cache", None)
    if old_id and old_id != new_id:
        retire(ctx, state, old_id)
        return old_id
    return new_id


def retire(ctx: Context, state: "State", home_id: str) -> bool:
    """Delete a seat home directory and its Keychain item if no live session uses it.

    Returns True if the home was removed, False if deferred (session still running) or
    the home did not exist.
    """
    from . import session as session_mod
    clh_root = ctx.data_dir / "clh"
    home = clh_root / home_id
    # Check whether a session is active on this home.
    for record in session_mod.active_sessions(ctx.data_dir, "claude"):
        if record.get("home") == home_id:
            # Defer: mark for GC and leave the home intact.
            retired = state.data.setdefault("_retired_homes", [])
            if home_id not in retired:
                retired.append(home_id)
            return False
    # No active session: remove the home and its Keychain item.
    svc = claudehome.service_name(str(home))
    try:
        ctx.keychain.delete(svc, ctx.cred["claude"].account)
    except Exception:
        pass
    if home.exists():
        import shutil
        try:
            shutil.rmtree(home, ignore_errors=True)
        except Exception:
            pass
        return True
    return False


def gc_retired(ctx: Context, state: "State") -> int:
    """Remove homes that were deferred by retire() once their sessions have ended.

    Returns the count of homes actually removed.
    """
    pending = list(state.data.get("_retired_homes") or [])
    if not pending:
        return 0
    removed = 0
    still_pending = []
    for home_id in pending:
        if retire(ctx, state, home_id):
            removed += 1
        else:
            still_pending.append(home_id)
    if still_pending:
        state.data["_retired_homes"] = still_pending
    else:
        state.data.pop("_retired_homes", None)
    return removed
