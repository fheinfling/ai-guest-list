"""Non-destructive install / uninstall.

Guarantees:
- The stock ``codex`` / ``claude`` binaries are NEVER shadowed (we install new names: acctsw/cx/cl).
- Before we ever touch the canonical credential locations, the ORIGINAL live creds are captured as
  a "factory image" — stored in the Keychain (per the all-keychain choice), with only a non-secret
  sha256 manifest written to disk. Uninstall restores from that image (sha256-verified).
- Idempotent: re-running install never overwrites an existing factory image or a newer snapshot.
- ``dry_run`` reports every action without performing it.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import TOOLS, __version__
from . import accounts as acct
from . import engine as engine_mod
from .context import Context
from .credlocations import live_email
from .switch import sync_back
from .util import atomic_write_text, now, iso, read_text, read_text_lossless, sha256_text, write_json

BIN_DIR = Path.home() / ".local" / "bin"
BIN_NAMES = ("acctsw", "cx", "cl")

# We manage a single, clearly-delimited block in the user's shell rc (conda-style begin/end markers)
# so it can be rewritten in place and removed cleanly without touching anything else they wrote.
BLOCK_BEGIN = "# >>> ai guest list (acctsw) >>>"
BLOCK_END = "# <<< ai guest list (acctsw) <<<"
_BLOCK_RE = re.compile(re.escape(BLOCK_BEGIN) + r".*?" + re.escape(BLOCK_END) + r"\n?", re.DOTALL)


def shell_rc_path() -> Path:
    """The shell rc to manage, inferred from $SHELL. zsh (macOS default) → ~/.zshrc; anything else
    → ~/.profile. For bash we target ~/.bash_profile, NOT ~/.bashrc: on macOS Terminal opens LOGIN
    shells, which source ~/.bash_profile (or ~/.profile) and never ~/.bashrc — writing ~/.bashrc
    would report success yet never load in a new window. We respect an existing ~/.bashrc only if the
    user has that but no ~/.bash_profile."""
    shell = os.environ.get("SHELL", "")
    home = Path.home()
    if shell.endswith("zsh"):
        return home / ".zshrc"
    if shell.endswith("bash"):
        bash_profile = home / ".bash_profile"
        if bash_profile.exists() or not (home / ".bashrc").exists():
            return bash_profile
        return home / ".bashrc"
    return home / ".profile"


def on_path(bin_dir: Path) -> bool:
    """True if bin_dir is already on the current PATH."""
    return str(bin_dir) in os.environ.get("PATH", "").split(os.pathsep)


def supervision_status(bin_dir: Path | None = None, rc_path: Path | None = None) -> dict:
    """Read-only status for the terminal supervision wiring.

    ``active`` deliberately does not depend on the current process's ``PATH``.  A managed rc block
    is effective for new terminals as soon as it is written, while the app/current terminal keeps
    its old environment until it is restarted.  ``on_path`` lets the UI explain that distinction.
    """
    bin_dir = Path(bin_dir or BIN_DIR)
    rc_path = Path(rc_path or shell_rc_path())
    wrappers = all(
        (bin_dir / name).is_file() and os.access(bin_dir / name, os.X_OK)
        for name in BIN_NAMES
    )
    block = False
    error = None
    try:
        existing = read_text_lossless(rc_path) if rc_path.exists() else ""
        block = BLOCK_BEGIN in existing and _BLOCK_RE.search(existing) is not None
    except (OSError, UnicodeError) as exc:
        error = f"couldn't read {rc_path}: {exc}"
    status = {
        "wrappers": wrappers,
        "block": block,
        "rc_path": str(rc_path),
        "on_path": on_path(bin_dir),
        "active": wrappers and block,
    }
    if error:
        status["error"] = error
    return status


def shell_block(bin_dir: Path, *, aliases: bool = True) -> str:
    """The exact rc block we manage: put cx/cl on PATH and (optionally) alias codex/claude → cx/cl
    so a plain ``codex``/``claude`` is supervised (auto-switch + resume on limits)."""
    lines = [
        BLOCK_BEGIN,
        "# cx/cl supervise codex/claude: auto-switch seats + resume your work on usage limits.",
        f'export PATH="{bin_dir}:$PATH"',
    ]
    if aliases:
        lines += ["alias codex=cx", "alias claude=cl"]
    lines.append(BLOCK_END)
    return "\n".join(lines) + "\n"


def ensure_shell_setup(bin_dir: Path | None = None, rc_path: Path | None = None,
                       *, aliases: bool = True) -> tuple[bool, str]:
    """Idempotently install our managed block into the shell rc so cx/cl are runnable (and, with
    aliases, so plain codex/claude are supervised). Rewrites our block in place if its contents
    changed; never touches the user's other lines. Returns (changed, message)."""
    bin_dir = bin_dir or BIN_DIR
    rc_path = rc_path or shell_rc_path()
    # Replace the dotfile, not its symlink; lexists also preserves links to missing targets.
    target = Path(os.path.realpath(rc_path)) if os.path.lexists(rc_path) else rc_path
    block = shell_block(bin_dir, aliases=aliases)
    existing = read_text_lossless(target) if target.exists() else ""
    if BLOCK_BEGIN in existing:
        # Replace via a function, not a string: a literal home path can contain re replacement
        # metachars (\g, \1, a backslash), which sub() would otherwise interpret and corrupt.
        new = _BLOCK_RE.sub(lambda _m: block, existing, count=1)
    else:
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        new = existing + prefix + "\n" + block
    if new == existing:
        return False, f"{rc_path} already set up for cx/cl"
    # An rc is user-owned, not a credential file: retain its permissions and foreign bytes,
    # but replace atomically so an interrupted setup cannot truncate their shell config.
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644
    atomic_write_text(target, new, mode=mode, errors="surrogateescape")
    return True, f"wired cx/cl into {rc_path} — open a NEW terminal (or `source {rc_path}`)"


