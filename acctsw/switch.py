"""The credential swap primitive — the heart of safe account switching.

Order matters (per plan):
  1. SYNC-BACK FIRST: copy the outgoing account's *current live* creds back into its keychain
     snapshot. Codex/Claude rotate refresh tokens, so the live copy is always the freshest and
     must be preserved or the stored snapshot goes stale and stops working.
  2. Install the chosen account's snapshot into the canonical location ATOMICALLY.
  3. Update active in state and persist.

Supervised children use private homes. The canonical location is only the stock-tool mirror.
"""
from __future__ import annotations

from collections import Counter

from dataclasses import dataclass

from .context import Context
from .errors import MissingSnapshot, UnknownSeat
from .state import State
from .util import iso, now


@dataclass(frozen=True)
class ClaudeLiveIdentity:
    """Retained for call sites that pass live_identity through; always None after step 5."""
    blob: str | None
    email: str | None
    retry_after: float | None = None


def sync_back(ctx: Context, state: State, tool: str, *,
              live_identity: ClaudeLiveIdentity | None = None) -> bool:
    """Persist the live creds of the currently-active seat into its snapshot. Returns True if done.

    Guard: if the live creds belong to a *different* account than ``state.active`` (e.g. the user ran
    a stock login or switched in the GUI), capture/adopt a known identity or skip the sync-back
    instead of corrupting the old seat's snapshot with foreign bytes. Codex identifies from its JWT;
    Claude must reconcile through the OAuth profile endpoint because its blob has no email.
    Lock-owning Claude callers must resolve and pass ``live_identity`` before taking the flock.
    """
    if tool == "claude":
        # Claude seats use their own per-home credential items; there is no stock Keychain item
        # to sync back to. The per-home sync_back in claudehome.py handles Claude credential
        # capture separately. Step 4: stock reconcile_claude is no longer called here.
        return False
    active = state.active(tool)
    if not active:
        return False
    if tool == "codex":
        from .session import active_session
        running = active_session(ctx.data_dir, tool, email=active)
        if running and running.get("email") == active:
            # The child rotates credentials in its private home. A GUI/CLI switch changes the
            # mirror before the supervisor hands off; copying that older mirror back would lose
            # the running child's latest refresh token.
            return False
    live = ctx.cred[tool].get_live()
    if not live:
        return False
    live_email = ctx.cred[tool].email_of(live)
    if tool == "codex" and live_email != active:
        return False  # unknown or mismatch — never clobber the active seat's store
    if tool != "codex" and live_email is not None and live_email != active:
        return False
    ctx.snapshot_set(tool, active, live)   # codex → per-account home; claude → keychain
    return True


def switch(ctx: Context, state: State, tool: str, email: str, *, sync: bool = True,
           manual: bool = False, confirmed_crossing: bool = False,
           mirror: bool = True,
           save: bool = True,
           live_identity: ClaudeLiveIdentity | None = None) -> None:
    """Make ``email`` the active seat for ``tool``.

    ``sync=False`` skips sync-back from the stock mirror. Both supervised tools maintain their
    own homes; ``mirror=False`` also leaves stock credentials alone (supervised Claude hops).
    ``manual=True`` records a request for supervised sessions to resume on the selected seat. It
    answers the business/personal question for sessions whose move does not cross and raises one
    (``seatkind.request``, session id = the supervisor's pid) for each session it would cross.
    ``confirmed_crossing=True`` on a manual switch approves those live crossings once instead.
    ``save=False`` lets a lock-owning caller persist additional hop metadata in the same write.
    """
    if email not in state.accounts(tool):
        raise UnknownSeat(f"no seat '{email}' for {tool}")
    # Before sync-back: that already writes a snapshot. A newer engine's store is not ours to
    # rewrite in an older credential format (see state.MIN_CREDENTIAL_WRITER).
    state.require_credential_writer()

    # 1. sync-back outgoing (no-op if switching to the same / no active seat)
    if sync:
        sync_back(ctx, state, tool, live_identity=live_identity)

    # 2. install chosen account's stored creds into the canonical location (the active mirror).
    # Claude: credentials live only in each seat's own home; there is no blob to install and no
    # stock Keychain item to write.  Just set up the home's symlinks and merge its config.
    if tool == "claude":
        from . import claudehome
        claudehome.ensure_home(ctx, email)
    else:
        blob = ctx.snapshot_get(tool, email)
        if blob is None:
            raise MissingSnapshot(f"stored creds for codex:{email} not found — re-add this seat")
        if mirror and (manual or not state.data["tools"][tool].get("stock_logged_out")):
            ctx.set_live(tool, blob)
            state.data["tools"][tool].pop("stock_logged_out", None)

    # 3. record active
    state.set_active(tool, email)
    state.set_last_on_floor(tool, email, iso(now()))
    if manual:
        # An explicit click/CLI request authorizes a live handoff. Ordinary active-pointer
        # changes (login reconciliation, usage polling) must never interrupt a healthy child.
        # The caller holds the state lock and save() increments this revision. It already
        # gives every click a unique ID without an extra stdlib dependency in older bundles.
        state.data["tools"][tool]["manual_switch"] = {
            "id": int(state.data.get("rev", 0)) + 1, "email": email,
        }
        # The user picked this seat. For a terminal whose move onto it does not cross business/
        # personal (or takes it back to its own home seat) that answers any open question; such
        # terminals move on this click. Crossing terminals need the inline confirmation before
        # this click can approve their moves; other callers continue to raise questions.
        from . import seatkind
        from .session import active_sessions
        sessions = sorted(active_sessions(ctx.data_dir, tool), key=lambda s: s["pid"])
        asks = []
        for record in sessions:
            origin, home = record["email"], record.get("home") or record["email"]
            if origin == email:
                continue
            if seatkind.crosses(state, tool, origin, email, home=home):
                asks.append((origin, str(record["pid"]), home))
            else:
                seatkind.chosen(state, tool, origin, email)
        # After chosen(), which closes a direction's requests and spends any old once grant.
        if confirmed_crossing:
            for origin, count in Counter(origin for origin, _sid, _home in asks).items():
                seatkind.approve(state, tool, origin, email, "once", via="manual", uses=count)
        else:
            for origin, sid, home in asks:
                seatkind.request(state, tool, origin, email, sid, home=home, reason="switch")
    if save:
        state.save()
