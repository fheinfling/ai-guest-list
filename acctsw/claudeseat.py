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

            plan = _plan_from_subscription(auth.subscription_type)
            seat_obj = state.upsert_seat("claude", email, name=name, plan=plan)
            # Re-signing an existing seat: its old folder is retired below (never renamed — the
            # Keychain item name derives from the folder path).
            old_home = seat_obj.get("home")
            seat_obj["home"] = home.name
            store_auth(seat_obj, auth)

            # Save state before switch so ctx.claude_home() finds the new home id on disk.
            # (ctx.claude_home reads state via State.load; the in-memory update above is not
            # visible until state.save() is called.)
            state.save()
            # Invalidate the home mapping cache so ctx.claude_home picks up the new entry.
            ctx.__dict__.pop("_claude_home_cache", None)

            if old_home and old_home != home.name:
                retire(ctx, state, old_home, email=email)
            state.data["tools"]["claude"].pop("stock_logged_out", None)
            # mirror=False: a seat's login lives only in its own folder; never copy it to stock.
            switch(ctx, state, "claude", email, sync=False, mirror=False)

        _succeeded = True
        print(f"✓ seat saved — claude:{email} (now on the floor)")
        return 0

    except AcctswError:
        raise
    except Exception:
        raise AcctswError("sign-in failed — please try again") from None
    finally:
        if not _succeeded:
            # On failure, remove the home we created and whatever login Claude Code may already
            # have saved for it (delete-only, never read).
            _delete_home(ctx, home)


def _plan_from_subscription(subscription_type: str | None) -> str | None:
    """Map a subscriptionType string to a display plan label."""
    if not subscription_type:
        return None
    return _PLAN_LABELS.get(subscription_type.lower(), subscription_type.title()) or None


def store_auth(seat: dict, auth: "claudeauth.AuthStatus") -> None:
    """Record a ``claude auth status`` answer on a seat: identity, plan, and the sign-in verdict
    the UI reads (``seat["signin"]``). A folder signed in to a different account than the seat's
    counts as signed out for this seat."""
    same = bool(auth.email) and auth.email.lower() == str(seat.get("email", "")).lower()
    seat["auth"] = {
        "email": auth.email,
        "org_id": auth.org_id,
        "subscription_type": auth.subscription_type,
        "plan_tier": auth.plan_tier,
        "logged_in": auth.logged_in,
        "login_expires_at": auth.login_expires_at,
        "checked_at": iso(now()),
    }
    signed_in = auth.logged_in and same
    seat["signin"] = {"signed_out": not signed_in,
                      "expires_at": auth.login_expires_at if signed_in else None}
    plan = _plan_from_subscription(auth.subscription_type) if signed_in else None
    if plan:
        seat["plan"] = plan


def refresh_auth_status(ctx: Context, email: str) -> None:
    """Refresh a seat's sign-in state and plan from ``claude auth status`` in its folder.

    Runs the subprocess OUTSIDE the store lock, then acquires the lock for the write.
    Safe to call from background threads. No-op if the seat does not exist or the check failed.
    """
    home = ctx.claude_home(email)
    auth = claudeauth.status(ctx, home)
    if auth is None:
        return
    with ctx.locked():
        state = ctx.load_state()
        seat = state.get_seat("claude", email)
        if seat is None:
            return
        store_auth(seat, auth)
        state.save()


def _delete_home(ctx: Context, home: Path) -> None:
    """Remove a seat folder and its Keychain item. Delete-only: the item is never read."""
    import shutil
    try:
        ctx.keychain.delete(claudehome.service_name(str(home)), ctx.cred["claude"].account)
    except Exception:
        pass
    shutil.rmtree(home, ignore_errors=True)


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
        retire(ctx, state, old_id, email=email)
        return old_id
    return new_id


def retire(ctx: Context, state: "State", home_id: str, *, email: str | None = None) -> bool:
    """Delete a retired seat folder and its Keychain item, or defer it while sessions use it.

    A supervised session keeps the CLAUDE_CONFIG_DIR it was started with, so every terminal
    running on ``email`` right now may still be on this folder. Their pids are recorded in
    ``tools.claude.retired_homes`` and ``gc_retired`` removes the folder once all have exited.
    Returns True if the folder was removed now.
    """
    from . import session as session_mod
    pids = []
    if email:
        pids = [r["pid"] for r in session_mod.active_sessions(ctx.data_dir, "claude")
                if r.get("email") == email and isinstance(r.get("pid"), int)]
    if pids:
        retired = state.data["tools"]["claude"].setdefault("retired_homes", [])
        retired[:] = [r for r in retired if r.get("id") != home_id]
        retired.append({"id": home_id, "pids": pids})
        return False
    home = ctx.data_dir / "clh" / home_id
    existed = home.exists()
    _delete_home(ctx, home)
    return existed


def gc_retired(ctx: Context, state: "State") -> int:
    """Remove deferred folders whose sessions have all exited. Returns how many were removed.

    The caller holds the store lock and saves ``state``.
    """
    from . import session as session_mod
    retired = state.data["tools"]["claude"].get("retired_homes") or []
    if not retired:
        return 0
    keep, removed = [], 0
    for entry in retired:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        if any(session_mod._alive(pid) for pid in entry.get("pids") or []):
            keep.append(entry)
            continue
        _delete_home(ctx, ctx.data_dir / "clh" / entry["id"])
        removed += 1
    if keep:
        state.data["tools"]["claude"]["retired_homes"] = keep
    else:
        state.data["tools"]["claude"].pop("retired_homes", None)
    return removed


def release(ctx: Context, pid: int) -> int:
    """An exiting supervisor gives up its claim on retired folders, then they are removed if no
    other session still holds them. Returns how many folders were removed."""
    with ctx.locked():
        state = ctx.load_state()
        retired = state.data["tools"]["claude"].get("retired_homes") or []
        if not any(pid in (entry.get("pids") or []) for entry in retired
                   if isinstance(entry, dict)):
            return 0
        for entry in retired:
            if isinstance(entry, dict):
                entry["pids"] = [p for p in entry.get("pids") or [] if p != pid]
        removed = gc_retired(ctx, state)
        state.save()
        return removed
