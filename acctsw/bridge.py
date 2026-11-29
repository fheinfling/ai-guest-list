"""Bridge between the WKWebView UI (JS) and the engine.

``handle(ctx, message)`` is a PURE dispatch function (no pyobjc, no I/O beyond the engine) so the
entire UI action surface is unit-testable. The native menubar shell (app/menubar.py) just forwards
WKScriptMessage dicts here and pushes the returned ``state`` back into the web view.
"""
from __future__ import annotations

from .util import email_key

import csv
import hashlib
import logging
from pathlib import Path
import threading
from typing import Any

from . import TOOLS, __version__, build_number
from . import accounts as acct
from . import claudehome as claudehome_mod
from . import engine as engine_mod
from . import identity as identity_mod
from . import install as install_mod
from . import handoff as handoff_mod
from . import keyseats as keyseats_mod
from . import keyprove as keyprove_mod
from . import paths as P
from . import pricing as pricing_mod
from . import providers as providers_mod
from . import claudeusage
from . import seatkind
from . import session as session_mod
from . import usage as usage_mod
from .context import Context
from .errors import AcctswError, CannotIdentify, NoLiveCreds
from .selection import choose
from .switch import sync_back
from .switch import switch as do_switch
from .util import now, iso, parse_iso
from .util import redact_key as _redact_key
from .web_dot import door_for

# Settings the UI may toggle (boolean only) — a whitelist so a stray key can't clobber e.g. theme.
TOGGLE_KEYS = {
    "auto_switch", "restart_app", "supervise_shell",
    "confirm_key_switch", "key_fallback", "crossing_auto", "update_tools",
}

_KEEP_WARM_LOCK = threading.Lock()


def _start_keep_warm(ctx: Context) -> None:
    """Reserve the worker before starting it: overlapping polls never queue more children."""
    if not _KEEP_WARM_LOCK.acquire(blocking=False):
        return

    def worker():
        try:
            claudehome_mod.keep_warm(ctx)
        except Exception as exc:
            logging.getLogger(__name__).warning("Claude keep-warm worker failed (%s)",
                                                type(exc).__name__)
        finally:
            _KEEP_WARM_LOCK.release()

    try:
        threading.Thread(target=worker, name="claude-keep-warm", daemon=True).start()
    except Exception as exc:
        _KEEP_WARM_LOCK.release()
        logging.getLogger(__name__).warning("Claude keep-warm thread failed (%s)",
                                            type(exc).__name__)


_AUTH_REFRESH_LOCK = threading.Lock()
AUTH_REFRESH_S = 900   # how often each Claude seat's `claude auth status` is re-read


def _auth_refresh_due(seat: dict, at) -> bool:
    checked = parse_iso(((seat.get("auth") or {}).get("checked_at")))
    return checked is None or (at - checked).total_seconds() >= AUTH_REFRESH_S


def _start_auth_refresh(ctx: Context) -> None:
    """Re-read sign-in state and plan for Claude seats whose last check is old, in one background
    worker (`claude auth status` is a subprocess; never under the store lock, never on the UI)."""
    if not _AUTH_REFRESH_LOCK.acquire(blocking=False):
        return
    due = [email for email, seat in ctx.load_state().accounts("claude").items()
           if _auth_refresh_due(seat, now())]
    if not due:
        _AUTH_REFRESH_LOCK.release()
        return

    def worker():
        from . import claudeseat
        try:
            for email in due:
                try:
                    claudeseat.refresh_auth_status(ctx, email)
                except Exception as exc:
                    logging.getLogger(__name__).warning("Claude auth refresh failed (%s)",
                                                        type(exc).__name__)
        finally:
            _AUTH_REFRESH_LOCK.release()

    try:
        threading.Thread(target=worker, name="claude-auth-refresh", daemon=True).start()
    except Exception:
        _AUTH_REFRESH_LOCK.release()


KEY_ACTIONS = {"key_add", "key_remove", "key_validate", "key_prove", "models_list", "answer_key_switch",
               "key_terminal", "end_pinned_session"}


def _codex_live_unregistered(ctx: Context, state) -> dict[str, Any] | None:
    """The codex account currently signed in on this Mac (``~/.codex/auth.json``) that ISN'T a seat yet.

    Surfaced so the add-seat view can offer a one-tap "use the login you already have" import — the
    easiest add path, no auth.json paste. None when nothing is live or the live account is already a
    seat. Best-effort + defensive: a broken/unreadable auth.json must never break the whole snapshot."""
    try:
        live = ctx.cred["codex"].get_live()
        if not live:
            return None
        email = ctx.cred["codex"].email_of(live)
        if not email or email in state.accounts("codex"):
            return None
        return {"email": email}
    except Exception:
        return None