def remove_shell_setup(rc_path: Path | None = None) -> bool:
    """Remove our managed block (only ours). Returns True if something was removed."""
    rc_path = rc_path or shell_rc_path()
    if not rc_path.exists():
        return False
    # Atomic replacement must leave the user's dotfiles symlink intact.
    rc_path = Path(os.path.realpath(rc_path))
    text = read_text_lossless(rc_path)
    if BLOCK_BEGIN not in text:
        return False
    atomic_write_text(rc_path, _BLOCK_RE.sub("", text, count=1),
                      mode=stat.S_IMODE(rc_path.stat().st_mode), errors="surrogateescape")
    return True


def _backup_account(tool: str) -> str:
    return f"__factory__:{tool}"


def _entry_from(ctx: Context, tool: str, blob: str) -> dict:
    """Build a manifest entry (records the original account email so uninstall can find the
    freshest copy of that identity rather than blindly restoring the frozen token)."""
    email = ctx.cred[tool].email_of(blob)
    # Claude identity is now resolved via claudeauth.status (step 4+); no profile call.
    return {"present": True, "sha256": sha256_text(blob), "captured_at": iso(now()), "email": email}


@dataclass
class Plan:
    actions: list[str] = field(default_factory=list)
    dry_run: bool = False

    def do(self, desc: str, fn=None):
        self.actions.append(("DRY " if self.dry_run else "") + desc)
        if fn and not self.dry_run:
            fn()


# --- install ----------------------------------------------------------------------------------

