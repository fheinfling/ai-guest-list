"""Command-line entrypoint for the ``acctsw`` engine.

This is the single backend used by both the CLI wrappers (``cx``/``cl``) and the menubar app.
Subcommands that touch usage / launching land in M3/M4; M2 wires up the credential + seat core.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shlex
import sys
import warnings

from . import APP_NAME, TOOLS, __version__
from . import accounts as acct
from . import bridge
from . import keyseats as keyseats_mod
from . import paths as P
from .context import Context
from .errors import AcctswError, CannotIdentify, NoLiveCreds
from .procenv import harden_env, shed_seat_env
from .switch import switch as do_switch

# Exit codes: 0 ok, 1 expected error, 2 argparse usage error, 3 not-implemented-yet.
EXIT_OK, EXIT_ERR, EXIT_NOIMPL = 0, 1, 3


def _add_tool_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument("tool", choices=TOOLS, help="which agent tool")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="acctsw",
        description=f"{APP_NAME} — switch between Codex/Claude accounts on usage limits.",
    )
    parser.add_argument("--version", action="version", version=f"acctsw {__version__}")
    parser.add_argument("--capabilities", action="store_true",
                        help="report engine features as JSON without accessing user state")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    ins = sub.add_parser("install", help="set up the engine (non-destructive, idempotent)")
    ins.add_argument("--dry-run", action="store_true", help="print actions without doing them")
    ins.add_argument("--no-register", action="store_true",
                     help="don't auto-register the currently logged-in account")
    ins.add_argument("--path", action="store_true",
                     help="wire cx/cl into your shell rc (PATH + codex/claude aliases) so it just works")
    sub.add_parser("path", help="wire cx/cl into your shell rc (PATH + codex/claude aliases)")
    uni = sub.add_parser("uninstall", help="remove the engine and restore original creds")
    uni.add_argument("--purge", action="store_true", help="also delete the store + keychain items")
    uni.add_argument("--dry-run", action="store_true", help="print actions without doing them")

    add = sub.add_parser("add", help="import a stock login (use signin for a new login)")
    _add_tool_arg(add)
    add.add_argument("--name", help="friendly name for this seat")
    add.add_argument("--email", help="override detected email (Codex only)")
    signin = sub.add_parser("signin", help="sign in privately and select the identified seat")
    _add_tool_arg(signin)
    signin.add_argument("--seat", help="require this account for sign in again")
    signin.add_argument("--name", help="name the saved subscription seat")
    rm = sub.add_parser("remove", help="remove (sign out) a seat")
    _add_tool_arg(rm)
    rm.add_argument("email", help="account email to remove")
    rename = sub.add_parser("rename", help="rename a subscription seat (empty name clears it)")
    _add_tool_arg(rename)
    rename.add_argument("email", help="account email to rename")
    rename.add_argument("name", help="new name, or an empty string to show the email local part")

    lst = sub.add_parser("list", help="list seats")
    lst.add_argument("--json", action="store_true", help="machine-readable output")
    st = sub.add_parser("status", help="show seats, active account, usage")
    st.add_argument("--json", action="store_true", help="machine-readable output")

    daemons = sub.add_parser("daemons", help="inspect per-seat Codex daemons and disk usage")
    daemons.add_argument("--fix", action="store_true", help="heal sockets, reap orphans and prune releases")
    daemons.add_argument("--json", action="store_true", help="machine-readable output")
    keys = sub.add_parser("keys", help="manage metered api-key seats")
    key_sub = keys.add_subparsers(dest="keys_command", required=True, metavar="<action>")
    key_add = key_sub.add_parser("add", help="save a key seat (secret from prompt or stdin)")
    key_add.add_argument("provider", help="billing provider id")
    key_add.add_argument("--label", required=True, help="friendly name for this seat")
    key_add.add_argument("--model", required=True, help="provider model id")
    key_list = key_sub.add_parser("list", help="list key seats without revealing keys")
    key_remove = key_sub.add_parser("remove", help="remove a key seat")
    key_remove.add_argument("id", help="key seat id")
    key_prove = key_sub.add_parser("prove", help="check a Codex seat's Responses endpoint with one "
                                  "real request (costs money; Claude Code seats are unsupported)")
    key_prove.add_argument("id", help="key seat id")
    key_models = key_sub.add_parser("models", help="fetch models (secret from prompt or stdin)")
    key_models.add_argument("provider", help="billing provider id")
    for command in (key_add, key_models):
        command.add_argument("--region", help="Langdock region: eu, us or global")
        command.add_argument("--base-url", help="custom OpenAI-compatible base URL")
        command.add_argument("--allow-unverified", action="store_true",
                             help="acknowledge unverified Responses support")
    for command in (key_add, key_list, key_remove, key_models, key_prove):
        command.add_argument("--json", action="store_true", help="machine-readable output")

    usage = sub.add_parser("usage", help="refresh/show live usage")
    usage.add_argument("action", choices=["refresh"], help="usage action")
    usage.add_argument("--tool", choices=TOOLS, help="limit to one tool")
    usage.add_argument("--json", action="store_true", help="machine-readable output")

    sw = sub.add_parser("switch", help="switch the active seat for a tool")
    _add_tool_arg(sw)
    sw.add_argument("email", help="account email to switch to")

    run = sub.add_parser("run", help="launch an agent with auto-switch + resume")
    run.add_argument("tool", choices=TOOLS)
    run.add_argument("args", nargs=argparse.REMAINDER, help="args passed to the agent")

    # Hidden subcommand: Claude Code's status-line hook.  Not shown in --help.
    statusline = sub.add_parser("statusline", help=argparse.SUPPRESS)
    statusline.add_argument("--seat", required=True, help=argparse.SUPPRESS)

    return parser


# --- command handlers -------------------------------------------------------------------------

def _read_key_secret() -> str:
    # argv is visible to other processes. Neither add nor models accepts a secret option, even
    # for scripts; a pipe works there, while interactive entry must never fall back to echoing.
    if sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass("api key: ")
    return sys.stdin.read().rstrip("\r\n")


def _cmd_keys(ctx: Context, ns) -> int:
    from . import pricing
    try:
        if ns.keys_command == "list":
            result = {"ok": True, "keys": keyseats_mod.list(ctx)}
        else:
            message = {"action": {"add": "key_add", "remove": "key_remove",
                                  "prove": "key_prove",
                                  "models": "models_list"}[ns.keys_command]}
            if ns.keys_command in ("remove", "prove"):
                message["id"] = ns.id
            else:
                message.update(provider=ns.provider, region=ns.region, base_url=ns.base_url,
                               allow_unverified=ns.allow_unverified, secret=_read_key_secret())
                if ns.keys_command == "add":
                    message.update(label=ns.label, model=ns.model)
            result = bridge.key_action(ctx, message)
    except Exception:
        # Input and Keychain backends can include sensitive bytes in their exception messages.
        result = {"ok": False, "error": "couldn't read the key or key seats; please try again"}
    if ns.json:
        print(json.dumps(result, indent=2))
    elif not result["ok"]:
        print(f"acctsw: {result['error']}", file=sys.stderr)
    elif ns.keys_command == "add":
        seat = result["seat"]
        print(f"✓ key seat saved — {seat['label']} ({seat['id']})")
        if not seat["last_validation"]["operation_permitted"]:
            print("· the validation check wasn't permitted; inference access is still unverified")
    elif ns.keys_command == "remove":
        print("✓ waved goodbye to that key seat")
    elif ns.keys_command == "prove":
        print("✓ proven — a Responses turn completed")
    elif ns.keys_command == "list":
        if not result["keys"]:
            print("(no key seats yet)")
        for seat in result["keys"]:
            print(f"  {seat['label']} — {seat['provider']} / {seat['model']} "
                  f"[{seat['harness']}] ({seat['id']})")
    else:
        if result["sort_key"] == "id":
            print("models sorted by id — this provider does not publish live prices in its catalog")
        else:
            print("models sorted by estimated input usd per million tokens")
        if result["source"] == "cache":
            age = " — may be stale" if result["potentially_stale"] else ""
            print(f"· cached catalog from {result['fetched_at']}{age}")
        if result.get("error"):
            print(f"· {result['error']}")
        for model in result["models"]:
            detail = []
            if model["context_window"] is not None:
                detail.append(f"context {model['context_window']:,} tokens")
            price = model.get("price")
            if price:
                for name in ("input", "output"):
                    rate = price["rates"][name]
                    shown = pricing.format_rate(rate["value"]) if rate["status"] == "known" else None
                    value = shown if shown is not None else "unavailable"
                    detail.append(f"{name} {value} {price['currency']}/million tokens (estimate)")
            else:
                detail.append("price unavailable")
            print(f"  {model['id']} — {model['display_name']} — {'; '.join(detail)}")
    return EXIT_OK if result["ok"] else EXIT_ERR


def _cmd_add(ctx: Context, ns) -> int:
    if ns.tool == "claude":
        from .identity import claude_live_identity
        resolved = claude_live_identity(ctx)  # HTTP before the store lock; --email is no proof.
        if not resolved.blob:
            raise NoLiveCreds("no live claude credentials — run `acctsw signin claude`")
        if not resolved.email:
            raise CannotIdentify("could not determine the account email for claude")
        with ctx.locked():
            seat = acct.add(ctx, ctx.load_state(), ns.tool, name=ns.name,
                            email=resolved.email, blob=resolved.blob)
    else:
        seat = acct.add(ctx, ctx.load_state(), ns.tool, name=ns.name, email=ns.email)
    print(f"✓ seat saved — {ns.tool}:{seat['email']} (now on the floor)")
    return EXIT_OK


def _cmd_signin(ctx: Context, ns) -> int:
    from .authflows import signin
    return signin(ctx, ns.tool, seat=ns.seat, name=ns.name)


def _cmd_rename(ctx: Context, ns) -> int:
    with ctx.locked():
        seat = acct.rename(ctx, ctx.load_state(), ns.tool, ns.email, ns.name)
    print(f"✓ seat renamed — {ns.tool}:{ns.email} ({acct.effective_name(seat)})")
    return EXIT_OK


def _cmd_remove(ctx: Context, ns) -> int:
    state = ctx.load_state()
    existed = acct.remove(ctx, state, ns.tool, ns.email)
    print(f"✓ waved goodbye to {ns.tool}:{ns.email}" if existed
          else f"(no seat {ns.tool}:{ns.email})")
    return EXIT_OK


def _cmd_list(ctx: Context, ns) -> int:
    state = ctx.load_state()
    data = {t: acct.list_seats(state, t) for t in TOOLS}
    if getattr(ns, "json", False):
        print(json.dumps(data, indent=2))
        return EXIT_OK
    for tool in TOOLS:
        seats = data[tool]
        print(f"{tool}:")
        if not seats:
            print("  (no seats yet)")
        for s in seats:
            mark = "● on the floor" if s["active"] else ("💤 resting" if s["limited"] else "○")
            print(f"  {mark}  {s['name']} <{s['email']}>")
    return EXIT_OK


def _cmd_status(ctx: Context, ns) -> int:
    state = ctx.load_state()
    data = acct.status(ctx, state)
    if getattr(ns, "json", False):
        from . import session
        data["sessions"] = {tool: session.active_sessions(ctx.data_dir, tool) for tool in TOOLS}
        print(json.dumps(data, indent=2))
        return EXIT_OK
    for tool in TOOLS:
        t = data["tools"][tool]
        print(f"{tool}: active={t['active'] or '—'}")
        for s in t["seats"]:
            tag = "active" if s["active"] else ("resting" if s["limited"] else "ready")
            print(f"  [{tag}] {s['email']}")
    return EXIT_OK


def _cmd_daemons(ctx: Context, ns) -> int:
    from .codexhome import daemon_report
    data = daemon_report(ctx, fix=ns.fix)
    if ns.json:
        print(json.dumps(data, indent=2))
        return EXIT_OK
    for row in data['seats']:
        print(f"{row['address']}  {row['home_id']}  {row['state']}  "
              f"packages={row['packages_bytes']} bytes")
        if ns.fix:
            print(f"  heal={row['heal']}  gc={row['gc']}  freed={row['bytes_freed']} bytes")
    print("process inspection: " + data["process_inspection"])
    print("orphan pids: " + (', '.join(map(str, data['orphan_pids'])) or 'none'))
    print("wedged supervisors: " + (', '.join(map(str, data['wedged_supervisors'])) or 'none'))
    if ns.fix:
        print("signalled supervisors: " + (', '.join(map(str, data['signalled_supervisors'])) or 'none'))
        print("reaper: " + data["reaper"])
        print("reaped pids: " + (', '.join(map(str, data['reaped_pids'])) or 'none'))
    return EXIT_OK


def _cmd_switch(ctx: Context, ns) -> int:
    if ns.tool == "claude":
        from . import claudehome, claudesync
        claudesync.converge(ctx)
        claudehome.prepare(ctx, ns.email)
    live_identity = claudesync.cached_identity(ctx) if ns.tool == "claude" else None
    with ctx.locked():
        state = ctx.load_state()
        do_switch(ctx, state, ns.tool, ns.email, manual=True, live_identity=live_identity)
    print(f"✓ {ns.tool} is now on {ns.email}")
    return EXIT_OK


def _cmd_usage(ctx: Context, ns) -> int:
    from . import usage as usage_mod
    requested = getattr(ns, "tool", None)
    before = ctx.load_state()
    if requested in (None, "claude") and before.accounts("claude"):
        # `claude --version` may stall for 10 seconds. Resolve the User-Agent before the state flock;
        # refresh receives an explicit value and therefore cannot spawn the CLI while locked.
        claude_ua = usage_mod.claude_user_agent(ctx.claude_bin)
    else:
        claude_ua = P.CLAUDE_USER_AGENT_FALLBACK
    with ctx.locked():  # refresh writes creds on the 401 path — must hold the cross-process lock
        state = ctx.load_state()
        summary = usage_mod.refresh(ctx, state, tool=requested, user_agent=claude_ua)
    if getattr(ns, "json", False):
        out = {"refresh": summary, "status": acct.status(ctx, state)}
        print(json.dumps(out, indent=2))
        return EXIT_OK
    for tool in (TOOLS if not ns.tool else [ns.tool]):
        print(f"{tool}:")
        for s in acct.list_seats(state, tool):
            u = s.get("usage") or {}
            wins = u.get("windows") or {}
            parts = []
            for key in ("5h", "weekly"):
                w = wins.get(key) or {}
                pct = w.get("used_pct")
                parts.append(f"{key} {pct:.0f}%" if isinstance(pct, (int, float)) else f"{key} —")
            tag = "resting" if s["limited"] else "ok"
            print(f"  {s['email']}: {', '.join(parts)}  [{tag}]")
    return EXIT_OK


def _cmd_run(ctx: Context, ns) -> int:
    from .launcher import run as launch, exec_stock, NoSeats as launcher_mod_NoSeats
    from . import appalive

    def notify(msg: str) -> None:
        try:
            print(f"· {msg}", file=sys.stderr)
        except OSError:
            pass  # a closed terminal must not abort the stop that follows the message

    args = list(ns.args or [])
    if args and args[0] == "--":  # argparse REMAINDER keeps a leading separator
        args = args[1:]
    from .launcher import preload_engine
    preload_engine()   # before the app can update (and replace) the bundle this runs from
    # A newer engine manages this store: supervising would move logins in our older format
    # (how a stale checkout once signed every Claude session out). Fall back to the stock tool,
    # which uses the login as-is, and say how to fix it instead of corrupting anything.
    blocked = ctx.credential_writer_block()
    # An engine restart hands over the seat its conversation was on. Stock can't honour that and
    # would resume it on whatever login is there, so stop instead of falling back.
    from .enginerestart import SEAT_ENV, EngineRestart
    from .launcher import EXIT_GAVE_UP
    handed_seat = os.environ.get(SEAT_ENV)

    def stock(tool, rest):
        if handed_seat:
            notify(f"can't reopen this session on {handed_seat} right now. Your work is saved: "
                   f"start {tool} again.")
            return EXIT_GAVE_UP
        return exec_stock(ctx, tool, rest)
    if blocked:
        if args and (args[0] == "--key" or args[0].startswith("--key=")):
            raise AcctswError(blocked)
        notify(f"not supervising: {blocked}")
        return stock(ns.tool, args)
    # A launcher option precedes agent arguments. Leave later --key text (including prompts
    # after --) alone; it is not permission to spend. Never forward our option to stock codex.
    key = None
    if args and (args[0] == "--key" or args[0].startswith("--key=")):
        option = args.pop(0)
        key = option.partition("=")[2] if "=" in option else (args.pop(0) if args else "")
        if not key or key.startswith("--"):
            raise AcctswError("--key needs a key seat id or label")
    if key is not None:
        from . import pricing

        def confirm(record):
            # The same persisted request the popover answers. Unknown prices stay unknown;
            # an EOF/noninteractive launch is never implicit consent.
            seat, price = record["key_seat"], record["price"]
            notify(f"{seat['label']} · {seat['provider']} · {seat['model']} — paid per token")
            for name in ("input", "output"):
                rate = price["rates"][name]
                shown = pricing.format_rate(rate["value"]) if rate["status"] == "known" else None
                value = shown if shown is not None else "unavailable"
                notify(f"estimated {name}: {value} {price['currency']} per million tokens")
            notify("this app does not cap spend")
            try:
                return input("use this paid key for this terminal? [y/N] ").strip().lower() in ("y", "yes")
            except EOFError:
                return False
        # Explicit pins also work without the app. Ordinary invocations retain the app master
        # switch; a closed app cannot silently turn --key into an unpinned stock invocation.
        return launch(ctx, ns.tool, args, notify=notify, key=key,
                      confirm=None if appalive.app_running(ctx.data_dir) else confirm)
    # The "save credit" Headroom proxy was removed. An older build (or a hard-killed app) can leave
    # provider routing injected in ~/.codex/~/.claude pointing at a now-dead proxy, which would crash
    # stock codex/claude with ConnectionRefused. Clean it BEFORE the app-running split so every route
    # out of here is covered: `launcher.run` also exec_stock's early for `login`/`auth` passthrough
    # and raises NoSeats on a fresh install, both of which bypass its own cleanup. Cheap pre-check
    # skips this entirely once nothing remains. Never let cleanup failure block the launch — exec'ing
    # the tool is the promise here, and a best-effort migration must not be why `cx`/`cl` stops
    # working.
    try:
        from . import headroom as hr
        if hr.legacy_present(ctx):
            cleaned, msg = hr.cleanup_legacy(ctx)
            if cleaned:
                notify(msg)     # the message distinguishes a full removal from a partial one — the
                                # tool may still be pointing at a dead proxy, so don't claim success
    except Exception:
        pass
    # The app is the master switch for supervision: when it's CLOSED, behave like the stock tool
    # (no auto-switch / no seat-hopping) — exec_stock replaces this process and never returns.
    if not appalive.app_running(ctx.data_dir):
        return stock(ns.tool, args)
    try:
        return launch(ctx, ns.tool, args, notify=notify)
    except EngineRestart as restart:
        # The supervisor has fully shut down. Becoming the new engine keeps this terminal and pid.
        try:
            env = harden_env()
            if restart.seat:
                env[SEAT_ENV] = restart.seat
            os.execvpe(restart.argv[0], restart.argv, env)
        except OSError as exc:
            notify(f"couldn't start the new engine ({exc}); your work is saved, to continue run: "
                   + shlex.join(restart.argv))
            return 127
    except launcher_mod_NoSeats:
        # App is open but no seats are registered yet (fresh install). There's nothing to supervise,
        # so behave like the stock tool instead of erroring out — plain codex/claude must still work.
        return stock(ns.tool, args)


def _cmd_install(ctx: Context, ns) -> int:
    from . import install as inst
    plan = inst.install(ctx, dry_run=getattr(ns, "dry_run", False),
                        register=not getattr(ns, "no_register", False),
                        with_path=getattr(ns, "path", False))
    for a in plan.actions:
        print(f"  {a}")
    if getattr(ns, "dry_run", False):
        print("· dry run — nothing changed")
    else:
        print("✓ installed — sign in with `acctsw signin codex` / `acctsw signin claude`")
    return EXIT_OK


def _cmd_uninstall(ctx: Context, ns) -> int:
    from . import install as inst
    plan = inst.uninstall(ctx, purge=getattr(ns, "purge", False),
                          dry_run=getattr(ns, "dry_run", False))
    for a in plan.actions:
        print(f"  {a}")
    if getattr(ns, "dry_run", False):
        print("· dry run — nothing changed")
    else:
        print("✓ uninstalled — originals restored")
    return EXIT_OK


def _cmd_path(ctx: Context, ns) -> int:
    from . import install as inst
    changed, msg = inst.ensure_shell_setup(inst.BIN_DIR)
    print(f"{'✓' if changed else '·'} {msg}")
    return EXIT_OK


def _cmd_statusline(ctx: Context, ns) -> int:
    """Hidden handler for ``acctsw statusline --seat <id>``.

    Claude Code calls this as a status-line command on every prompt render.  It must:
    - never crash or print a traceback (a broken status line is worse than a missing one),
    - read stdin once,
    - record usage data to disk,
    - chain to the user's own statusLine command if configured.
    """
    from . import claudestatusline, paths as P
    try:
        raw = sys.stdin.buffer.read()
    except Exception:
        raw = b""
    try:
        output = claudestatusline.run_statusline(
            ns.seat,
            raw,
            usage_dir=ctx.data_dir / "claude-usage",
            claude_real=ctx._claude_real,
        )
        if output:
            sys.stdout.buffer.write(output)
            sys.stdout.buffer.flush()
    except Exception:
        pass  # status-line must never crash
    return EXIT_OK


def _not_impl(ctx: Context, ns) -> int:
    print(f"acctsw: '{ns.command}' arrives in a later milestone.", file=sys.stderr)
    return EXIT_NOIMPL


HANDLERS = {
    "keys": _cmd_keys,
    "statusline": _cmd_statusline,
    "add": _cmd_add,
    "signin": _cmd_signin,
    "remove": _cmd_remove,
    "rename": _cmd_rename,
    "list": _cmd_list,
    "status": _cmd_status,
    "daemons": _cmd_daemons,
    "switch": _cmd_switch,
    "usage": _cmd_usage,
    "run": _cmd_run,
    "install": _cmd_install,
    "uninstall": _cmd_uninstall,
    "path": _cmd_path,
}


def main(argv: list[str] | None = None) -> int:
    shed_seat_env(os.environ)
    parser = build_parser()
    ns = parser.parse_args(argv)
    if ns.capabilities and ns.command:
        parser.error("--capabilities cannot be combined with a command")
    if ns.capabilities:
        # A feature handshake, not a version comparison: development builds can share a version
        # while exposing different options. Keep this before Context/Keychain/store access.
        # The version rides along so the app can tell an older engine from a missing feature.
        from .engine import identity
        print(json.dumps(identity()))
        return EXIT_OK
    if not ns.command:
        parser.print_help()
        return EXIT_OK
    ctx = Context.default()
    ctx.ensure_dirs()
    handler = HANDLERS.get(ns.command, _not_impl)
    try:
        return handler(ctx, ns)
    except AcctswError as e:
        print(f"acctsw: {e}", file=sys.stderr)
        for note in getattr(e, "__notes__", ()):
            print(f"acctsw: also: {note}", file=sys.stderr)
        return EXIT_ERR
    except KeyboardInterrupt as e:
        # E.g. Ctrl-C during the all-seats-resting wait: a clean one-liner, not a traceback.
        # (run()'s finally has already synced creds back while the interrupt propagated.)
        print("\nacctsw: interrupted — stopping.", file=sys.stderr)
        for note in getattr(e, "__notes__", ()):
            print(f"acctsw: also: {note}", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