def snapshot_state(ctx: Context) -> dict[str, Any]:
    state = ctx.load_state()
    data = acct.status(ctx, state)
    data["moved_note"] = state.data.get("moved_note")
    data["door"] = door_for(data)  # shut/open door icon — same state feeds native glyph + web header
    data["app"] = {"version": __version__, "build": build_number()}  # shown in the settings sheet
    from . import updater
    data["update"] = updater.status(ctx.data_dir)   # None unless a newer release is known
    data["supervision"] = install_mod.supervision_status()
    # the signed-in-but-not-added codex account (if any) → drives the one-tap import affordance
    data["codex_live_unregistered"] = _codex_live_unregistered(ctx, state)
    data["keys"] = list(state.data["keys"].values())  # metadata only; never open Keychain here
    data["running_key_seats"] = [
        seat["id"] for seat in data["keys"]
        if session_mod.active_session(ctx.data_dir, seat["harness"], email=seat["id"]) is not None
    ]
    live = {tool: session_mod.active_sessions(ctx.data_dir, tool) for tool in ("codex", "claude")}
    data["pinned_sessions"] = [
        {**record, "tool": tool}
        for tool, records in live.items()
        for record in records if record.get("pin")
    ]
    # App/engine drift: the wrapper report is cached by the launch bootstrap (a probe is a
    # subprocess, too slow for every snapshot); sessions and the store stamp are cheap reads.
    data["engine_warnings"] = engine_mod.drift_warnings(
        install_mod.wrapper_drift(), session_mod.stale_engines(ctx.data_dir, live),
        ctx.credential_writer_block())
    # A removed key's live pin is still paid, visible and stoppable until its child exits.
    data["running_key_seats"] = list(dict.fromkeys([
        *data["running_key_seats"], *(r["email"] for r in data["pinned_sessions"])]))
    # Read prompts from THIS revision, not a second load via pending(). That helper takes its own
    # flock, and snapshots are also used from already-locked error paths. The launcher/answer path
    # retires dead requests; expired prompts need not remain visible while waiting for its next poll.
    at = now()
    data["pending_key_switches"] = sorted(
        (record for record in state.data.get("handoffs", {}).values()
         if record["status"] == "pending"
         and (parse_iso(record.get("expires_at")) or at) > at),
        key=lambda record: (record["created_at"], record["id"]),
    )
    data["pending_crossings"] = _pending_crossings(state, at)
    data["rev"] = int(state.data.get("rev", 0))  # monotonic; the UI drops a snapshot older than one it applied
    return data


def _pending_crossings(state, at) -> list[dict[str, Any]]:
    """Sessions waiting for a yes to move between a business and a personal seat (seatkind)."""
    out = []
    for tool in TOOLS:
        for r in seatkind.pending(state, tool, at):
            a, b = state.get_seat(tool, r["from"]) or {}, state.get_seat(tool, r["to"]) or {}
            out.append({**r, "tool": tool,
                        "from_name": a.get("name") or r["from"], "to_name": b.get("name") or r["to"],
                        "from_kind": seatkind.kind(a), "to_kind": seatkind.kind(b)})
    return out


class _KeyRequestError(AcctswError):
    """Only our own, credential-free messages may cross the key action boundary."""


def _key_text(message: dict, field: str) -> str:
    value = message.get(field)
    if not isinstance(value, str) or not value.strip():
        raise _KeyRequestError(f"a {field} is required")
    return value


def _key_provider(message: dict):
    id = _key_text(message, "provider")
    if id not in providers_mod.PROVIDERS:
        raise _KeyRequestError("unknown key provider")
    try:
        return providers_mod.get_provider(id, region=message.get("region"),
                                          base_url=message.get("base_url"))
    except (ValueError, TypeError):
        raise _KeyRequestError("check the provider's region or custom base_url") from None