def install(ctx: Context, *, dry_run: bool = False, register: bool = True,
            bin_dir: Path | None = None, python: str | None = None,
            pkg_root: Path | None = None, with_path: bool = False) -> Plan:
    plan = Plan(dry_run=dry_run)
    bin_dir = bin_dir or BIN_DIR
    python = python or sys.executable
    pkg_root = pkg_root or Path(__file__).resolve().parent.parent

    plan.do("ensure store dirs (0700)", ctx.ensure_dirs)
    from . import claudemigrate
    plan.do("move Claude seats to their own sign-ins (no stored tokens)",
            lambda: claudemigrate.run(ctx))

    # 1. factory image of the ORIGINAL live creds (keychain) + non-secret manifest (disk).
    manifest_path = ctx.backup_dir / "manifest.json"
    manifest = {"created_at": iso(now()), "version": __version__, "entries": {}}
    if manifest_path.exists():
        import json
        manifest = json.loads(read_text(manifest_path))
        manifest.setdefault("entries", {})
    for tool in TOOLS:
        if tool == "claude":
            # Claude credentials live only in each seat's home folder (compliance/5-no-token-storage).
            # There is no stock Keychain item to back up; the factory image concept does not apply.
            manifest["entries"].setdefault(tool, {"present": False})
            plan.actions.append("skip factory image for claude: credentials live in seat homes")
            continue
        # The Keychain factory image is authoritative — guard on it (not just the manifest) so a
        # lost/corrupt manifest can't cause us to overwrite the irreplaceable original.
        existing = ctx.keychain.get(ctx.keychain_service, _backup_account(tool))
        if existing is not None:
            if tool not in manifest["entries"]:
                manifest["entries"][tool] = _entry_from(ctx, tool, existing)  # rebuild lost manifest
            plan.actions.append(f"keep existing factory image for {tool}")
            continue
        blob = ctx.cred[tool].get_live()
        if not blob:
            manifest["entries"][tool] = {"present": False}
            plan.actions.append(f"no live {tool} creds to back up")
            continue
        entry = _entry_from(ctx, tool, blob)
        def _save(t=tool, b=blob):
            ctx.keychain.set(ctx.keychain_service, _backup_account(t), b)
        plan.do(f"capture factory image: {tool}:{entry.get('email') or '?'} ({entry['sha256'][:12]}…)", _save)
        manifest["entries"][tool] = entry
    plan.do("write backup manifest", lambda: write_json(manifest_path, manifest, mode=0o600))

    # 2. register the currently-logged-in account as the first seat.
    if register:
        for tool in TOOLS:
            blob = ctx.cred[tool].get_live()
            if not blob:
                continue
            if tool == "claude":
                # Claude seats are added via browser sign-in only (step 4+): identity comes from
                # claudeauth.status, not the profile endpoint. Skip auto-register and hint.
                plan.actions.append(
                    f"skip register {tool}: run `acctsw signin claude` to add your Claude seat")
                continue
            email = live_email(ctx, tool)
            if not email:
                plan.actions.append(f"skip register {tool}: could not identify email")
                continue
            def _reg(t=tool, e=email, b=blob):
                st = ctx.load_state()
                acct.add(ctx, st, t, email=e, blob=b)
            plan.do(f"register first seat: {tool}:{email}", _reg)

    # 3. install the bin wrappers (never shadow stock codex/claude).
    for name in BIN_NAMES:
        target = bin_dir / name
        script = _wrapper_script(name, python, pkg_root, bin_dir)
        def _write(t=target, s=script):
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(s, encoding="utf-8")
            t.chmod(0o755)
        plan.do(f"install {target}", _write)

    # 4. shell setup: cx/cl are useless (autoswitch never fires) unless bin_dir is on PATH. With
    #    --path we wire it (PATH + codex/claude aliases) so it "just works"; otherwise WARN loudly
    #    (not a quiet NOTE) so the gap is never silent.
    if with_path:
        rc = shell_rc_path()
        def _setup(b=bin_dir, r=rc):
            ensure_shell_setup(b, r)
        plan.do(f"wire cx/cl into {rc} (PATH + codex/claude aliases; open a new terminal after)", _setup)
    elif on_path(bin_dir):
        plan.actions.append(f"{bin_dir} already on PATH — cx/cl are ready")
    else:
        plan.actions.append(
            f"WARNING: {bin_dir} is NOT on PATH, so cx/cl won't run and autoswitch can't work. "
            f"Fix it with `acctsw path`, or add:  export PATH=\"{bin_dir}:$PATH\"")

    return plan


