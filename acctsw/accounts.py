"""Seat management: add (snapshot the live account), remove, list, status."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from . import TOOLS, identity, seatkind, session
from .context import Context
from .errors import AcctswError, CannotIdentify, NoLiveCreds
from .selection import choose
from .state import State
from .usage import MAX_TRUSTED_AGE_S, SIGNIN_WARN_S, account_fingerprint, account_workspace
from .util import email_key, now, iso, parse_iso, jwt_payload

# raw plan code -> display label (spec §4: Business|Team|Pro|Max|Free)
_PLAN_LABELS = {"business": "Business", "team": "Team", "enterprise": "Enterprise",
                "pro": "Pro", "plus": "Plus", "max": "Max", "free": "Free"}


def effective_name(seat: dict) -> str:
    return seat.get("name") or seat["email"].split("@")[0]


def name_clash(state: State, tool: str, email: str, name: str) -> tuple[str, dict] | None:
    """Find another subscription seat with this display name; blank always clears."""
    for other_tool in TOOLS:
        for other_email, seat in state.accounts(other_tool).items():
            if ((other_tool, other_email) != (tool, email) and name
                    and effective_name(seat).casefold() == name.casefold()):
                return other_tool, seat
    return None


def normalized_name(name: str) -> str:
    """The stored form of a seat name; raises for what no seat could ever be called."""
    if not isinstance(name, str):
        raise AcctswError("Name must be text.")
    name = " ".join(name.split())
    if len(name) > 32:
        raise AcctswError("Keep it to 32 characters.")
    return name


def validated_name(state: State, tool: str, email: str, name: str) -> str:
    name = normalized_name(name)
    current = state.get_seat(tool, email)
    # A case-only edit of an existing duplicate must not make that old duplicate a new blocker.
    if current and name.casefold() == effective_name(current).casefold():
        return name
    clash = name_clash(state, tool, email, name)
    if clash:
        other_tool, seat = clash
        raise AcctswError(f'"{effective_name(seat)}" is already the {other_tool.title()} seat '
                          f'{seat["email"]}. Pick another name.')
    return name


def rename(ctx: Context, state: State, tool: str, email: str, name: str) -> dict:
    if tool not in TOOLS:
        raise AcctswError(f"unknown tool: {tool}")
    if state.get_seat(tool, email) is None:
        raise AcctswError(f"unknown seat: {tool}:{email}")
    state.set_seat_name(tool, email, validated_name(state, tool, email, name))
    state.save()
    return state.get_seat(tool, email)


def plan_of(tool: str, blob: str | None) -> str | None:
    """Best-effort plan/tier from a credential blob (codex JWT / claude oauth)."""
    if not blob:
        return None
    try:
        d = json.loads(blob)
    except (json.JSONDecodeError, TypeError):
        return None
    raw = None
    if tool == "codex":
        p = jwt_payload((d.get("tokens") or {}).get("id_token", ""))
        raw = (p.get("https://api.openai.com/auth") or {}).get("chatgpt_plan_type") or p.get("chatgpt_plan_type")
    else:
        raw = (d.get("claudeAiOauth") or {}).get("subscriptionType")
    return _PLAN_LABELS.get(str(raw).lower(), str(raw).title()) if raw else None


def add(ctx: Context, state: State, tool: str, *, name: str | None = None,
        email: str | None = None, blob: str | None = None) -> dict[str, Any]:
    """Snapshot the currently-live account for ``tool`` into a seat.

    The caller is expected to have signed in via the official flow first (so the live creds are
    the account being added). After adding, that account becomes the active seat (it *is* live).

    ``blob`` lets a caller that already read the live creds (under a lock) pass the EXACT bytes to
    snapshot, closing a TOCTOU where a second get_live() here could read a different account than the
    caller validated the email from. When ``blob`` is given, ``email`` should be too (this does not
    re-derive it). When omitted, the live creds are read here as before.
    """
    live = blob if blob is not None else ctx.cred[tool].get_live()
    if not live:
        raise NoLiveCreds(f"no live {tool} credentials — run `acctsw signin {tool}`")
    em = email or (identity.claude_profile_email(live, ctx.claude_bin) if tool == "claude"
                   else identity.live_email(ctx, tool))
    if not em:
        raise CannotIdentify(f"could not determine the account email for {tool}")
    if tool == "claude":
        em = next((known for known in state.accounts(tool) if email_key(known) == email_key(em)), em)
    if name is not None:
        name = validated_name(state, tool, em, name)
    ctx.snapshot_set(tool, em, live)
    if tool == "claude":
        from . import claudehome
        claudehome.save(ctx, em, live)
        state.data["tools"][tool]["captured_stock_digest"] = _claude_digest(live)
    seat = state.upsert_seat(tool, em, name=name, plan=plan_of(tool, live))
    if name is not None:
        # upsert_seat ignores falsy names; set_seat_name also handles clearing the name.
        state.set_seat_name(tool, em, name)
    # Fingerprint the PERSON behind the creds so we can warn when two seats are secretly the same
    # login (shared quota — they can't cover each other), and record the workspace/subscription id
    # beside it (colleagues share that one, yet each has their own windows). Stamped now so the
    # warning shows the moment a duplicate is added, before any usage poll.
    fp, ws = account_fingerprint(tool, live), account_workspace(tool, live)
    if fp or ws:
        seat = state.get_seat(tool, em)
        if fp:
            seat["account_id"] = fp
        if ws:
            seat["workspace_id"] = ws
    state.set_active(tool, em)  # the freshly signed-in account is what's live now
    _creds_refreshed(state, tool, em)
    state.save()
    return seat


def _creds_refreshed(state: State, tool: str, em: str) -> None:
    """A seat's stored credentials just changed (re-login / capture / out-of-band login). Clear any
    stale auth error and reset the usage backoff so the NEXT poll re-validates immediately and the
    'log in' badge clears — instead of the seat staying stuck behind the (up to 1h) error backoff.
    Without this, fixing a revoked seat never reflects in the app until the backoff expires."""
    seat = state.get_seat(tool, em)
    if seat is None:
        return
    seat.pop("auth_error", None)  # a new login replaces the revoked refresh credential
    seat.pop("signin", None)      # ...and any signed-out verdict; the next poll classifies it afresh
    u = seat.get("usage")
    if not isinstance(u, dict):  # upsert_seat seeds usage as None until the first poll
        u = {}
        seat["usage"] = u
    u["error"] = None
    u["error_streak"] = 0
    u["stale"] = False
    # Both timestamps participate in cache/backoff decisions. Clearing only fetched_at stopped
    # working once failed-attempt time became separate from last-success time.
    u["fetched_at"] = None
    u["last_attempted_at"] = None  # force the next refresh to run (not skipped as "cached")


def reconcile_codex(ctx: Context, state: State) -> str | None:
    """Capture a fresh/out-of-band ~/.codex into the matching account's home (ISO-B1).

    Plain `codex`/the GUI rotate ~/.codex in place; before we use or switch homes we capture those
    fresh creds into the owning account's home (it's the freshest copy), and adopt them as active if
    the user signed into a different known seat out-of-band. Unknown identities are left untouched.
    Returns the reconciled email, or None.
    """
    live = ctx.cred["codex"].get_live()
    if not live:
        return None
    em = ctx.cred["codex"].email_of(live)
    if not em or em not in state.accounts("codex"):
        return None
    changed = ctx.snapshot_get("codex", em) != live
    ctx.snapshot_set("codex", em, live)            # ~/.codex is the freshest copy for `em`
    dirty = False
    if changed:
        # creds rotated/re-logged out-of-band → clear any stale auth error so the app auto-recovers.
        _creds_refreshed(state, "codex", em)
        dirty = True
    if state.active("codex") != em:
        state.set_active("codex", em)              # honor an out-of-band login/switch
        dirty = True
    if dirty:
        state.save()
    return em


def _claude_digest(blob: str) -> str:
    import hashlib
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def reconcile_claude(
        ctx: Context, state: State,
        *, live_identity: identity.ClaudeLiveIdentity | None = None) -> str | None:
    """Capture a fresh/out-of-band Claude Keychain login into the matching seat snapshot.

    Claude's credential blob has no email, so comparing it with ``state.active`` cannot identify its
    owner. Anthropic's OAuth profile identifies the access token's owner: a known out-of-band
    login is adopted and captured under its real seat, while an unknown/inconclusive identity is
    never written over the old active seat's snapshot. Lock-owning callers resolve and pass
    ``live_identity`` before taking the flock; direct callers may omit it when no lock is held.
    The blob/email pair is revalidated here so a login racing between those phases is also a no-op.
    """
    if not state.accounts("claude"):
        return None
    if live_identity is None:
        current = ctx.cred["claude"].get_live()
        if (not current or state.data["tools"]["claude"].get("captured_stock_digest")
                == _claude_digest(current)):
            return None
    resolved = live_identity or identity.claude_live_identity(ctx)
    live = resolved.blob
    if live and state.data["tools"]["claude"].get("captured_stock_digest") == _claude_digest(live):
        return None
    if not live:
        return None
    # The identity answer belongs only to the exact bytes sent to the profile endpoint. If an
    # official login replaced the Keychain item while the caller waited for the flock, writing the
    # new bytes under the old answer would recreate the cross-account snapshot corruption guard.
    if ctx.cred["claude"].get_live() != live:
        return None
    em = resolved.email
    if not em:
        return None
    em = next((known for known in state.accounts("claude") if email_key(known) == email_key(em)), None)
    if em is None:
        return None
    # Reconciliation must not bypass convergence's owner/CAS/ambiguity decision. In particular,
    # a tie between two changed copies is NOT authority to reinstall stock over a private home.
    home = ctx.claude_cred(em).get_live()
    if home is not None and home != live:
        if not ctx._store_lock_held():
            from . import claudesync
            claudesync.converge(ctx)
            state.data = ctx.load_state().data
            home = ctx.claude_cred(em).get_live()
        if home != live or ctx.cred["claude"].get_live() != live:
            return None
    before = ctx.snapshot_get("claude", em)
    from . import claudesync
    tracker = claudesync.tracker(ctx)
    coordinated = any(seen and seen.blob == live for seen in
                      (tracker.proofs.get(None), tracker.seen.get(None)))
    if coordinated and before != live:
        # The coordinator deliberately preserved a racing/ambiguous snapshot. Never bypass it.
        return None
    changed = before != live
    if changed:
        ctx.snapshot_set("claude", em, live)
    if home is None:
        from . import claudehome
        # Observer capture may seed an empty item, but may not replace a racing home login.
        claudehome.ensure_home(ctx, em, capture=True)
    state.data["tools"]["claude"]["captured_stock_digest"] = _claude_digest(live)
    if changed:
        _creds_refreshed(state, "claude", em)
    if state.active("claude") != em:
        state.set_active("claude", em)
    state.save()
    return em


def remove(ctx: Context, state: State, tool: str, email: str) -> bool:
    """Remove a seat: delete its keychain snapshot and its state entry. Returns True if it existed."""
    ctx.snapshot_delete(tool, email)
    existed = state.remove_seat(tool, email)
    state.save()
    return existed


def _usage_pct(seat: dict, win: str):
    w = ((seat.get("usage") or {}).get("windows") or {}).get(win) or {}
    return w.get("used_pct")


def _signin_view(seat: dict, at: datetime) -> tuple[bool, datetime | None, bool]:
    """(signed_out, signin_expires_at, signin_expiring) from the verdict the last poll stored."""
    signin = seat.get("signin") or {}
    signed_out = bool(signin.get("signed_out"))
    expires = None if signed_out else parse_iso(signin.get("expires_at"))
    left = (expires - at).total_seconds() if expires else None
    return signed_out, expires, left is not None and 0 < left <= SIGNIN_WARN_S


# Claude readings arrive only while a session runs on the seat (its status line), so a parked
# seat's last reading is routinely hours old. Show it as a last known value ("~") instead of
# hiding it; it turns approximate once it is this old.
CLAUDE_READING_STALE_S = 300


def _seat_view(seat: dict, *, active: bool, at: datetime,
               active_session: dict | None = None, tool: str | None = None) -> dict[str, Any]:
    until = parse_iso(seat.get("limited_until"))
    limited = until is not None and until > at
    usage = seat.get("usage") or {}
    fetched_at = parse_iso(usage.get("fetched_at"))
    usage_age_s = max(0.0, (at - fetched_at).total_seconds()) if fetched_at else None
    in_session = bool(active_session and active_session.get("email") == seat["email"])
    error = usage.get("error")
    signed_out, signin_expires, signin_expiring = _signin_view(seat, at)
    return {
        "email": seat["email"],
        "name": effective_name(seat),
        "custom_name": seat.get("name") or "",
        "plan": seat.get("plan"),
        "kind": seatkind.kind(seat),
        "active": active,
        "limited": limited,
        "limited_until": seat.get("limited_until") if limited else None,
        # A 401 is actionable only for the active seat: cached access-token expiry on a parked seat
        # is routine. A 403 means the entitlement itself is gone and is actionable on every seat, and
        # so is a seat with no usable login left anywhere (signed out).
        "needs_login": bool(seat.get("auth_error")) or (active and error == "unauthorized")
                       or error == "forbidden" or signed_out,
        "entitlement_revoked": error == "forbidden",
        "signed_out": signed_out,
        # When the login stops renewing itself (Claude's refresh-token expiry); None when unknown.
        "signin_expires_at": iso(signin_expires) if signin_expires else None,
        "signin_expiring": signin_expiring,
        "in_session": in_session,
        "session_started_at": active_session.get("started_at") if in_session else None,
        "usage_fetched_at": usage.get("fetched_at") if fetched_at else None,
        "usage_stale": bool(usage.get("stale")) or (
            tool == "claude" and usage_age_s is not None and usage_age_s > CLAUDE_READING_STALE_S),
        "usage_age_s": usage_age_s,
        "usage_unknown": (tool != "claude" and usage_age_s is not None
                          and usage_age_s > MAX_TRUSTED_AGE_S),
        "usage5h": _usage_pct(seat, "5h"),
        "usageWeek": _usage_pct(seat, "weekly"),
        "usage": usage or None,
        "added_at": seat.get("added_at"),
        "last_on_floor": seat.get("last_on_floor"),
        # the PERSON behind the creds; two seats sharing it are one login on one quota
        "account_id": seat.get("account_id"),
        # the subscription/workspace; colleagues share it but each has their own windows
        "workspace_id": seat.get("workspace_id"),
        "shared_account": False,       # filled by _mark_shared_accounts
        "shared_account_with": [],
        "shared_workspace_with": [],   # informational only — same workspace, different people
    }


def _mark_shared_accounts(seats: list[dict[str, Any]]) -> None:
    """Flag seats that are ONE PERSON signed in twice (same account_id fingerprint) — they draw on
    the same quota, so when one is limited they all are; auto-switch can never find headroom between
    them. Seats that only share a WORKSPACE (Team/Business colleagues: one workspace id, different
    people) are real headroom — each member has their own 5h/weekly windows — so they get the
    informational ``shared_workspace_with`` list and no flag, no warning. Seats with no known ids yet
    (never polled) are left unmarked."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for s in seats:
        if s.get("account_id"):
            groups.setdefault(s["account_id"], []).append(s)
    for members in groups.values():
        if len(members) > 1:
            emails = [m["email"] for m in members]
            for m in members:
                m["shared_account"] = True
                m["shared_account_with"] = [e for e in emails if e != m["email"]]
    spaces: dict[str, list[dict[str, Any]]] = {}
    for s in seats:
        if s.get("workspace_id"):
            spaces.setdefault(s["workspace_id"], []).append(s)
    for members in spaces.values():
        for m in members:
            # Same-person siblings are already reported as shared_account; don't say it twice.
            m["shared_workspace_with"] = [x["email"] for x in members
                                          if x["email"] != m["email"]
                                          and x["email"] not in m["shared_account_with"]]