def key_action(ctx: Context, message: dict) -> dict[str, Any]:
    """Shared bridge/CLI key operations, without UI status probes.

    CRUD owns its locks. In particular, never wrap add() or fetch_catalog() in the state flock:
    a provider can take twenty seconds to answer while the launcher needs to save its heartbeat.
    Raw exceptions are deliberately not forwarded: HTTP headers and Keychain errors can contain
    the secret. Expected input errors below use only fixed field names and our own prose.
    """
    action = message.get("action")
    secret = message.get("secret")
    secret = secret if isinstance(secret, str) else ""
    try:
        if action in ("key_add", "models_list"):
            provider = _key_provider(message)
            secret = _key_text(message, "secret")
            if len(secret) <= 4:
                raise _KeyRequestError("an api key must contain more than four characters")
            allow = message.get("allow_unverified", False)
            if type(allow) is not bool:
                raise _KeyRequestError("allow_unverified must be a boolean acknowledgement")
            if provider.wire_api == "chat":
                raise _KeyRequestError("this provider needs the Responses API for a codex key seat")
            if provider.wire_api == "responses" and provider.responses_support != "verified" and not allow:
                raise _KeyRequestError("Responses support is unverified; set allow_unverified to acknowledge it")
            keyseats_mod.harness_for(provider, allow_unverified=allow)

            if action == "key_add":
                seat = keyseats_mod.add(ctx, provider, secret, label=_key_text(message, "label"),
                                        model=_key_text(message, "model"), get=pricing_mod._default_get,
                                        allow_unverified=allow)
                result = {"ok": True, "added": seat["id"], "seat": seat}
            else:
                # Pricing scrubs decoded fields before caching; raw JSON may escape key bytes.
                catalog = pricing_mod.fetch_catalog(provider, secret, get=pricing_mod._default_get,
                                                     cache_path=ctx.data_dir / "pricing.json")
                models = []
                for model in pricing_mod.sort_models(catalog.models):
                    item = {"id": model.id, "display_name": model.display_name,
                            "context_window": model.context_window}
                    # _price preserves Decimal strings, unknown dimensions, units and fetch age.
                    # Unpriced models omit price entirely; discovery never manufactures a rate.
                    if any(model.rate(name) is not None for name in pricing_mod.RATE_NAMES):
                        item["price"] = handoff_mod._price(model, catalog.checked_at)
                    models.append(item)
                result = {"ok": catalog.source != "unavailable", "models": models,
                          "sort_key": pricing_mod.model_sort_key(catalog.models),
                          "source": catalog.source,
                          "fetched_at": iso(catalog.fetched_at) if catalog.fetched_at else None,
                          "potentially_stale": catalog.potentially_stale}
                if catalog.error:
                    result["error"] = ("no models returned; check this key and endpoint"
                                       if catalog.error == "no_models" else
                                       "couldn't refresh the provider's model catalog")
        elif action == "key_terminal":
            seat = keyseats_mod.get(ctx, _key_text(message, "id"))
            if seat is None:
                raise _KeyRequestError("that key seat is no longer on the list")
            # Only the named-seat enable-and-continue button sends this explicit opt-in.
            # Persist the same master setting; the launcher still rechecks it before spending.
            if message.get("enable_paid") is True:
                with ctx.locked():
                    state = ctx.load_state()
                    state.set_setting("key_fallback", True)
                    state.save()
            if not ctx.load_state().settings()["key_fallback"]:
                return {"ok": False, "error": "paid use is off — turn on 'allow paid key use' to continue",
                        "code": "paid_use_disabled"}
            # The native shell opens only this wrapper command. Consent and prices belong to
            # the launcher; opening a terminal is not approval to start its paid child.
            result = {"ok": True, "key_terminal": seat["id"]}
        elif action == "end_pinned_session":
            accepted = session_mod.request_end(ctx, _key_text(message, "tool"),
                                               _key_text(message, "pin"))
            result = {"ok": accepted}
            if not accepted:
                result["error"] = "that pinned session has already ended"
        elif action == "key_remove":
            result = {"ok": True, "removed": keyseats_mod.remove(ctx, _key_text(message, "id"))}
        elif action == "key_prove":
            proof = keyprove_mod.prove(ctx, _key_text(message, "id"))
            result = {"ok": proof["outcome"] == "proven", "proof": proof}
            if not result["ok"]:
                result["error"] = keyprove_mod.describe(proof)
        elif action == "key_validate":
            id = _key_text(message, "id")
            with ctx.locked():
                state = ctx.load_state()
                seat = state.data["keys"].get(id)
                if seat is None:
                    raise _KeyRequestError("that key seat is no longer on the list")
                secret = ctx.keychain.get(ctx.keychain_service, ctx.snapshot_key("key", id))
            if not secret:
                raise _KeyRequestError("couldn't read that key from Keychain")
            validation = keyseats_mod.validate(ctx, _key_provider(seat), secret,
                                               get=pricing_mod._default_get)
            with ctx.locked():
                state = ctx.load_state()
                current_secret = ctx.keychain.get(ctx.keychain_service, ctx.snapshot_key("key", id))
                if state.data["keys"].get(id) != seat or current_secret != secret:
                    raise _KeyRequestError("that key seat changed while checking it; please try again")
                state.data["keys"][id]["last_validation"] = validation
                state.save()
            result = {"ok": True, "validation": validation}
        elif action == "answer_key_switch":
            approved = message.get("approved")
            if type(approved) is not bool:
                raise _KeyRequestError("approved must be a boolean")
            accepted = handoff_mod.answer(ctx, _key_text(message, "id"), approved)
            result = {"ok": accepted, "answered": accepted}
            if not accepted:
                result["error"] = "that confirmation is no longer pending"
        else:
            raise _KeyRequestError("unknown key action")
    except _KeyRequestError as exc:
        result = {"ok": False, "error": str(exc)}
    except Exception:
        result = {"ok": False, "error": "couldn't complete that key request; please try again"}
    return _redact_key(result, secret)


def _stored_usage_is_fresh_and_healthy(seat: dict | None) -> bool:
    """Whether a just-refreshed parked seat is safe to receive an automatic handoff.

    A successful endpoint status alone is insufficient: an older response can have been superseded,
    and a provider can return an OK envelope that still says the account is out.  Require fresh,
    non-stale numeric windows below the actual hard limit and no authoritative out marker.
    """
    usage = (seat or {}).get("usage") or {}
    fetched_at = parse_iso(usage.get("fetched_at"))
    if (usage.get("ok") is not True or usage.get("error") or usage.get("stale")
            or fetched_at is None
            or (now() - fetched_at).total_seconds() > usage_mod.MAX_TRUSTED_AGE_S
            or usage_mod.snapshot_says_out(usage)):
        return False
    windows = usage.get("windows") or {}
    pcts = [w.get("used_pct") for w in windows.values()
            if isinstance(w, dict) and isinstance(w.get("used_pct"), (int, float))]
    return bool(pcts) and all(pct < usage_mod.LIMIT_PCT for pct in pcts)