# The frozen py2app stdlib zip a broken build baked onto a foreign interpreter's PYTHONPATH — the
# poison that crashed the wrapper with "can't find module 'encodings'". Match the version-agnostic
# shape (python311.zip today, python3NN.zip after any bump) so healing survives a Python upgrade.
_POISON_RE = re.compile(r"python3\d+\.zip")

# The interpreter path an `acctsw` wrapper execs: `… exec <py> -m acctsw …` (py may be shell-quoted).
_EXEC_PY_RE = re.compile(r"""exec\s+(?:'([^']*)'|"([^"]*)"|(\S+))\s+(?:-P\s+)?-m\s+acctsw""")


def _is_bundle_python(python: str) -> bool:
    """True if ``python`` is the interpreter shipped INSIDE our py2app .app bundle
    (``…/AI Guest List.app/Contents/MacOS/python``). That interpreter finds its frozen stdlib only
    when ``PYTHONHOME`` points at the bundle's ``Contents/Resources`` — so its wrapper sets that (a
    system ``python3`` is macOS's 3.9, which can't run our 3.11 code, so the bundle python is the only
    interpreter we can rely on). Match the exact py2app exe layout — anchored on the trailing
    ``.app/Contents/MacOS/python`` — so a python.org framework GUI stub
    (``…/Python.app/Contents/MacOS/Python``, capital P) doesn't false-positive into this branch and
    strip the PYTHONPATH a source checkout needs."""
    return str(python).endswith(".app/Contents/MacOS/python")


def _wrapper_exe(body: str) -> str | None:
    """The interpreter path an existing `acctsw` wrapper execs, or None if it's not one we recognize
    (e.g. a cx/cl wrapper, or a hand-written file)."""
    m = _EXEC_PY_RE.search(body)
    return (m.group(1) or m.group(2) or m.group(3)) if m else None


def _wrapper_stale(body: str) -> bool:
    """True if an existing `acctsw` wrapper is a broken one a past build baked, so the app bootstrap
    should overwrite it. Scoped to concrete breakage signals so a good source-install / hand-written
    wrapper (one that execs an interpreter that actually works) is preserved:
      - a frozen py2app stdlib zip on PYTHONPATH (≤0.2.3 — crashes a foreign python with "encodings"),
      - the bundle python WITHOUT PYTHONHOME (0.2.4 — the bundle python then can't find its own stdlib
        on a machine that lacks a system Python.framework), or
      - the bundle python without its bundled OpenSSL CA file (0.8.3 — TLS otherwise falls back to
        the Python build machine's compiled-in certificate path), or
      - the bundle python without safe-path mode (imports a checkout in the working directory
        against the bundle's incomplete stdlib instead of loading its packaged engine), or
      - an interpreter path that no longer exists (the .app was moved/renamed, or a venv was deleted)."""
    if _POISON_RE.search(body):
        return True
    exe = _wrapper_exe(body)
    if exe is None:
        return False
    if exe.endswith(".app/Contents/MacOS/python") and "PYTHONHOME=" not in body:
        return True
    if exe.endswith(".app/Contents/MacOS/python") and "SSL_CERT_FILE=" not in body:
        return True
    if exe.endswith(".app/Contents/MacOS/python") and " -P -m acctsw" not in body:
        return True
    try:
        return os.path.isabs(exe) and not Path(exe).exists()
    except OSError:
        return False


# How ensure_launchers identifies the engine behind a wrapper it did not just write. A module global
# so the test suite can stub it out once (conftest) and no test runs a fake wrapper by accident.
_probe_engine = engine_mod.probe

# The last drift report from ensure_launchers: None when the wrapper runs this engine (or could not
# be identified). Kept in memory, not state.json: it describes this app process's view of one file
# and is refreshed by every bootstrap/repair, so a stale report can't outlive a fix by more than that.
_WRAPPER_DRIFT: dict | None = None


def wrapper_drift() -> dict | None:
    """The cached report of a preserved ``acctsw`` wrapper that runs an older engine than the app."""
    return _WRAPPER_DRIFT


