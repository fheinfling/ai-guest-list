"""One-time migration to Claude seats that the app never reads, stores or copies tokens for.

``run(ctx)`` is idempotent and cheap once done (``tools.claude.compliance == 1``). It is called at
app start, by ``acctsw install`` and when ``cl`` launches. Every step is check-then-act or
delete-only; nothing here ever reads a Claude Keychain item:

1. Each seat keeps the folder it already has. A legacy seat (no ``seat["home"]``) gets its
   existing hashed folder recorded as its home — never renamed: Claude Code names a folder's
   Keychain login after the folder's path, so a rename would sign the seat out.
2. ``claude auth status`` in every seat folder (outside the store lock) decides whether the seat is
   signed in. A folder that is signed out, or signed in to another account, marks the seat
   "sign in again"; the folder and the seat are kept.
3. The app's own token copies are deleted unread: ``acct-switcher`` / ``claude:<email>`` for every
   seat and the ``__factory__:claude`` install backup. The backup manifest records Claude as not
   stored.
4. The stock ``Claude Code-credentials`` login (plain ``claude`` outside the app) used to be kept
   in sync with one seat's login. If ``claude auth status`` on the stock config names a seat whose
   own folder is signed in, the stock item is that duplicate: it is deleted (locally, no revoke)
   and a one-time notice says to run ``claude auth login`` once. A stock login for any other
   account, or for a seat whose folder is signed out, is the user's own and is left alone.
5. Leftover state and folder markers from the token-copying versions are removed, then the
   migration is stamped done.
"""
from __future__ import annotations

import json
import logging

from . import claudeauth, claudehome, claudeseat
from .context import Context
from .util import atomic_write_text, read_text

_LOG = logging.getLogger(__name__)

DONE = 1
STOCK_NOTICE = {
    "title": "plain claude needs one sign-in 🔑",
    "text": "ai guest list no longer copies a seat's login into Claude Code's own. Outside the "
            "app's terminals, run `claude auth login` once.",
}
_MARKERS = (".acctsw-seeded", ".acctsw-unverified", ".acctsw-quarantined")


def done(ctx: Context) -> bool:
    try:
        return ctx.load_state().data["tools"]["claude"].get("compliance") == DONE
    except Exception:
        return False


def _seat_folder(ctx: Context, email: str, seat: dict):
    """The folder this seat already uses: its recorded home, else the legacy hashed folder."""
    clh = ctx.data_dir / "clh"
    if seat.get("home"):
        return clh / seat["home"]
    legacy = claudehome.home_dir(email, clh)
    return legacy if legacy.is_dir() else None


def _stock_config(ctx: Context):
    """The stock config as Claude Code names its login item: an explicitly set CLAUDE_CONFIG_DIR
    is hashed into the item's name, the default ~/.claude is not (status(ctx, None))."""
    from pathlib import Path
    value = ctx.claude_config_value if ctx.claude_config_explicit else None
    return Path(value) if value else None


def run(ctx: Context, *, status=None) -> bool:
    """Migrate once. Returns True if this call did the migration."""
    if done(ctx):
        return False
    status = status or claudeauth.status

    # Subprocesses first, outside the store lock.
    seats = ctx.load_state().accounts("claude")
    folders = {email: _seat_folder(ctx, email, seat) for email, seat in seats.items()}
    answers = {email: (status(ctx, folder) if folder is not None else None)
               for email, folder in folders.items()}
    stock_logged_out = ctx.load_state().data["tools"]["claude"].get("stock_logged_out")
    stock = None if stock_logged_out else status(ctx, _stock_config(ctx))

    with ctx.locked():
        state = ctx.load_state()
        claude = state.data["tools"]["claude"]
        if claude.get("compliance") == DONE:
            return False
        signed_in = set()
        for email, seat in state.accounts("claude").items():
            folder = folders.get(email)
            if folder is not None and not seat.get("home"):
                seat["home"] = folder.name            # record, never rename
            answer = answers.get(email)
            if answer is not None:
                claudeseat.store_auth(seat, answer)
            else:
                seat["signin"] = {"signed_out": True, "expires_at": None}
            if not (seat.get("signin") or {}).get("signed_out"):
                signed_in.add(email.lower())
            seat.pop("warm", None)
            seat.pop("captured_digest", None)
            # 3. The app's own token copy of this seat: delete unread.
            ctx.keychain.delete(ctx.keychain_service, ctx.snapshot_key("claude", email))
            if folder is not None:
                for marker in _MARKERS:
                    try:
                        (folder / marker).unlink()
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        _LOG.warning("claudemigrate: marker not removed (%s)", type(exc).__name__)
        ctx.keychain.delete(ctx.keychain_service, "__factory__:claude")
        _manifest_not_stored(ctx)

        # 4. The stock login, only when it is a duplicate of a signed-in seat.
        if (stock is not None and stock.logged_in and stock.email
                and stock.email.lower() in signed_in):
            stock_item = ctx.cred["claude"]
            ctx.keychain.delete(stock_item.service, stock_item.account)
            claude["pending_notice"] = dict(STOCK_NOTICE)

        # 5. Leftovers of the token-copying versions.
        for key in ("captured_stock_digest", "stock_logged_out", "retired_snapshots"):
            claude.pop(key, None)
        state.settings().pop("keep_warm", None)
        claude["compliance"] = DONE
        state.save()
    return True


def _manifest_not_stored(ctx: Context) -> None:
    path = ctx.backup_dir / "manifest.json"
    try:
        manifest = json.loads(read_text(path))
    except (OSError, ValueError):
        return
    entries = manifest.setdefault("entries", {})
    if entries.get("claude") == {"present": False, "reason": "not stored"}:
        return
    entries["claude"] = {"present": False, "reason": "not stored"}
    atomic_write_text(path, json.dumps(manifest, indent=2), mode=0o600)