def _blob_digest(blob: str | None) -> str | None:
    return hashlib.sha256(blob.encode("utf-8")).hexdigest() if blob else None


def _auto_switch_after_usage(ctx: Context, summary: dict[str, Any], *,
                             excluded_by_tool: dict[str, set[str]] | None = None) -> dict[str, Any] | None:
    """Make one app-owned, same-tool handoff after a confirmed active-seat limit.

    A supervised launcher owns an in-progress terminal session, so the menubar merely leaves its
    usage rest in state for that launcher to observe.  With no session, this revalidates a distinct
    candidate against a fresh provider response outside the state flock, then checks every decision
    input again under the flock immediately before the existing safe switch primitive runs.
    """
    def saved_blob(tool, email):
        if tool == "claude":
            from . import claudehome
            return claudehome.load(ctx, email, strict=True)
        return ctx.snapshot_get(tool, email, strict=True)

    excluded_by_tool = excluded_by_tool or {}
    for tool, tool_summary in summary.items():
        if not isinstance(tool_summary, dict):
            continue
        with ctx.locked():
            state = ctx.load_state()
            active = state.active(tool)
            active_seat = state.get_seat(tool, active) if active else None
            active_ok = active and tool_summary.get(active) == "ok"
            active_until = parse_iso((active_seat or {}).get("limited_until"))
            active_limited = (active_seat and active_seat.get("limit_source") in ("usage", "hard")
                              and active_until is not None and active_until > now())
            if (not state.settings().get("auto_switch", True) or not active_ok
                    or not active_limited or session_mod.active_session(ctx.data_dir, tool) is not None):
                continue
            excluded = excluded_by_tool.setdefault(tool, {active})
            # `choose` intentionally has a simple deterministic ordering.  Walk that ordering for
            # this one handoff: a same-person alias or an endpoint-backoff seat must not hide a
            # later, independent healthy seat.
            candidate = None
            while True:
                selection = choose(state, tool, exclude=excluded)
                proposed = selection.email if selection.available else None
                if not proposed:
                    break
                proposed_seat = state.get_seat(tool, proposed)
                if (proposed_seat and active_seat.get("account_id")
                        and proposed_seat.get("account_id") == active_seat["account_id"]):
                    excluded.add(proposed)
                    continue
                proposed_usage = (proposed_seat or {}).get("usage") or {}
                if proposed_usage.get("error") and not usage_mod._due(
                        proposed_usage, now(), usage_mod.USAGE_MIN_REFRESH_SECONDS, active=False):
                    excluded.add(proposed)
                    continue
                candidate = proposed
                break
            candidate_seat = state.get_seat(tool, candidate) if candidate else None
            if not candidate or candidate_seat is None:
                continue
            # A known equal fingerprint means one person/subscription quota.  Claude currently has
            # no such fingerprint, so unknown identities remain eligible rather than disabling every
            # Claude handoff.
            if (active_seat.get("account_id") and candidate_seat.get("account_id")
                    and active_seat["account_id"] == candidate_seat["account_id"]):
                continue
            candidate_added_at = candidate_seat.get("added_at")
            active_attempt = ((active_seat.get("usage") or {}).get("last_attempted_at"))

        # Keychain access is a subprocess on macOS.  Pin both snapshots with no state flock held;
        # the receipt revision below makes a state writer invalidate this decision before commit.
        try:
            outgoing_blob = saved_blob(tool, active) if tool == "claude" else ctx.cred[tool].get_live(strict=True)
            outgoing_digest = _blob_digest(outgoing_blob)
            active_snapshot_digest = _blob_digest(saved_blob(tool, active))
            candidate_digest_before = _blob_digest(saved_blob(tool, candidate))
        except usage_mod.UNREADABLE:
            continue  # unknown credentials cannot authorize a handoff
        if not outgoing_digest or not candidate_digest_before:
            continue
        if (active_seat.get("usage") or {}).get("credential_digest") != outgoing_digest:
            continue
        if tool == "codex" and ctx.cred[tool].email_of(outgoing_blob) != active:
            continue
        if tool == "claude" and outgoing_digest != active_snapshot_digest:
            continue

        # `refresh_live` has its own stale-result guards and does no network work under the lock.
        # For Claude, refresh_live returns "cached" (no network call); accept it as healthy.
        candidate_summary = usage_mod.refresh_live(ctx, tool, only=candidate, force=True)
        _ok_statuses = {"ok", "cached"} if tool == "claude" else {"ok"}
        if candidate_summary.get(tool, {}).get(candidate) not in _ok_statuses:
            excluded_by_tool.setdefault(tool, {active}).add(candidate)
            return _auto_switch_after_usage(ctx, summary, excluded_by_tool=excluded_by_tool)

        try:
            candidate_digest_after = _blob_digest(saved_blob(tool, candidate))
            if tool == "claude":
                from . import claudehome
                claudehome.prepare(ctx, candidate)
        except usage_mod.UNREADABLE:
            continue
        receipt_state = ctx.load_state()
        receipt_rev = receipt_state.data.get("rev")
        if candidate_digest_after is None or candidate_digest_after != candidate_digest_before:
            excluded_by_tool.setdefault(tool, {active}).add(candidate)
            return _auto_switch_after_usage(ctx, summary, excluded_by_tool=excluded_by_tool)

        # Claude's identity query may block; resolve before taking the handoff lock.  `do_switch`
        # verifies this exact blob again before it writes, so a login racing this probe is harmless.
        try:
            if tool == "claude":
                from . import claudesync
                live_identity = claudesync.cached_identity(ctx, email=active)
            else:
                live_identity = None
            outgoing_after = saved_blob(tool, active) if tool == "claude" else ctx.cred[tool].get_live(strict=True)
            candidate_after = saved_blob(tool, candidate)
        except usage_mod.UNREADABLE:
            continue
        outgoing_unchanged = _blob_digest(outgoing_after) == outgoing_digest
        candidate_unchanged = _blob_digest(candidate_after) == candidate_digest_before
        with ctx.locked():
            state = ctx.load_state()
            current_active = state.active(tool)
            current_active_seat = state.get_seat(tool, current_active) if current_active else None
            current_candidate = state.get_seat(tool, candidate)
            current_selection = choose(state, tool, exclude=excluded)
            current_until = parse_iso((current_active_seat or {}).get("limited_until"))
            still_limited = (current_active_seat
                             and current_active_seat.get("limit_source") in ("usage", "hard")
                             and current_until is not None and current_until > now())
            active_receipt_matches = ((current_active_seat or {}).get("usage") or {}).get(
                "last_attempted_at"
            ) == active_attempt
            distinct = not (current_active_seat and current_candidate
                            and current_active_seat.get("account_id")
                            and current_candidate.get("account_id")
                            and current_active_seat["account_id"] == current_candidate["account_id"])
            # Claude usage comes from local recordings; there is no network fetch to confirm
            # fresh windows or authenticate the credential, so skip those checks for Claude.
            if tool == "claude":
                candidate_healthy = True
                stored_cred_ok = True
            else:
                candidate_healthy = _stored_usage_is_fresh_and_healthy(current_candidate)
                stored_cred_ok = ((current_candidate.get("usage") or {}).get("credential_digest")
                                  == candidate_digest_before)
            if (not state.settings().get("auto_switch", True) or current_active != active
                    or state.data.get("rev") != receipt_rev
                    or session_mod.active_session(ctx.data_dir, tool) is not None
                    or not still_limited or not active_receipt_matches or current_candidate is None
                    or current_candidate.get("added_at") != candidate_added_at
                    or not outgoing_unchanged or not candidate_unchanged
                    or not stored_cred_ok
                    or not distinct or not current_selection.available
                    or current_selection.email != candidate
                    or not candidate_healthy):
                continue
            if tool == "codex" and ctx.cred[tool].email_of(outgoing_after) != active:
                continue
            if tool == "claude" and (live_identity is None or live_identity.blob != outgoing_after
                                      or email_key(live_identity.email or "") != email_key(active)):
                continue
            # A business/personal crossing choose() let through was approved; this switch spends
            # a "once" approval in the same write, exactly as the launcher's hops do.
            if not seatkind.consume(state, tool, active, candidate, now()):
                continue
            try:
                do_switch(ctx, state, tool, candidate, sync=(tool != "claude"),
                          live_identity=live_identity)
                state.save()
            except (AcctswError, OSError) as exc:
                return {"status": "failed", "tool": tool, "from": active, "to": candidate,
                        "reason": "usage_limit", "error": str(exc)}
            return {"status": "switched", "tool": tool, "from": active, "to": candidate,
                    "reason": "usage_limit"}
    return None