def _assign_statuses(seats: list[dict[str, Any]]) -> None:
    """Set exactly one status per seat (spec §5): active|ready|resting|queued|needs-login.

    'queued' (up next) applies only when EVERY seat of a provider is resting/needs-login — the
    soonest-to-reset is held as up-next instead of resting.
    """
    usable = [s for s in seats if not s["needs_login"]]
    all_capped = bool(usable) and all(s["limited"] for s in usable)
    soonest = None
    if all_capped:
        capped = [s for s in usable if s["limited"]]
        soonest = min(capped, key=lambda s: s["limited_until"] or "")["email"] if capped else None
    for s in seats:
        if s["needs_login"]:
            s["status"] = "needs-login"
        # A terminal can outlive a credential switch. Its heartbeat says nothing about this
        # seat's health or who holds the live credentials; keep those signals independent.
        elif s["active"]:
            s["status"] = "active"
        elif all_capped and s["email"] == soonest:
            s["status"] = "queued"
        elif s["limited"]:
            s["status"] = "resting"
        else:
            s["status"] = "ready"


def list_seats(state: State, tool: str, at: datetime | None = None,
               data_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return renderer-ready seats.

    ``data_dir`` is optional for CLI/backward compatibility. The menubar passes it so the read side
    can attach the newest verified supervised-session heartbeat to each matching seat.
    """
    at = at or now()
    active = state.active(tool)
    running: dict[str, list[dict]] = {}
    if data_dir is not None:
        for s in session.active_sessions(data_dir, tool):
            running.setdefault(s["email"], []).append(s)
    seats = [
        _seat_view(seat, active=(email == active), at=at,
                   active_session=session.newest_session(running.get(email, [])), tool=tool)
        for email, seat in state.accounts(tool).items()
    ]
    _assign_statuses(seats)
    _mark_shared_accounts(seats)
    return seats


def take_signin_notices(state: State,
                        at: datetime | None = None) -> tuple[list[dict[str, str]], bool]:
    """Notifications for seats that just became signed out or entered the sign-in-expiring window,
    each raised once: the marks live on the seat in the persisted state, so neither a restart nor the
    next poll repeats them. A seat that recovers drops its signed-out mark so a later logout is news
    again; likewise the expiring mark is dropped only once the seat leaves the expiring window (a
    fresh login), not whenever the stated expiry moves within it. Returns the notices and whether
    any mark changed (the caller then saves state). An unknown verdict preserves all marks until
    a poll classifies the seat again."""
    at = at or now()
    notices: list[dict[str, str]] = []
    changed = False
    for tool in ("codex", "claude"):
        for email, seat in state.accounts(tool).items():
            if not seat.get("signin"):
                continue  # credential convergence cleared the verdict, not the notification history
            signed_out, expires, expiring = _signin_view(seat, at)
            marks = seat.get("signin_notified") or {}
            before = dict(marks)
            name = seat.get("name") or email.split("@")[0]
            if signed_out and not marks.get("signed_out"):
                marks["signed_out"] = True
                notices.append({"title": f"{name} needs you to sign in again 🔑",
                                "text": f"{tool} · {email} is signed out, so it can't take the "
                                        f"floor — sign in again to bring it back"})
            elif not signed_out:
                marks.pop("signed_out", None)
            if expiring and not marks.get("expiring"):
                marks["expiring"] = iso(expires)
                notices.append({"title": f"{name}'s sign-in runs out soon ⏳",
                                "text": f"{tool} · {email} stays signed in until "
                                        f"{expires.astimezone():%a %-d %b, %H:%M} — sign in again "
                                        f"before then to keep it on the guest list"})
            elif not expiring:
                marks.pop("expiring", None)
            if marks != before:
                seat["signin_notified"] = marks
                changed = True
    return notices, changed


def _shared_account_warnings(tools_seats: dict[str, list[dict[str, Any]]]) -> list[str]:
    """One human-readable warning per group of seats that are secretly the same person's login.
    Workspace colleagues never reach here: they hold separate windows, so there is nothing to warn
    about (only their credits pool, which the launcher's landing pre-flight handles at hop time)."""
    warnings: list[str] = []
    for tool, seats in tools_seats.items():
        seen: set[str] = set()
        for s in seats:
            if not s.get("shared_account") or s["email"] in seen:
                continue
            group = sorted([s["email"], *s["shared_account_with"]])
            seen.update(group)
            warnings.append(
                f"{len(group)} {tool} seats are the same account ({', '.join(group)}) — the same "
                f"login, so they share one quota and switching between them can't help when it's "
                f"limited. Add a separate {tool} account for real headroom."
            )
    return warnings


def status(ctx: Context, state: State, at: datetime | None = None) -> dict[str, Any]:
    """Full structured status for `status --json` and the menubar."""
    at = at or now()
    settings = state.settings()
    out: dict[str, Any] = {"settings": settings, "tools": {}}
    n_rest = n_ready = 0
    tools_seats: dict[str, list[dict[str, Any]]] = {}
    for tool in ("codex", "claude"):
        sel = choose(state, tool, at)
        seats = list_seats(state, tool, at, data_dir=ctx.data_dir)
        tools_seats[tool] = seats
        n_rest += sum(1 for s in seats if s["status"] in ("resting", "queued"))
        n_ready += sum(1 for s in seats if s["status"] in ("ready", "active"))
        out["tools"][tool] = {
            "active": state.active(tool),
            "plan_label": "CHATGPT BUSINESS" if tool == "codex" else "CLAUDE CODE",
            "seats": seats,
            "selection": {
                "email": sel.email, "available": sel.available,
                "all_limited": sel.all_limited,
                "unlocks_at": sel.unlocks_at.isoformat() if sel.unlocks_at else None,
            },
        }
    out["counts"] = {"resting": n_rest, "ready": n_ready}
    out["warnings"] = _shared_account_warnings(tools_seats)
    return out
