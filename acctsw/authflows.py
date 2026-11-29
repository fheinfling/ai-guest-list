"""Official foreground sign-in in disposable homes; protect seats from stock logout revocation."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile

from . import accounts, claudehome, identity
from .context import Context
from .credlocations import CodexCredLocation, codex_jwt_email
from .errors import AcctswError, CannotIdentify, NoLiveCreds
from .procenv import harden_env
from .switch import switch, sync_back
from .util import email_key

OFFICIAL_LOGIN = {"codex": ["login"], "claude": ["auth", "login"]}


def signin(ctx: Context, tool: str, *, seat: str | None = None, name: str | None = None, args=()) -> int:
    """Capture only an identified login. Like add/reconcile, a successful sign-in selects its owner.

    Claude sign-in is routed to ``claudeseat.signin`` which uses an isolated random home and
    identifies the account via ``claude auth status`` (no OAuth profile endpoint call).

    Codex: no stock login is used as staging, and cleanup is strictly local: NEVER invoke logout.
    The child owns the foreground TTY; the store lock covers filing, never login or profile HTTP.
    """
    if tool == "claude":
        from . import claudeseat
        return claudeseat.signin(ctx, seat=seat, name=name, args=args)

    if name is not None:
        # Fail before the browser opens: a name no seat can have would otherwise be found only
        # after the user has finished signing in.
        name = accounts.normalized_name(name)
    home = None
    primary = None
    try:
        ctx.ensure_dirs()
        home = Path(tempfile.mkdtemp(prefix="signin-", dir=ctx.data_dir.absolute()))
        env = harden_env()
        for key in ("CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
                    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
            env.pop(key, None)
        env["CODEX_HOME"] = str(home)
        exe = ctx.codex_bin or tool
        result = subprocess.run([exe, *OFFICIAL_LOGIN[tool], *args], env=env)
        if result.returncode:
            return result.returncode
        blob = CodexCredLocation(home / "auth.json").get_live()
        if not blob:
            raise NoLiveCreds("sign-in did not produce credentials — please try again")
        owner = codex_jwt_email(blob)
        if not owner:
            raise CannotIdentify("could not identify the signed-in account; no seat was changed")
        if seat and email_key(owner) != email_key(seat):
            raise AcctswError(f"signed into {owner}, not {seat}; no seat was changed. "
                              f"To add that account, run `acctsw signin {tool}` again.")
        with ctx.locked():
            state = ctx.load_state()
            sync_back(ctx, state, tool)
            owner = next((e for e in state.accounts(tool) if email_key(e) == email_key(owner)), owner)
            name_problem = None
            if name is not None:
                # A clash depends on which account signed in, so it is only knowable now. The login
                # is real and done: keep it, and leave the name for a rename instead of failing.
                try:
                    accounts.validated_name(state, tool, owner, name)
                except AcctswError as e:
                    name_problem, name = str(e), None
            saved = accounts.add(ctx, state, tool, email=owner, blob=blob, name=name)
            # Explicit sign-in resumes stock mirroring even after a deliberate local logout.
            state.data["tools"][tool].pop("stock_logged_out", None)
            switch(ctx, state, tool, owner, sync=False)
        print(f"✓ seat saved — {tool}:{saved['email']} (now on the floor)")
        if name_problem:
            print(f"  name not applied: {name_problem} Rename the seat in the menu bar.")
        return 0
    except AcctswError as e:
        primary = e
        raise
    except Exception:
        # CLI/Keychain/filesystem exceptions can contain credentials; expose only our own text.
        primary = AcctswError("sign-in failed — please try again")
        raise primary from None
    except BaseException as e:
        primary = e
        raise
    finally:
        if home is not None:
            try:
                shutil.rmtree(home)
            except Exception:
                if primary is not None:
                    primary.add_note("could not remove the temporary sign-in home")
                else:
                    raise AcctswError("could not remove the temporary sign-in home") from None


def _shared_seat(ctx, state, tool, blob, owner=None):
    if owner:
        match = next((e for e in state.accounts(tool) if email_key(e) == email_key(owner)), None)
        if match:
            return match
    return None


def safe_logout(ctx: Context, tool: str) -> bool:
    """True if a shared stock login was removed locally. False permits official logout.

    Claude has no stock Keychain item after step 4; always return False so the official
    ``claude auth logout`` runs without interference.
    """
    if tool == "claude":
        return False
    try:
        blob = ctx.cred[tool].get_live()
        if not blob:
            return False
        owner = codex_jwt_email(blob) if tool == "codex" else None
        with ctx.locked():
            state = ctx.load_state()
            if ctx.cred[tool].get_live() != blob:
                raise AcctswError("stock login changed during logout — please try again")
            email = _shared_seat(ctx, state, tool, blob, owner)
            if not email:
                return False
            # Persist BEFORE deleting, so another process cannot resurrect the item after a crash.
            state.data["tools"][tool]["stock_logged_out"] = True
            state.save()
            ctx.cred[tool].auth_path.unlink(missing_ok=True)
        print(f"Removed the local {tool} login; seat {email} keeps its login. "
              "Use the app's sign-out to sign that seat out.")
        return True
    except AcctswError:
        raise
    except Exception:
        raise AcctswError("could not safely remove the stock login — please try again") from None