# Engine commands for every browser sign-in entry point. Official argv lives in authflows.
LOGIN_SUBCMD = {tool: ["signin", tool] for tool in TOOLS}


def _take_signin_notices(ctx: Context) -> list[dict[str, str]]:
    """Sign-in notices this poll raised, each once ever (marks persist in state). With
    notifications off they are still consumed, so turning them on later doesn't replay old news."""
    if not acct.take_signin_notices(ctx.load_state())[1]:
        return []   # the common case: nothing new, so no flock and no state write
    with ctx.locked():
        state = ctx.load_state()
        notices, changed = acct.take_signin_notices(state)
        if changed:
            state.save()
    return notices if state.settings().get("notify", True) else []


def handle(ctx: Context, message: dict) -> dict[str, Any]:
    action = (message or {}).get("action")
    try:
        if action == "usage_export":
            try:
                from . import tokenlog  # keep sqlite3 optional at app launch
                path = tokenlog.export_csv(ctx, message.get("directory") or Path.home() / "Downloads")
                with path.open(encoding="utf-8", newline="") as stream:
                    rows = sum(1 for _ in csv.reader(stream)) - 1
                return {"ok": True, "usage_export": {"path": str(path), "rows": rows}}
            except Exception:
                return {"ok": False, "usage_export_error": "Could not export usage"}

        if action == "usage_history":
            try:
                from . import tokenlog  # needs sqlite3: a failed import is a view error, not a crash
                tokenlog.refresh(ctx, budget_s=3.0)
                return {"ok": True, "usage_history": tokenlog.history(ctx)}
            except Exception:
                return {"ok": False, "usage_history_error": "Could not read usage history"}

        if action in KEY_ACTIONS:
            result = key_action(ctx, message)
            # The UI correlates asynchronous replies by these two fields: which action came back,
            # and which seat/request it was about. Without them every correlation branch in
            # app.mjs silently no-ops — a spinner that never clears, a toast that never fires.
            # They are stamped here, once, rather than in each handler, so a new key action
            # cannot forget them. setdefault lets a handler name a different target if it must.
            result.setdefault("key_action", action)
            target = message.get("id")
            if isinstance(target, str) and target:
                result.setdefault("key_target_id", target)
            try:
                result["state"] = snapshot_state(ctx)
            except Exception:
                # No invented revision or partial snapshot when the store cannot be read. The
                # envelope still returns, and the UI can retain its last successfully read state.
                result.update(ok=False, state=None, error="couldn't refresh status after that key request")
            secret = message.get("secret")
            return _redact_key(result, secret if isinstance(secret, str) else "")

        if action == "update_check":
            # Network, off the main thread like usage. Installing is native (it quits the app).
            from . import updater
            result = updater.check(ctx.data_dir, force=bool(message.get("force")))
            return {"ok": True, "update_check": result, "state": snapshot_state(ctx)}

        if action == "claude_sync":
            from . import claudesync
            claudesync.converge(ctx)
            return {"ok": True}

        if action in ("ready", "status", "dot"):
            return {"ok": True, "state": snapshot_state(ctx)}

        if action == "toggle":
            key = str(message["key"])
            if key not in TOGGLE_KEYS:
                return {"ok": False, "error": f"not a toggle: {key}"}
            val = bool(message["value"])
            with ctx.locked():
                state = ctx.load_state()
                previous = bool(state.settings().get(key, True))
                if key == "supervise_shell":
                    try:
                        if val:
                            # The popover's repair affordance uses this same toggle. Restore missing
                            # wrappers too, while keeping the required rc operation explicit below.
                            install_mod.ensure_launchers(wire_rc=False)
                            install_mod.ensure_shell_setup()
                        else:
                            install_mod.remove_shell_setup()
                    except Exception as exc:
                        direction = "on" if val else "off"
                        detail = str(exc).strip() or exc.__class__.__name__
                        result = {
                            "ok": False,
                            "error": f"couldn't turn terminal supervision {direction}: {detail}",
                        }
                        try:
                            result["state"] = snapshot_state(ctx)
                        except Exception as status_exc:
                            status_detail = str(status_exc).strip() or status_exc.__class__.__name__
                            result["error"] += f"; couldn't refresh status: {status_detail}"
                        return result
                state.set_setting(key, val)
                try:
                    state.save()
                except Exception as exc:
                    rollback_error = ""
                    if key == "supervise_shell":
                        # The state write failed after the rc edit. Restore the shell to the persisted
                        # setting so the two user-facing sources of truth cannot silently disagree.
                        try:
                            if previous:
                                install_mod.ensure_shell_setup()
                            else:
                                install_mod.remove_shell_setup()
                        except Exception as rollback_exc:
                            rollback_detail = str(rollback_exc).strip() or rollback_exc.__class__.__name__
                            rollback_error = f"; shell rollback also failed: {rollback_detail}"
                    detail = str(exc).strip() or exc.__class__.__name__
                    result = {
                        "ok": False,
                        "error": f"couldn't save that setting: {detail}{rollback_error}",
                    }
                    try:
                        result["state"] = snapshot_state(ctx)
                    except Exception as status_exc:
                        status_detail = str(status_exc).strip() or status_exc.__class__.__name__
                        result["error"] += f"; couldn't refresh status: {status_detail}"
                    return result
            result = {"ok": True, "state": snapshot_state(ctx)}
            if key == "supervise_shell":
                result["message"] = f"terminal supervision is {'on' if val else 'off'}"
            return result

        if action == "adopt_engine":
            # The user's explicit consent to replace a foreign/stale `acctsw` wrapper (kept as
            # acctsw.bak) with this app's engine. Never done implicitly: it may be a dev checkout.
            try:
                install_mod.ensure_launchers(wire_rc=False, adopt=True)
            except Exception as exc:
                detail = str(exc).strip() or exc.__class__.__name__
                return {"ok": False, "error": f"couldn't update the terminal engine: {detail}",
                        "state": snapshot_state(ctx)}
            return {"ok": True, "state": snapshot_state(ctx)}

        if action == "set_theme":
            val = message.get("value")
            if val not in ("light", "dark"):
                return {"ok": False, "error": f"bad theme: {val}"}
            with ctx.locked():
                state = ctx.load_state()
                state.set_setting("theme", val)
                state.save()
            return {"ok": True, "state": snapshot_state(ctx)}

        if action in ("approve_crossing", "deny_crossing"):
            tool, a, b = message["tool"], message["from"], message["to"]
            if tool not in TOOLS or not isinstance(a, str) or not isinstance(b, str) or a == b:
                return {"ok": False, "error": "bad crossing request"}
            scope = message.get("scope", "once")
            if action == "approve_crossing" and scope not in seatkind.SCOPES:
                return {"ok": False, "error": f"bad crossing scope: {scope}"}
            with ctx.locked():
                state = ctx.load_state()
                # Only the destination must still exist. A session whose seat was removed asks to
                # move on; refusing because "from" is gone left a question nobody could answer.
                # "not now" just closes the question, so it always works.
                if action == "approve_crossing" and b not in state.accounts(tool):
                    return {"ok": False, "error": "that seat is no longer on the list",
                            "state": snapshot_state(ctx)}
                if action == "approve_crossing":
                    seatkind.approve(state, tool, a, b, scope)
                else:
                    seatkind.deny(state, tool, a, b)
                state.save()
            return {"ok": True, "state": snapshot_state(ctx)}

        if action == "switch":
            tool = message["tool"]
            if tool == "claude":
                from . import claudehome
                claudehome.prepare(ctx, message["email"])
            with ctx.locked():
                state = ctx.load_state()
                do_switch(ctx, state, tool, message["email"], manual=True,
                          confirmed_crossing=message.get("confirmed_crossing") is True,
                          live_identity=None)
                state.save()
            return {"ok": True, "celebrate": True, "state": snapshot_state(ctx)}

        if action == "rename":
            correlation = {"rename_request_id": message.get("rename_request_id")}
            try:
                tool, email, name = message["tool"], message["email"], message["name"]
                if not isinstance(email, str):
                    raise AcctswError("Email must be text.")
                with ctx.locked():
                    state = ctx.load_state()
                    acct.rename(ctx, state, tool, email, name)
                return {"ok": True, **correlation, "state": snapshot_state(ctx)}
            except AcctswError as exc:
                return {"ok": False, **correlation, "error": str(exc)}
            except KeyError as exc:
                return {"ok": False, **correlation, "error": f"missing field: {exc}"}

        if action == "remove":
            with ctx.locked():
                state = ctx.load_state()
                acct.remove(ctx, state, message["tool"], message["email"])
            return {"ok": True, "state": snapshot_state(ctx)}

        if action == "usage":
            scope = message.get("scope", "all")
            if scope not in ("active", "all"):
                return {"ok": False, "error": f"bad usage scope: {scope}"}
            # Claude profile lookup is needed only when live Keychain bytes differ from the active
            # snapshot.  Normal 30-second card refreshes avoid that potentially 10s request.
            # All credential/identity probes happen before the flock.
            if message.get("tool") in (None, "claude"):
                from . import claudesync
                claudesync.converge(ctx)
            before = ctx.load_state()
            requested_tool = message.get("tool")
            want_codex = requested_tool in (None, "codex")
            want_claude = requested_tool in (None, "claude")
            codex_session_sig = (session_mod.session_mtime_ns(ctx.data_dir, "codex")
                                  if want_codex else 0)
            codex_session_live = (session_mod.active_session(ctx.data_dir, "codex")
                                   if want_codex else None)
            unreadable = set()
            if want_claude and before.accounts("claude"):
                active_claude = before.active("claude")
                try:
                    # Probe the stock Keychain item to detect locked/unreadable credentials.
                    # Unreadable seats are excluded from refresh_live so a locked item doesn't
                    # block other accounts or Codex handoff.
                    ctx.cred["claude"].get_live(strict=True)
                except usage_mod.UNREADABLE:
                    if active_claude:
                        unreadable.add(("claude", active_claude))
                claude_ua = usage_mod.claude_user_agent(ctx.claude_bin)
            else:
                active_claude = None
                claude_ua = P.CLAUDE_USER_AGENT_FALLBACK
            with ctx.locked():
                state = ctx.load_state()
                # A supervised Codex session owns its per-account home and rotates tokens there.
                # Copying the shared mirror over it from an observer poll could restore stale bytes.
                # Recheck the cheap heartbeat signature under the lock.  If a launcher started after
                # our slow PID check, leave its private home alone and let the next poll reconcile.
                if (want_codex and codex_session_live is None
                        and session_mod.session_mtime_ns(ctx.data_dir, "codex") == codex_session_sig):
                    try:
                        acct.reconcile_codex(ctx, state)
                    except usage_mod.UNREADABLE:
                        if state.active("codex"):
                            unreadable.add(("codex", state.active("codex")))
            summary = usage_mod.refresh_live(
                ctx, requested_tool, only=message.get("only"),
                active_only=(scope == "active"), force=bool(message.get("force", False)),
                user_agent=claude_ua, unreadable=unreadable,
            )
            if want_claude:
                _start_keep_warm(ctx)
                _start_auth_refresh(ctx)
                # Collect local status-line recordings and store them into state so the UI
                # reflects the most recent live readings without network calls.
                try:
                    readings = claudeusage.collect(ctx)
                    if readings:
                        with ctx.locked():
                            state = ctx.load_state()
                            changed = False
                            for email in list(state.accounts("claude")):
                                try:
                                    seat_id = ctx.claude_home(email).name
                                except Exception:
                                    continue
                                u = readings.get(seat_id)
                                if u is not None:
                                    usage_mod.store_fetch(state, "claude", email, u)
                                    changed = True
                            if changed:
                                state.save()
                except Exception:
                    pass
                # GC old recordings approximately once every 10 ticks.
                import random as _random
                if _random.random() < 0.1:
                    try:
                        claudeusage.gc(ctx)
                    except Exception:
                        pass
                    try:
                        from . import claudeseat
                        with ctx.locked():
                            st = ctx.load_state()
                            if claudeseat.gc_retired(ctx, st):
                                st.save()
                    except Exception:
                        pass
            handoff = _auto_switch_after_usage(ctx, summary)
            return {"ok": True, "refresh": summary, "auto_switch": handoff,
                    "signin_notices": _take_signin_notices(ctx), "state": snapshot_state(ctx)}

        if action == "paste":
            # Codex no-browser path only: install a pasted auth.json, then register it as a seat.
            # (Claude has no paste path AND no no-browser add path at all — a `claude setup-token` is
            # an env-var inference credential that 403s on the OAuth endpoints and doesn't write the
            # Keychain login this app snapshots. Claude seats are added via browser sign-in only.)
            tool = message["tool"]
            # Reject Claude explicitly before the lock: sync_back would otherwise need its slow
            # profile request, and the paste action has no supported Claude credential format.
            if tool != "codex":
                return {"ok": False, "error": "pasting credentials is codex-only"}
            blob = message["blob"]
            # VALIDATE BEFORE WRITING: never overwrite the canonical auth.json with an unparseable
            # paste — that would break stock `codex` (violates "stock keeps working").
            email = ctx.cred[tool].email_of(blob)
            if not email:
                return {"ok": False, "error": "that doesn't look like a valid auth.json"}
            with ctx.locked():
                state = ctx.load_state()
                if message.get("name") is not None:
                    acct.validated_name(state, tool, email, message["name"])
                sync_back(ctx, state, tool)         # preserve the outgoing seat's rotated token
                ctx.set_live(tool, blob)
                seat = acct.add(ctx, state, tool, name=message.get("name"), email=email)
            return {"ok": True, "celebrate": True, "added": seat["email"],
                    "state": snapshot_state(ctx)}

        if action == "import_current":
            # One-tap "use the login you already have": register the codex account currently signed in
            # on this Mac (~/.codex/auth.json) as a seat, with NO paste and NO browser dance. acct.add
            # snapshots the live creds directly (it does NOT overwrite them), so — unlike `paste` — there
            # is nothing to sync-back: the live account IS the one being added. Codex-only (Claude's live
            # creds carry no derivable email; it has no no-browser add path).
            tool = message["tool"]
            if tool != "codex":
                return {"ok": False, "error": "importing the current login is codex-only"}
            # Read the live creds, derive the email, and snapshot — all under ONE lock, passing the
            # exact blob to acct.add. That closes the TOCTOU where acct.add's own second get_live()
            # could read a DIFFERENT account (an out-of-band `codex login` mid-flow) than the email
            # was derived from, storing account C's creds under account A's label.
            with ctx.locked():
                live = ctx.cred[tool].get_live()
                if not live:
                    return {"ok": False, "error": "you're not signed in to codex on this Mac yet"}
                email = ctx.cred[tool].email_of(live)
                if not email:
                    return {"ok": False, "error": "couldn't read the codex account you're signed into"}
                state = ctx.load_state()
                if email in state.accounts(tool):
                    return {"ok": False, "error": f"{email} is already on the list"}
                seat = acct.add(ctx, state, tool, name=message.get("name"), email=email, blob=live)
            return {"ok": True, "celebrate": True, "added": seat["email"],
                    "state": snapshot_state(ctx)}

        if action == "snapshot":
            # called after the user completed the official login in Terminal
            tool = message["tool"]
            email = message.get("email")
            live = None
            if tool == "claude":
                # Resolve the token owner before the flock and pass the exact bytes into add(),
                # closing both the HTTP lock stall and a login TOCTOU.
                resolved = identity_mod.claude_live_identity(ctx)
                if not resolved.blob:
                    raise NoLiveCreds(
                        "no live claude credentials — run `acctsw signin claude`"
                    )
                if not resolved.email:
                    raise CannotIdentify("could not determine the account email for claude")
                live, email = resolved.blob, resolved.email
            with ctx.locked():
                state = ctx.load_state()
                seat = acct.add(ctx, state, tool, name=message.get("name"),
                                email=email, blob=live)
            return {"ok": True, "celebrate": True, "added": seat["email"],
                    "state": snapshot_state(ctx)}

        return {"ok": False, "error": f"unknown action: {action}"}
    except AcctswError as e:
        return {"ok": False, "error": str(e)}
    except KeyError as e:
        return {"ok": False, "error": f"missing field: {e}"}
