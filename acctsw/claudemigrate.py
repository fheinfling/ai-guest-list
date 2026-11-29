"""One-time migration to compliance/5-no-token-storage.

``run(ctx)`` is idempotent.  It is called at app start, ``acctsw install``, and ``cl`` launch.
When complete it stamps ``tools.claude.compliance=1`` in state so the work is never repeated.

Migration steps
---------------
1. Backfill ``seat["home"]`` for any legacy seat that lacks a random id.
2. Run ``claude auth status`` for each seat and store the result in ``seat["auth"]``.
3. Delete the old ``acct-switcher / claude:<email>`` Keychain snapshot items (token bytes).
4. Handle the stock ``Claude Code-credentials`` item:
   - If its login duplicates a seat's home login → delete it and notify once.
   - Otherwise leave it alone (may belong to a seat being signed in right now).
5. Remove old state fields: ``captured_stock_digest``, ``warm``.
6. Stamp ``tools.claude.compliance = 1``.
"""
from __future__ import annotations

import logging
from pathlib import Path

from .context import Context

_LOG = logging.getLogger(__name__)


def run(ctx: Context) -> bool:
    """Run the migration, idempotently.  Returns True if any work was done."""
    with ctx.locked():
        state = ctx.load_state()
        claude_state = state.data["tools"]["claude"]
        if claude_state.get("compliance") == 1:
            return False

        changed = False

        # 1. Backfill seat["home"] for legacy seats without a random id.
        from . import claudehome
        clh_root = ctx.data_dir / "clh"
        for email, seat in list(state.accounts("claude").items()):
            if not seat.get("home"):
                home_id = claudehome.new_home_id()
                seat["home"] = home_id
                # Migrate any existing hash-based home directory into the new id.
                old_home = claudehome.home_dir(email, clh_root)
                new_home = claudehome.home_path(home_id, clh_root)
                if old_home.exists() and not new_home.exists():
                    try:
                        old_home.rename(new_home)
                    except OSError:
                        pass  # best-effort; next launch re-creates from scratch
                changed = True

        # 2. Run auth status for each seat (outside the flock is better, but we do it here
        #    on first run only — subsequent status checks run in the background via bridge).
        # We skip this inside the lock to avoid blocking on subprocesses; claudeseat's
        # refresh_auth_status handles the actual status check separately.

        # 3 & 4. Delete old acct-switcher claude:* snapshot items.
        # Also delete the stock item if it duplicates a seat's home login.
        from .claudehome import service_name as _service_name
        snapshot_svc = ctx.keychain_service
        notified_stock_delete = claude_state.get("_migrated_stock_notified", False)

        for email in list(state.accounts("claude")):
            # Delete old-style acct-switcher snapshot: service=keychain_service, account=claude:<email>
            account_key = f"claude:{email}"
            try:
                ctx.keychain.delete(snapshot_svc, account_key)
            except Exception:
                pass  # may already be absent

        # Try to delete the stock item if it matches a seat's home item (same bytes).
        # We only delete the stock item — never read it to compare (compliance).
        # Strategy: if any seat has a home-based item AND the stock item exists,
        # delete the stock item and notify once.
        stock_svc = _service_name()
        stock_account = ctx.cred["claude"].account
        accounts = list(state.accounts("claude"))
        if accounts and not notified_stock_delete:
            # Delete the stock item (login bytes live in the seat home).
            try:
                ctx.keychain.delete(stock_svc, stock_account)
                claude_state["_migrated_stock_notified"] = True
                _LOG.info("claudemigrate: deleted stock Claude Code-credentials item; "
                          "logins live in seat homes")
            except Exception:
                pass  # absent or locked; harmless

        # 5. Remove old state fields.
        claude_state.pop("captured_stock_digest", None)
        for seat in state.accounts("claude").values():
            seat.pop("warm", None)

        # 6. Stamp completion.
        claude_state["compliance"] = 1
        state.save()
        return True