def _check_engine(target: Path, body: str, *, own_bundle: bool, probe) -> dict | None:
    """Probe the engine a kept wrapper really runs; never decide freshness from its text alone.

    Regexes over a wrapper only know the shapes we wrote: a hand-written ``exec "$VENV/bin/python"``
    or a checkout that was simply never pulled looks perfectly healthy, yet ran a 1.1 engine that
    signed every Claude session out while sharing the app's store. Returns a drift report (see
    ``engine.compare``) with ``heal`` set when the wrapper is one the app owns — it execs a py2app
    bundle interpreter and the app itself runs from a bundle — so rewriting it to the current
    bundle cannot redirect anyone's source checkout.
    """
    found = probe(target)
    drift = engine_mod.compare(found)
    if drift is None:
        return None
    exe = _wrapper_exe(body)
    return {**drift, "path": str(target), "exe": exe, "app_version": __version__,
            "heal": bool(own_bundle and exe and _is_bundle_python(exe))}


def ensure_launchers(*, bin_dir: Path | None = None, python: str | None = None,
                     pkg_root: Path | None = None, aliases: bool = True,
                     wire_rc: bool = True, probe=None,
                     adopt: bool = False) -> tuple[bool, list[str]]:
    """Make cx/cl usable end-to-end with zero manual steps: (re)write the bin wrappers if missing or
    stale, and (when ``wire_rc``) wire the shell rc (PATH + codex/claude aliases). Idempotent and
    cheap — safe to call on every app launch so a fresh install "just works", a deleted rc block
    self-heals, and a wrapper baked with a broken interpreter gets corrected. Good recognized
    wrappers missing PYTHONUTF8 get it on their existing exec line, preserving their interpreter
    and PYTHONPATH so a menubar launch cannot silently switch a checkout to the bundle.

    A kept ``acctsw`` wrapper is also probed (``probe``, default ``engine.probe``) for the engine
    version it actually runs. An app-owned bundle wrapper on an older engine is healed; a foreign
    one (checkout, hand-written) is kept and reported through ``wrapper_drift`` for the app to
    surface, unless ``adopt`` — the user's explicit "use the app's engine" — asks to replace it
    (the old body is kept as ``acctsw.bak``). Returns (changed, messages)."""
    global _WRAPPER_DRIFT
    bin_dir = bin_dir or BIN_DIR
    probe = probe or _probe_engine
    # Interpreter for the wrappers. When called from the menubar app (no python passed), sys.executable
    # is the py2app BUNDLE interpreter — the only 3.11 we can rely on (a cask user's system `python3`
    # is macOS's 3.9, which can't run our 3.11 code). `_wrapper_script` runs it with PYTHONHOME set to
    # the bundle so it finds its own stdlib. `acctsw install` passes the user's python for a checkout.
    python = python or sys.executable
    pkg_root = pkg_root or Path(__file__).resolve().parent.parent
    changed, msgs = False, []
    drift = None
    for name in BIN_NAMES:
        target = bin_dir / name
        desired = _wrapper_script(name, python, pkg_root, bin_dir)
        verb = "installed"
        if target.exists():
            # Leave a correct or good-but-different wrapper alone; only overwrite one `_wrapper_stale`
            # recognizes as broken (see it for the signals), so we never clobber a working
            # hand-written / `acctsw install` wrapper. `errors="ignore"` + catching OSError keeps a
            # foreign/unreadable file at our name from aborting the whole bootstrap.
            try:
                body = target.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if body == desired or not _wrapper_stale(body):
                if "PYTHONUTF8=" not in body and _wrapper_exe(body) is not None:
                    # LaunchServices may supply an ASCII locale. Heal that without redirecting a
                    # working checkout or hand-written wrapper to the app's bundled interpreter.
                    body = _EXEC_PY_RE.sub(lambda m: "PYTHONUTF8=1 " + m.group(0), body, count=1)
                    target.write_text(body, encoding="utf-8")
                    changed = True
                    msgs.append(f"healed UTF-8 {target}")
                # Presence is not enough: a wrapper whose execute bit was stripped is just as
                # unreachable as a missing one. Restore owner-execute without rewriting a good or
                # hand-maintained body (and without broadening its read/write permissions).
                if not os.access(target, os.X_OK):
                    target.chmod(target.stat().st_mode | stat.S_IXUSR)
                    changed = True
                    msgs.append(f"made executable {target}")
                if name != "acctsw" or body == desired:
                    continue
                # cx/cl delegate to this wrapper, so it alone decides which engine terminals run.
                drift = _check_engine(target, body, own_bundle=_is_bundle_python(python),
                                      probe=probe)
                if drift is None:
                    continue
                if not (drift["heal"] or adopt):
                    msgs.append(f"kept {target}: it runs acctsw {drift['version']}, "
                                f"older than this app's {__version__}")
                    continue
                if adopt:
                    shutil.copy2(target, target.with_name(target.name + ".bak"))
                drift = None
                verb = "updated"
            else:
                verb = "healed"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(desired, encoding="utf-8")
        target.chmod(0o755)
        changed = True
        msgs.append(f"{verb} {target}")
    _WRAPPER_DRIFT = drift
    if wire_rc:
        did, msg = ensure_shell_setup(bin_dir, aliases=aliases)
        msgs.append(msg)
        changed = changed or did
    return changed, msgs


def engine_script(*, python: str | None = None, pkg_root: Path | None = None) -> str:
    """Launch this installation's engine without consulting installed wrappers or PATH.

    Shared by CLI installation and app-owned terminal commands. In particular, a preserved
    source wrapper may run an older engine than the app and cannot handle new app options.
    ``$@`` is forwarded as argv; callers must pass only options/seat IDs, never credentials.
    """
    python = python or sys.executable
    pkg_root = pkg_root or Path(__file__).resolve().parent.parent
    # Alias bundles give development runs an app identity/icon but borrow the source Python.
    # Follow only their executable symlink: resolving further would lose a venv's dependencies.
    if _is_bundle_python(python):
        import plistlib
        executable = Path(python)
        try:
            info = plistlib.loads((executable.parent.parent / "Info.plist").read_bytes())
            if info.get("PythonInfoDict", {}).get("py2app", {}).get("alias"):
                target = Path(os.readlink(executable))
                python = str(target if target.is_absolute() else executable.parent / target)
        except (OSError, ValueError, plistlib.InvalidFileException):
            pass
    # shlex.quote the interpolated paths so an install dir containing a quote/backtick/$() can't break
    # out of the generated /bin/sh script (defense-in-depth; these paths aren't attacker-controlled).
    py, pr = shlex.quote(str(python)), shlex.quote(str(pkg_root))
    from .procenv import _PY_ENV_STRIP
    clean_python = f"unset {' '.join(_PY_ENV_STRIP)}\n"
    # Wrappers can inherit LaunchServices' absent locale too. Set UTF-8 at interpreter
    # startup so future text I/O cannot accidentally fall back to ASCII.
    if _is_bundle_python(python):
        # The bundled interpreter is the framework python3.11 copied into the app; on its own it
        # derives sys.prefix from a compiled-in framework path that need not exist on the user's
        # machine, so it can't find its stdlib and dies with "can't find module 'encodings'". Point
        # PYTHONHOME at the bundle's own Resources (which carries lib/python311.zip + lib/python3.11)
        # so it ALWAYS resolves acctsw and the stdlib from inside the .app, machine-independently.
        # Invoking this interpreter directly skips py2app's __boot__.py, which normally points
        # OpenSSL at the CA bundle py2app ships. Set the same paths here: without them ssl falls
        # back to the Python build machine's compiled-in /Library or Homebrew location.
        # `unset` the leaked redirect vars first (a Terminal the app spawned inherits py2app's
        # PYTHONHOME/PYTHONPATH) so only our explicit PYTHONHOME on the exec line takes effect.
        resources = Path(python).parent.parent / "Resources"
        home = shlex.quote(str(resources))
        ca_file = shlex.quote(str(resources / "openssl.ca" / "cert.pem"))
        # Match py2app's 3.11 boot setup: the deliberately nonexistent directory prevents
        # OpenSSL from consulting a compiled-in host CA directory after loading the bundled PEM.
        ca_dir = shlex.quote(str(resources / "openssl.ca" / "no-such-file"))
        return ("#!/bin/sh\n# ai guest list engine\n"
                + clean_python +
                f"PYTHONUTF8=1 PYTHONHOME={home} SSL_CERT_FILE={ca_file} SSL_CERT_DIR={ca_dir} "
                f'exec {py} -P -m acctsw "$@"\n')
    # Source checkout: set PYTHONPATH to ONLY pkg_root — do NOT append "$PYTHONPATH". If this wrapper
    # runs from a shell that inherited py2app's leaked PYTHONPATH (the frozen 3.11 stdlib zip),
    # appending it would shadow the interpreter's stdlib and crash `python -m acctsw`.
    return ("#!/bin/sh\n# ai guest list engine\n"
            + clean_python +
            f'PYTHONUTF8=1 PYTHONPATH={pr} exec {py} -P -m acctsw "$@"\n')


def _wrapper_script(name: str, python: str, pkg_root: Path, bin_dir: Path) -> str:
    if name == "acctsw":
        return engine_script(python=python, pkg_root=pkg_root)
    tool = "codex" if name == "cx" else "claude"
    command = f'{shlex.quote(str(bin_dir / "acctsw"))} run {tool} "$@"'
    return supervised_script(tool, command)


def supervised_script(tool: str, command: str) -> str:
    """Keep terminal cleanup around a supervised command, including app-owned launches."""
    # No `exec`: we keep this shell resident so its trap fires after the tool exits. A TUI killed
    # mid-session (supervisor auto-switch) — or, when the app is closed, a stock tool that crashes
    # or is Ctrl-C'd — can't reset the terminal's private modes itself, leaving the shell in
    # mouse-reporting mode (the "\e[<35;86;2M" coordinate spew). The trap re-asserts the defaults,
    # rendered as printf escapes from launcher._TERM_RESET (its single owner) so the shell and
    # Python reset paths can't drift apart.
    from .launcher import _TERM_RESET
    reset = 'printf "' + _TERM_RESET.decode("ascii").replace("\x1b", "\\033") + '"'
    return (f"#!/bin/sh\n# supervised {tool} launcher (stock {tool} is not shadowed)\n"
            f"trap {shlex.quote(reset)} EXIT INT TERM HUP\n"
            f"{command}\n")


# --- uninstall --------------------------------------------------------------------------------

def uninstall(ctx: Context, *, purge: bool = False, dry_run: bool = False,
              bin_dir: Path | None = None) -> Plan:
    plan = Plan(dry_run=dry_run)
    bin_dir = bin_dir or BIN_DIR

    # 0. undo any leftover "save credit" routing FIRST. An upgraded user can run `uninstall --purge`
    #    without ever launching the new app or `cx`/`cl`, so this may be the only chance the migration
    #    ever gets: purge deletes the store — snapshot, PID file and venv — and if the configs are
    #    still routed at that point they stay pointed at a dead 127.0.0.1:8787 forever, with the
    #    original provider values gone and no acctsw left to repair them.
    from . import headroom as _hr
    if _hr.legacy_present(ctx) and not dry_run:
        _hr.cleanup_legacy(ctx)
        plan.actions.append("cleaned up leftover 'save credit' routing")
        if purge and _hr.legacy_present(ctx):
            # Cleanup was busy, partial, or blocked (unreadable config, live proxy it couldn't
            # verify). Purging now destroys the ONLY copy of the user's original provider settings
            # while their config is still routed at a dead port — and removes the tool that would
            # have retried. Refuse: a failed uninstall they can re-run beats an unrecoverable one.
            raise RuntimeError(
                "refusing to --purge: leftover 'save credit' routing is still present and the "
                "snapshot is the only copy of your original codex/claude provider settings. "
                "Re-run `acctsw uninstall --purge` (the cleanup retries), or uninstall without "
                "--purge to keep the store.")

    # 1. don't lose the active seat's freshest creds.
    state = ctx.load_state()
    for tool in TOOLS:
        if state.active(tool):
            plan.do(f"sync-back active {tool} creds", lambda t=tool: sync_back(ctx, ctx.load_state(), t))

    # 2. restore the ORIGINAL identity — preferring the FRESHEST copy, not the frozen factory token
    #    (refresh tokens rotate; restoring stale bytes would log the original account out).
    manifest_path = ctx.backup_dir / "manifest.json"
    if manifest_path.exists():
        import json
        manifest = json.loads(read_text(manifest_path))
        for tool, entry in manifest.get("entries", {}).items():
            if not entry.get("present"):
                continue
            orig_email = entry.get("email")
            live = ctx.cred[tool].get_live()
            cur_email = ctx.cred[tool].email_of(live) if live else None

            # (a) the original identity is already live → it's the freshest; leave it untouched.
            if orig_email and cur_email == orig_email:
                plan.actions.append(f"{tool}: already on original {orig_email}; left as-is")
                continue
            # (b) prefer the original identity's seat snapshot (kept fresh via sync-back).
            snap = (ctx.snapshot_get(tool, orig_email) if orig_email else None)
            if snap is not None:
                plan.do(f"restore original {tool}:{orig_email} (freshest snapshot)",
                        lambda t=tool, b=snap: ctx.set_live(t, b))
                continue
            # (c) last resort: the frozen factory image, sha256-verified.
            factory = ctx.keychain.get(ctx.keychain_service, _backup_account(tool))
            if factory is None:
                plan.actions.append(f"WARN: factory image for {tool} missing; cannot restore")
                continue
            if sha256_text(factory) != entry.get("sha256"):
                plan.actions.append(f"WARN: factory image for {tool} failed sha256; skipping restore")
                continue
            plan.do(f"restore original {tool} creds (factory image)",
                    lambda t=tool, b=factory: ctx.set_live(t, b))
    else:
        plan.actions.append("no backup manifest found; nothing to restore")

    # 3. remove the bin wrappers + app.
    for name in BIN_NAMES:
        target = bin_dir / name
        if target.exists():
            plan.do(f"remove {target}", lambda t=target: t.unlink())
    app = ctx.data_dir / "ai guest list.app"
    if app.exists():
        plan.actions.append(f"NOTE: remove the menubar app at {app} (drag to Trash)")

    # remove the managed block we added (only ours — delimited by our begin/end markers).
    rc = shell_rc_path()
    if rc.exists() and BLOCK_BEGIN in read_text_lossless(rc):
        plan.do(f"remove our cx/cl block from {rc}", lambda r=rc: remove_shell_setup(r))
    else:
        plan.actions.append(f"NOTE: if you added it manually, remove the cx/cl block for {bin_dir} from your shell rc")

    # Clear the one-time welcome-notification sentinel so a reinstall can announce that it is ready.
    # Wiring no longer depends on this marker; bootstrap heals wrappers/rc from their actual status.
    sentinel = ctx.data_dir / ".cli-bootstrapped"
    if sentinel.exists():
        plan.do(f"clear bootstrap sentinel {sentinel.name}", lambda s=sentinel: s.unlink(missing_ok=True))

    # 4. purge: delete store + all our keychain items.
    if purge:
        st = ctx.load_state()
        for tool in TOOLS:
            for email in list(st.accounts(tool)):
                plan.do(f"delete stored creds {tool}:{email}",
                        lambda t=tool, e=email: ctx.snapshot_delete(t, e))
            plan.do(f"delete factory image {tool}",
                    lambda t=tool: ctx.keychain.delete(ctx.keychain_service, _backup_account(t)))

        def _rmtree():
            shutil.rmtree(ctx.data_dir, ignore_errors=True)
        plan.do(f"delete store {ctx.data_dir}", _rmtree)

    return plan
