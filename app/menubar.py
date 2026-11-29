"""'ai guest list' menubar app — a thin pyobjc shell over the engine.

NSStatusItem (the bar dot) + an NSPopover hosting a WKWebView that loads app/web/index.html.
All real logic is in acctsw.bridge.handle (pure, tested); this file only does AppKit plumbing:
forward JS messages to the bridge, push state back into the web view, update the dot glyph, fire
notifications, and run the official login flows in Terminal for "add a seat".

Run (dev):  bash scripts/run-app.sh
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import importlib
import importlib.util
import subprocess
import sys
import time
import traceback
from pathlib import Path


def _ensure_app_package() -> None:
    """Alias launchers run this file as __main__ without exposing its parent package.

    Prefer the normal package (including the full bundle's copy). Only when app itself is
    absent, load our own package by location without adding the checkout to sys.path.
    """
    try:
        importlib.import_module("app")
    except ModuleNotFoundError as exc:
        if exc.name != "app":
            raise
        init = Path(__file__).resolve().parent / "__init__.py"
        spec = importlib.util.spec_from_file_location(
            "app", init, submodule_search_locations=[str(init.parent)])
        package = importlib.util.module_from_spec(spec)
        sys.modules["app"] = package
        try:
            spec.loader.exec_module(package)
        except BaseException:
            del sys.modules["app"]
            raise


_ensure_app_package()

try:
    import objc
    from AppKit import (NSApplication, NSStatusBar, NSPopover, NSViewController,
                        NSVariableStatusItemLength, NSApplicationActivationPolicyAccessory,
                        NSUserNotification, NSUserNotificationCenter, NSImage, NSWorkspace,
                        NSWorkspaceDidWakeNotification,
                        NSMenu, NSMenuItem, NSEventModifierFlagCommand, NSEventModifierFlagShift)
    from WebKit import WKWebView, WKWebViewConfiguration, WKUserContentController
    from Foundation import NSObject, NSURL, NSTimer, NSMakeRect, NSMakeSize, NSBundle, NSLog
except ImportError:  # allows importing this module's pure helpers without pyobjc installed
    objc = None

from acctsw import TOOLS, appalive, bridge, session
from acctsw.context import Context, hydrate_path

# The token index (acctsw.tokenlog) needs sqlite3, which the app never imported before. Load it on
# first use, never at launch: a bundle that lacks sqlite3 must still start, and then only the usage
# view reports an error. Tests may set this to a stand-in.
tokenlog = None
from acctsw.procenv import harden_env, shed_seat_env
from acctsw.util import now, parse_iso


def _log_exception(exc: BaseException, secret: str = "") -> None:
    """Print a redacted traceback, without locals, source lines or provider error bodies.

    A stored key need not be present in the action message. Exception messages (including
    chained exceptions) can contain it, so retain types and frame locations only.
    """
    lines = ["Traceback (most recent call last):\n"]
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        for frame, lineno in traceback.walk_tb(exc.__traceback__):
            lines.append(f'  File "{frame.f_code.co_filename}", line {lineno}, '
                         f'in {frame.f_code.co_name}\n')
        lines.append(f"{type(exc).__name__}\n")
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
        if exc is not None:
            lines.append("Caused by / during handling of:\n")
    print(bridge._redact_key("".join(lines), secret), file=sys.stderr, end="")

def spawn_update_helper(argv, log):
    """A detached update/reopen must never perpetuate a supervised seat's proxy or CA."""
    env = harden_env()
    shed_seat_env(env)
    return subprocess.Popen(argv, start_new_session=True, close_fds=True,
                            stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env)


def engine_warning_toast(w, remembered):
    """Return whether to toast a drift warning and the new identities to remember.

    Only "needs you" (hard) warnings toast; a soft notice lives in the popover alone. Text is not
    the identity: a session notice names a start time that moves with every hop, so it is keyed
    on its unsafe terminals individually. A warning without ``severity`` or ``notify_ids`` keeps
    the older bridge's hard, text-keyed behavior. This helper leaves ``remembered`` unchanged.
    """
    if not isinstance(w, dict) or not isinstance(w.get("text"), str) or not w["text"]:
        return False, set()
    if w.get("severity", "hard") != "hard":
        return False, set()
    notify_ids = w.get("notify_ids")
    if w.get("kind") == "sessions" and isinstance(notify_ids, list):
        ids = {("sessions", identity) for identity in notify_ids if isinstance(identity, str) and identity}
    else:
        ids = {(w.get("kind"), w["text"])}
    new_ids = ids - remembered
    return bool(new_ids), new_ids


def popover_height(value):
    """Validate the web content height; keep native geometry finite and bounded."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return max(220, min(600, math.ceil(value)))


def resize_popover(popover, value, make_size):
    """Handle only geometry here, on the script-message (main) thread."""
    height = popover_height(value)
    if height is not None:
        popover.setContentSize_(make_size(376, height))


WEB_DIR = Path(__file__).resolve().parent / "web"
WEB_RELOAD_LIMIT = 3
WEB_RELOAD_WINDOW_S = 60.0
CLIENT_ERROR_LIMIT = 1024


def _client_error_message(value):
    """Bound untrusted diagnostics; never read state or Keychain to produce a log line.

    Discard quoted values (JS often embeds input in TypeErrors), addresses, URLs, credential
    assignments and token-shaped strings. Stack/source text is deliberately not logged.
    """
    if not isinstance(value, str):
        return "unknown client error"
    # Bound the input work and drop any token cut by that bound, then scrub before the log cap.
    text = value[:8192]
    if len(value) > len(text) and not value[len(text)].isspace():
        text = re.sub(r"\S+$", "", text)
    text = re.sub(r"(['\"`]).*?(?:\1|$)", "[redacted]", text, flags=re.S)
    text = re.sub(r"\S*@\S*", "[redacted]", text)
    text = re.sub(r"(?:https?|file)://\S+", "[redacted]", text, flags=re.I)
    text = re.sub(r"\b(?:bearer\s+|[a-z_]*(?:key|secret|token|password|authorization)[a-z_]*\s*[:=]\s*)\S+",
                  "[redacted]", text, flags=re.I)
    text = re.sub(r"\beyJ[\w-]*\.[\w-]+\.[\w-]+", "[redacted]", text)
    text = re.sub(r"\b(?:sk-|gh[pousr]_|xox[baprs]-)[\w-]*|[\w+/=-]{24,}",
                  "[redacted]", text)
    return " ".join(text.split())[:CLIENT_ERROR_LIMIT]


# The open popover is the one place where a person is actively making a decision from the
# numbers, so keep its cache moving promptly.  Hidden polling stays deliberately slower: both
# usage endpoints throttle hard and the engine applies its own per-seat backoff as a second guard.
USAGE_POLL_OPEN_SECONDS = 30.0
UPDATE_FIRST_CHECK_S = 60.0          # after launch, once the first usage poll has had its turn
UPDATE_CHECK_EVERY_S = 6 * 3600.0    # the engine throttles real requests to one per 20 hours
USAGE_POLL_HIDDEN_SECONDS = 180.0
WAKE_POLL_DELAY_SECONDS = 5.0        # give Wi-Fi/DNS a moment after wake
# Lands after usage.OFFLINE_RETRY_SECONDS so an offline sweep right after wake is retried.
WAKE_FOLLOWUP_SECONDS = 40.0
STATE_POLL_SECONDS = 3.0
# The menu-bar mark is the door (icon handoff): open onto the disco when a model's free, shut when
# every seat is resting. SF Symbols give a native, template (auto light/dark) glyph; emoji is the
# fallback on older macOS where the symbol is missing (🪩 disco = open, 🚪 = shut).
DOOR_SYMBOL = {"open": "door.left.hand.open", "shut": "door.left.hand.closed"}
DOOR_EMOJI = {"open": "🪩", "shut": "🚪"}
NS_TERMINATE_NOW = 1      # NSApplicationTerminateReply.terminateNow

# Open provider help in the default browser, never inside the credential-bearing WKWebView.
KEY_PRICING_URLS = {
    "openai": "https://openai.com/api/pricing/",
    "anthropic": "https://www.anthropic.com/pricing",
    "openrouter": "https://openrouter.ai/models",
    "langdock": "https://www.langdock.com/pricing",
    "langdock_anthropic": "https://www.langdock.com/pricing",
    "deepseek": "https://api-docs.deepseek.com/quick_start/pricing",
    "xai": "https://docs.x.ai/docs/models",
    "groq": "https://groq.com/pricing",
}


class KeySwitchNotices:
    """Deduplicate consent nudges across local polls and action replies, including hidden polls."""
    def __init__(self):
        self.seen = set()
        self.rev = -1

    def deliver(self, state, notify):
        if not state or state.get("rev", 0) < self.rev:
            return
        self.rev = state.get("rev", 0)
        enabled = state.get("settings", {}).get("notify", True)
        for request in state.get("pending_key_switches", []):
            expires = parse_iso(request.get("expires_at"))
            if (request.get("status") != "pending" or expires is None or expires <= now()
                    or request["id"] in self.seen):
                continue
            self.seen.add(request["id"])
            if enabled and request.get("notify", True):
                seat = request.get("key_seat") or {}
                previous = request.get("from_seat") or {}
                notify("a paid key needs your okay",
                       ("pin this terminal to " if request.get("pinned") else
                        f"leave {previous.get('label') or 'the current seat'} for ") +
                       f"{seat.get('label')} · {seat.get('model')}? "
                       "open ai guest list to approve paid use or decline")


def usage_poll_interval(popover_visible: bool) -> float:
    """The native scheduler cadence; kept pure so it is testable without AppKit."""
    return USAGE_POLL_OPEN_SECONDS if popover_visible else USAGE_POLL_HIDDEN_SECONDS


def usage_poll_scope(popover_visible: bool, last_all_at: float, *, at: float) -> str:
    """Keep active cards quick while guaranteeing a full-seat refresh at least every hidden cadence."""
    if not popover_visible or at - last_all_at >= USAGE_POLL_HIDDEN_SECONDS:
        return "all"
    return "active"


def _codex_desktop_app(app) -> bool:
    """Whether an NSRunningApplication is the Codex desktop app (testable without AppKit)."""
    try:
        bundle = app.bundleIdentifier() or ""
        name = app.localizedName() or ""
    except Exception as exc:
        _log_exception(exc)
        return False
    return bundle == "com.openai.codex" if bundle else name == "Codex"


def request_codex_restart(running_apps) -> tuple[bool, str | None]:
    """Ask a running Codex app to quit normally; never force-terminate it.

    The caller schedules the relaunch after this returns.  Separating the request from launching
    makes it impossible for a failed graceful quit to be masked by an `open -a Codex` activation.
    """
    matches = [app for app in running_apps if _codex_desktop_app(app)]
    if not matches:
        return False, None
    for app in matches:
        try:
            if not app.terminate():
                return True, "Codex did not accept the restart request"
        except Exception as exc:
            _log_exception(exc)
            detail = str(exc).strip() or exc.__class__.__name__
            return True, f"couldn't ask Codex to quit: {detail}"
    return True, None


def launch_codex_desktop(*, run=subprocess.run) -> str | None:
    """Open Codex after its graceful quit and verify that macOS accepted the request."""
    try:
        from acctsw.procenv import harden_env
        # A malformed LaunchServices diagnostic should still be shown, not fail decoding.
        completed = run(["open", "-b", "com.openai.codex"], env=harden_env(), capture_output=True,
                        text=True, encoding="utf-8", errors="replace", timeout=10)
        if completed.returncode != 0:
            return completed.stderr.strip() or f"open exited {completed.returncode}"
    except Exception as exc:
        _log_exception(exc)
        return str(exc).strip() or exc.__class__.__name__
    return None


def _bootstrap_notice(notify, title: str, text: str) -> None:
    """Best-effort user notification with a stderr fallback for non-AppKit/test callers."""
    try:
        notify(title, text)
    except Exception as exc:
        _log_exception(exc)
        print(f"{title}: {text} (notification failed: {exc})", file=sys.stderr)


def bootstrap_supervision(ctx: Context, notify) -> dict:
    """Heal terminal supervision without letting a background bootstrap failure crash the app.

    Wrapper validation runs on every launch.  The rc block is repaired only while the explicit
    ``supervise_shell`` setting is enabled; the legacy sentinel now controls only the one-time
    welcome notification.
    """
    from acctsw import install

    sentinel = ctx.data_dir / ".cli-bootstrapped"
    first_run = not sentinel.exists()
    try:
        enabled = bool(ctx.load_state().settings().get("supervise_shell", True))
    except Exception as exc:
        _log_exception(exc)
        detail = str(exc).strip() or exc.__class__.__name__
        error = f"couldn't read the terminal supervision setting: {detail}"
        _bootstrap_notice(notify, "terminal supervision needs attention", error)
        return {"ok": False, "error": error}

    try:
        status = install.supervision_status()
    except Exception as exc:
        _log_exception(exc)
        detail = str(exc).strip() or exc.__class__.__name__
        error = f"couldn't inspect terminal supervision: {detail}"
        _bootstrap_notice(notify, "terminal supervision needs attention", error)
        return {"ok": False, "error": error}
    wire_rc = enabled and not status["block"]
    try:
        changed, messages = install.ensure_launchers(wire_rc=wire_rc)
    except Exception as exc:
        _log_exception(exc)
        detail = str(exc).strip() or exc.__class__.__name__
        error = f"couldn't wire codex/claude supervision: {detail}"
        _bootstrap_notice(notify, "terminal supervision needs attention", error)
        return {"ok": False, "error": error, "status": status}

    try:
        final_status = install.supervision_status()
    except Exception as exc:
        _log_exception(exc)
        detail = str(exc).strip() or exc.__class__.__name__
        error = f"terminal supervision was wired, but couldn't be verified: {detail}"
        _bootstrap_notice(notify, "terminal supervision needs attention", error)
        return {"ok": False, "error": error}

    if first_run:
        try:
            sentinel.write_text("", encoding="utf-8")
        except OSError as exc:
            detail = str(exc).strip() or exc.__class__.__name__
            _bootstrap_notice(
                notify,
                "ai guest list setup needs attention",
                f"terminal supervision is ready, but setup couldn't be recorded: {detail}",
            )
        if changed and enabled and final_status["active"]:
            _bootstrap_notice(
                notify,
                "ai guest list is ready",
                "wired up codex/claude — open a new terminal to use them",
            )
    return {
        "ok": True,
        "changed": changed,
        "messages": messages,
        "status": final_status,
    }


def edit_menu_items(command_mask: int, shift_mask: int) -> tuple:
    """Pure menu definitions: title, selector, key equivalent, modifiers, nil target."""
    return (
        ("Undo", "undo:", "z", command_mask, None),
        ("Redo", "redo:", "Z", command_mask | shift_mask, None),
        ("Cut", "cut:", "x", command_mask, None),
        ("Copy", "copy:", "c", command_mask, None),
        ("Paste", "paste:", "v", command_mask, None),
        ("Select All", "selectAll:", "a", command_mask, None),
    )


# The import smoke loads app.menubar below; register its Objective-C class only once.
if objc is not None and not (__name__ == "__main__" and "--check-app" in sys.argv[1:]):

    def install_edit_menu(application):
        """Give editing shortcuts a route to the first responder.

        This LSUIElement app has no menu bar, but needs a main menu to own key equivalents.
        Right-click Paste already worked via WKWebView's context menu; nil targets let keyboard
        actions reach the focused field through the responder chain too. Keep accessory policy.
        """
        menu = NSMenu.alloc().initWithTitle_("")
        edit = NSMenu.alloc().initWithTitle_("Edit")
        parent = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Edit", None, "")
        parent.setSubmenu_(edit)
        menu.addItem_(parent)
        for title, action, key, modifiers, target in edit_menu_items(
                NSEventModifierFlagCommand, NSEventModifierFlagShift):
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
            item.setKeyEquivalentModifierMask_(modifiers)  # Redo explicitly includes Shift.
            item.setTarget_(target)
            edit.addItem_(item)
        application.setMainMenu_(menu)

    class AGLDelegate(NSObject):
        def initWithContext_(self, ctx):
            self = objc.super(AGLDelegate, self).init()
            if self is None:
                return None
            self.ctx = ctx
            self.statusItem = None
            self.popover = None
            self.webview = None
            self._web_failed = False
            self._web_reload_times = []
            self._state_timer = None
            self._usage_timer = None
            self._history_timer = None
            self._history_timer_repeating = False
            self._history_index_inflight = False
            self._wake_poll_timer = None
            self._wake_followup_timer = None
            self._usage_interval = None
            self._claude_sync_inflight = False
            self._usage_poll_inflight = False
            self._pending_usage_request = None
            self._last_all_usage_poll = 0.0
            self._codex_restart_pending = False
            self._codex_restart_timer = None
            self._codex_restart_attempts = 0
            self._auto_handoff_warnings = set()
            self._last_state_sig = None          # (state rev, session heartbeat mtimes)
            self._acctWarned = set()              # shared-account warnings already toasted this session
            self._engineWarned = set()            # app/engine drift warnings already toasted
            self._login_baseline = {}             # tool → (op, digest of live creds at that login launch)
            self._login_seq = 0                   # monotonic login op id (see the login handler)
            self._key_notices = KeySwitchNotices()
            self._update_inflight = False         # one install at a time; the app quits at its end
            self._update_timer = None
            return self

        # --- lifecycle ----------------------------------------------------------------------
        def applicationDidFinishLaunching_(self, _notif):
            install_edit_menu(NSApplication.sharedApplication())
            bar = NSStatusBar.systemStatusBar()
            self.statusItem = bar.statusItemWithLength_(NSVariableStatusItemLength)
            self._setBarDoor("open")  # welcoming default until the first state push (fresh install = open)
            self.statusItem.button().setTarget_(self)
            self.statusItem.button().setAction_(objc.selector(self.togglePopover_, signature=b"v@:@"))
            # The app is the master switch: while it's alive, terminal codex/claude (cx/cl) supervise
            # + auto-switch; when it's closed they run stock. Heartbeat is refreshed each usage poll.
            appalive.mark_alive(self.ctx.data_dir)
            self._buildPopover()
            self._startStateTimer()  # consent expires in 2m; the hidden usage poll takes 3m
            self._startUsageTimer()
            self._history_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                45.0, self, objc.selector(self.indexHistory_, signature=b"v@:@"), None, False)
            self._startUpdateChecks()
            try:
                NSWorkspace.sharedWorkspace().notificationCenter().addObserver_selector_name_object_(
                    self, objc.selector(self.systemDidWake_, signature=b"v@:@"),
                    NSWorkspaceDidWakeNotification, None)
            except Exception as exc:
                _log_exception(exc)
            try:
                # Tell an install helper that's waiting that this version came up: only then does
                # it delete the previous app it kept for putting back.
                from acctsw import updater
                updater.acknowledge(self.ctx.data_dir)
                updater.reconcile(self.ctx.data_dir)   # nothing is installing in a fresh process
            except Exception as exc:
                _log_exception(exc)
            # One-time cleanup of the retired "save credit" Headroom feature — off the main thread so a
            # config restore never blocks the menubar on launch. No-op once nothing remains.
            self.performSelectorInBackground_withObject_(
                objc.selector(self.recoverBg_, signature=b"v@:@"), None)
            # Make cx/cl work with no manual steps — having the app installed IS the install. Write the
            # wrappers + wire the shell rc (PATH + codex/claude aliases) on launch (idempotent), so
            # autoswitch works out of the box and a deleted rc block self-heals.
            self.performSelectorInBackground_withObject_(
                objc.selector(self.bootstrapBg_, signature=b"v@:@"), None)

        def systemDidWake_(self, _notification):
            try:
                for timer in (self._wake_poll_timer, self._wake_followup_timer):
                    if timer is not None:
                        timer.invalidate()
                self._wake_poll_timer = None
                self._wake_followup_timer = None
                self._wake_poll_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    WAKE_POLL_DELAY_SECONDS, self,
                    objc.selector(self.pollUsageAfterWake_, signature=b"v@:@"), None, False)
                self._wake_followup_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    WAKE_FOLLOWUP_SECONDS, self,
                    objc.selector(self.pollUsageAfterWake_, signature=b"v@:@"), None, False)
            except Exception as exc:
                _log_exception(exc)

        def pollUsageAfterWake_(self, _timer):
            if _timer is self._wake_poll_timer:
                self._wake_poll_timer = None
            elif _timer is self._wake_followup_timer:
                self._wake_followup_timer = None
            try:
                self.pollUsage_({"scope": "all"})
            except Exception as exc:
                _log_exception(exc)

        def bootstrapBg_(self, _arg):
            # Two responsibilities, two lifetimes:
            #  - bin wrappers: validate/heal EVERY launch (idempotent) so a wrapper an older build
            #    baked with a broken interpreter — e.g. system python3 + the frozen 3.11 zip, which
            #    crashed `claude auth login` with "can't find module 'encodings'" — gets corrected.
            #  - shell rc block: repair it whenever it is missing, unless the explicit setting says
            #    the user opted out. The sentinel is only the one-time welcome-notification marker.
            bootstrap_supervision(self.ctx, self._notify)
            # Refresh the popover after the background repair. A ready/usage reply may have raced and
            # rendered the pre-heal status; pushing a fresh snapshot makes the banner self-heal too.
            try:
                result = {"ok": True, "state": bridge.snapshot_state(self.ctx), "background": True}
                self.performSelectorOnMainThread_withObject_waitUntilDone_(
                    objc.selector(self.applyResult_, signature=b"v@:@"), result, False)
            except Exception as exc:
                _log_exception(exc)
                detail = str(exc).strip() or exc.__class__.__name__
                _bootstrap_notice(
                    self._notify,
                    "terminal supervision needs attention",
                    f"setup finished, but its status couldn't be refreshed: {detail}",
                )

        def applicationShouldTerminate_(self, _sender):
            """Single quit gate for BOTH the in-app quit button (terminate_) AND OS-level quit
            (Cmd-Q / Apple menu / logout). Nothing to tear down anymore (no proxy/routing) — just mark
            the app dead so terminal codex/claude revert to stock, and quit immediately."""
            appalive.mark_dead(self.ctx.data_dir)
            return NS_TERMINATE_NOW

        def recoverBg_(self, _arg):
            """On launch (background): clean up after the retired "save credit" Headroom feature. If an
            older build left provider routing injected in ~/.codex/~/.claude (or an orphaned proxy),
            strip/restore it once so plain codex/claude run directly. Idempotent; a no-op once nothing
            remains."""
            # Startup only: process grace waits and release walks belong off the main thread.
            # daemon_report gates GC on the same supervised-session check as launch promotion.
            try:
                from acctsw.codexhome import daemon_report
                daemon_report(self.ctx, fix=True)
            except Exception as exc:
                _log_exception(exc)
                pass                    # maintenance must never prevent the menubar from opening
            try:
                from acctsw import headroom
                if headroom.legacy_present(self.ctx):
                    headroom.cleanup_legacy(self.ctx)
            except Exception as exc:
                _log_exception(exc)
                pass

        @objc.python_method
        def _buildPopover(self):
            cfg = WKWebViewConfiguration.alloc().init()
            ucc = WKUserContentController.alloc().init()
            ucc.addScriptMessageHandler_name_(self, "agl")
            cfg.setUserContentController_(ucc)
            self.webview = WKWebView.alloc().initWithFrame_configuration_(NSMakeRect(0, 0, 376, 220), cfg)
            self.webview.setNavigationDelegate_(self)
            self._loadWebPage()
            vc = NSViewController.alloc().init()
            vc.setView_(self.webview)
            self.popover = NSPopover.alloc().init()
            self.popover.setDelegate_(self)
            self.popover.setContentViewController_(vc)
            self.popover.setContentSize_(NSMakeSize(376, 220))  # match the 376px popover width
            self.popover.setBehavior_(1)  # NSPopoverBehaviorTransient

        @objc.python_method
        def _loadWebPage(self):
            self.webview.loadFileURL_allowingReadAccessToURL_(
                NSURL.fileURLWithPath_(str(WEB_DIR / "index.html")),
                NSURL.fileURLWithPath_(str(WEB_DIR)))

        @objc.python_method
        def _reloadWebPage(self):
            at = time.monotonic()
            self._web_reload_times = [t for t in self._web_reload_times
                                      if at - t < WEB_RELOAD_WINDOW_S]
            if len(self._web_reload_times) >= WEB_RELOAD_LIMIT:
                NSLog("[agl web] reload limit reached; leaving page for later retry")
                if self.webview:
                    # The renderer may be broken; update only the independent fallback's text.
                    self.webview.evaluateJavaScript_completionHandler_(
                        '(() => { const text = document.querySelector(\'#root [role="alert"] p\'); '
                        'if (text) text.textContent = "still not drawing — try again in a minute"; })();',
                        None)
                return
            self._web_reload_times.append(at)
            self._loadWebPage()
            # Keep _web_failed until JS confirms a successful render. didFinishNavigation alone
            # says nothing about whether the page drew; every load sends ready for fresh state.

        def webViewWebContentProcessDidTerminate_(self, webview):
            self._web_failed = True
            NSLog("[agl web] web content process terminated")
            self._reloadWebPage()

        @objc.python_method
        def _setUsagePollInterval(self, interval):
            """Run one coalesced usage poll on the cadence appropriate for popover visibility."""
            if self._usage_timer is not None and self._usage_interval == interval:
                return
            if self._usage_timer is not None:
                self._usage_timer.invalidate()
                self._usage_timer = None
            self._usage_interval = interval
            self._usage_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                interval, self, objc.selector(self.pollUsage_, signature=b"v@:@"), None, True)

        @objc.python_method
        def _startUsageTimer(self):
            self._setUsagePollInterval(usage_poll_interval(False))
            self.pollUsage_(None)  # don't wait 180s for the first usage read

        def indexHistory_(self, timer):
            if not self._history_timer_repeating:
                self._history_timer.invalidate()
                self._history_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    600.0, self, objc.selector(self.indexHistory_, signature=b"v@:@"), None, True)
                self._history_timer_repeating = True
            if not self._history_index_inflight:
                self._history_index_inflight = True
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.indexHistoryBg_, signature=b"v@:@"), None)

        def indexHistoryBg_(self, unused):
            try:
                index = tokenlog
                if index is None:
                    from acctsw import tokenlog as index
                index.refresh(self.ctx, budget_s=20.0)
            except Exception as exc:
                _log_exception(exc)
            finally:
                self.performSelectorOnMainThread_withObject_waitUntilDone_(
                    objc.selector(self.finishIndexHistory_, signature=b"v@:@"), None, False)

        def finishIndexHistory_(self, unused):
            self._history_index_inflight = False

        # --- actions ------------------------------------------------------------------------
        def togglePopover_(self, sender):
            if self.popover.isShown():
                self._setWebVisible(False)
                self.popover.performClose_(sender)
            else:
                if getattr(self, "_web_failed", False):
                    self._reloadWebPage()
                btn = self.statusItem.button()
                self.popover.showRelativeToRect_ofView_preferredEdge_(btn.bounds(), btn, 1)
                self._setWebVisible(True)
                self._startStateTimer()
                self._setUsagePollInterval(usage_poll_interval(True))
                self.pollUsage_(None)  # refresh usage each time the popover opens (cache-guarded)

        def popoverDidClose_(self, _notification):
            # Transient popovers also close when the user clicks elsewhere, bypassing togglePopover_.
            self._setWebVisible(False)
            self._setUsagePollInterval(usage_poll_interval(False))
            # A late notification after a quick reopen must not wipe what's on screen.
            if self.webview and not self.popover.isShown():
                self.webview.evaluateJavaScript_completionHandler_(
                    "window.AGL && window.AGL.closed && window.AGL.closed();", None)

        @objc.python_method
        def _startStateTimer(self):
            if self._state_timer is not None:
                return
            self._state_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                STATE_POLL_SECONDS, self, objc.selector(self.pollState_, signature=b"v@:@"), None, True)
            self.pollState_(None)

        @objc.python_method
        def _stateSignature(self):
            """What "the state changed" means for the popover, cheaply (no network, no subprocess).

            state.json's monotonic ``rev`` covers seat/usage/limit writes — but NOT a session
            starting or ending: mark_session/clear_session write their own heartbeat file and a
            launch on the already-active seat saves no state at all. Without the heartbeat mtimes
            here, the live-session dot would lag by up to a full usage poll (180s), which is the
            exact staleness this timer exists to remove.
            """
            try:
                rev = int(self.ctx.load_state().data.get("rev", 0))
            except Exception as exc:
                _log_exception(exc)
                return None
            beats = []
            for tool in TOOLS:
                try:
                    beats.append(session.session_mtime_ns(self.ctx.data_dir, tool))
                except Exception as exc:
                    _log_exception(exc)
                    beats.append(0)
            return (rev, tuple(beats))

        def pollState_(self, _timer):
            """Notice state.json / session writes even when the popover is hidden.

            The bridge checks Claude item bytes in a coalesced background worker each 3s tick;
            only changed bytes require profile HTTP. Status itself still only reads local state."""
            if not self._claude_sync_inflight:
                self._claude_sync_inflight = True
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.syncClaudeBg_, signature=b"v@:@"), None)
            sig = self._stateSignature()
            if sig is None or sig == self._last_state_sig:
                return
            self._last_state_sig = sig
            result = dict(bridge.handle(self.ctx, {"action": "status"}))
            result["background"] = True
            self.applyResult_(result)

        def syncClaudeBg_(self, _request):
            try:
                bridge.handle(self.ctx, {"action": "claude_sync"})
            finally:
                self._claude_sync_inflight = False

        def pollUsage_(self, _timer):
            # Run the network refresh OFF the main thread so the menubar UI never freezes.  A slow
            # Claude auth-status/usage request can overlap an open-popover 30s tick; one in-flight
            # poll is enough because bridge/usage refreshes every provider together.
            if self._usage_poll_inflight:
                # A just-switched active seat needs its own forced read; retain that request after
                # the ordinary in-flight poll finishes instead of silently dropping it.
                if isinstance(_timer, dict) and _timer.get("force"):
                    self._pending_usage_request = dict(_timer)
                elif (isinstance(_timer, dict) and _timer.get("scope") == "all"
                      and self._pending_usage_request is None):
                    # A delayed wake sweep must survive an overlapping poll. Forced/targeted
                    # follow-ups retain priority over this ordinary all-seat request.
                    self._pending_usage_request = dict(_timer)
                return
            self._usage_poll_inflight = True
            self.performSelectorInBackground_withObject_(
                objc.selector(self.pollBg_, signature=b"v@:@"), _timer)

        def pollBg_(self, request):
            try:
                appalive.mark_alive(self.ctx.data_dir)   # refresh heartbeat so a spurious removal self-heals within one poll
                if not isinstance(request, dict):
                    visible = self._usage_interval == USAGE_POLL_OPEN_SECONDS
                    scope = usage_poll_scope(visible, self._last_all_usage_poll, at=time.monotonic())
                    request = {"scope": scope}
                if request.get("scope") == "all":
                    self._last_all_usage_poll = time.monotonic()
                result = dict(bridge.handle(self.ctx, {"action": "usage", **request}))
            except Exception as exc:
                _log_exception(exc)
                detail = str(exc).strip() or exc.__class__.__name__
                result = {"ok": False, "error": f"couldn't refresh usage: {detail}"}
            result["background"] = True   # the JS must not toast a transient poll error over the UI
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.finishUsagePoll_, signature=b"v@:@"), result, False)

        def finishUsagePoll_(self, result):
            self._usage_poll_inflight = False
            self.applyResult_(result)
            # Raised once each by the engine (deduped in persisted state, notify setting applied).
            for notice in result.get("signin_notices") or []:
                self._notify(notice["title"], notice["text"])
            handoff = result.get("auto_switch") or {}
            if handoff.get("status") == "switched":
                notify_on = ((result.get("state") or {}).get("settings") or {}).get("notify", True)
                if notify_on:
                    self._notify(
                        f"switched {handoff.get('tool')} ✨",
                        f"{handoff.get('from')} hit its usage limit — {handoff.get('to')} is on now",
                    )
                self._restartCodexAfterSwap_(handoff.get("tool"))
                # The new active credentials have just landed.  Prime its card rather than making
                # the person wait for the next visible/hidden cadence.
                tool, email = handoff.get("tool"), handoff.get("to")
                if tool and email:
                    self.pollUsage_({"scope": "active", "tool": tool, "only": email,
                                     "force": True})
            elif handoff.get("status") == "failed" and handoff.get("error"):
                key = (handoff.get("tool"), handoff.get("from"), handoff.get("to"), handoff["error"])
                if key not in self._auto_handoff_warnings:
                    self._auto_handoff_warnings.add(key)
                    self._notify("couldn't switch automatically", handoff["error"])
            pending = self._pending_usage_request
            self._pending_usage_request = None
            if pending is not None:
                self.pollUsage_(pending)

        @objc.python_method
        def _credDigest(self, tool):
            # Claude seats use per-home credential items; there is no stock Keychain item to
            # baseline against. Return None so the sign-in guard is skipped for Claude (step 4).
            if tool == "claude":
                return None
            import hashlib
            blob = self.ctx.cred[tool].get_live()
            return hashlib.sha256(blob.encode()).hexdigest() if blob else None

        @objc.python_method
        def _revealCodexAuth(self):
            """Reveal ~/.codex/auth.json in Finder (or its folder if the file isn't there yet) as a
            helper for the paste flow. Best-effort, non-blocking; any failure is swallowed — revealing
            a file must never surface an error or beachball the app."""
            import subprocess
            from acctsw.procenv import harden_env
            try:
                path = self.ctx.cred["codex"].auth_path
                if path.exists():
                    subprocess.Popen(["open", "-R", str(path)], env=harden_env())
                elif path.parent.exists():
                    subprocess.Popen(["open", str(path.parent)], env=harden_env())
            except Exception as exc:
                _log_exception(exc)
                pass

        def loginBg_(self, msg):
            # sync-back-before-login (invariant) + launch the official flow in Terminal, off the main
            # thread. Everything is inside the try so ANY startup failure (the absolute py2app import,
            # command resolution, the launch) surfaces as one correlated error and drops the baseline.
            tool = msg["tool"]
            op = msg.get("_op")
            try:
                # The startup bootstrap also exposes this package in source-linked alias builds.
                # prepare_then_login resolves this app's engine and launches isolated sign-in
                # via `open` — no AppleEvents/Automation permission.
                from app.terminal import prepare_then_login
                prepare_then_login(self.ctx, tool, seat=msg.get("email"), name=msg.get("name"))
            except Exception as e:
                _log_exception(e)
                # Launch failed. If a NEWER login for this tool has since superseded us (op identity),
                # this failure is stale — the user restarted, so stay silent: pushing it would send
                # the restarted same-tool flow back to details and toast over it. Only the current
                # attempt reports, drops its own baseline, and returns THIS flow to details.
                cur = self._login_baseline.get(tool)
                if cur is None or cur[0] != op:
                    return
                self._login_baseline.pop(tool, None)
                # Surface the specific reason (e.g. "can't find the codex command — install codex
                # first…") instead of a generic line, so a missing CLI or a failed launch is actionable.
                error = str(e).strip() or "couldn't open the sign-in — try again"
                result = {"ok": False, "add_op": True, "tool": tool, "error": error}
                self.performSelectorOnMainThread_withObject_waitUntilDone_(
                    objc.selector(self.applyResult_, signature=b"v@:@"), result, False)
                return
            # Success: the connecting step is already shown optimistically; just nudge the user. The
            # notification must fire on the main thread.
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.loginNudge_, signature=b"v@:@"), None, False)

        def loginNudge_(self, _arg):
            self._notify("finish signing in", "your seat will be saved automatically 🎟️")

        def addBg_(self, msg):
            # `paste`/`snapshot` verify creds against the provider (Claude shells out / hits the
            # network), so run them off the main thread — a synchronous handle() would beachball the
            # app behind the add-seat "saving your seat…" spinner. ctx.locked() serialises the poll.
            # Guard: an unexpected raise here would otherwise leave the user stuck on the spinner with
            # nothing pushed back — turn it into a friendly error the connecting step can act on.
            tool = msg.get("tool")
            try:
                if msg.get("action") == "snapshot":
                    base = self._login_baseline.get(tool)   # (op, digest)
                    # Claude has no stock Keychain item to baseline against (step 4); skip the
                    # unchanged-creds guard. For Codex, _credDigest returns a real hash or None.
                    if (tool != "claude" and base is not None
                            and self._credDigest(tool) == base[1]):
                        # Live creds are unchanged since the login launched → the browser sign-in
                        # isn't finished. Snapshotting now would just re-add the OUTGOING seat.
                        result = {"ok": False, "add_op": True, "tool": tool,
                                  "error": "finish signing in first, then save your seat"}
                        self.performSelectorOnMainThread_withObject_waitUntilDone_(
                            objc.selector(self.applyResult_, signature=b"v@:@"), result, False)
                        return
                result = dict(bridge.handle(self.ctx, dict(msg)))
                if result.get("ok") and msg.get("action") == "snapshot":
                    self._login_baseline.pop(tool, None)   # consumed — a real add completed
            except Exception as exc:
                _log_exception(exc)
                result = {"ok": False, "error": "something went wrong saving that seat"}
            # Tag it as an add-op reply FOR THIS TOOL. The JS reducer uses both to attribute the reply
            # to the right flow (vs. a poll error, or a late reply from another tool's abandoned add).
            result["add_op"] = True
            result["tool"] = tool
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.applyResult_, signature=b"v@:@"), result, False)

        def applyResult_(self, result):
            if result.get("ok") and result.get("usage_export"):
                NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(
                    [NSURL.fileURLWithPath_(result["usage_export"]["path"])])
            self._pushResult(result)
            self._updateDot(result.get("state"))
            self._notifyAccountWarnings(result)
            self._notifyEngineWarnings(result)
            # A backgrounded add still deserves the "seat added" nudge the main path fires. The notify
            # flag is already in the result's own snapshot — no need to re-read state from disk.
            notify_on = ((result.get("state") or {}).get("settings") or {}).get("notify", True)
            if result.get("add_op") and result.get("added") and result.get("ok") and notify_on:
                self._notify("seat saved ✨", "your seat's on the floor")

        @objc.python_method
        def _restartCodexAfterSwap_(self, tool):
            """Gracefully restart Codex after a successful Codex handoff when requested.

            Claude reads Keychain credentials live, so it is intentionally excluded.  This never
            force-terminates Codex: an unsuccessful normal quit is surfaced and no launch is tried
            against the still-running process.  The pending flag coalesces duplicate poll replies.
            """
            if tool != "codex" or self._codex_restart_pending:
                return
            try:
                enabled = bool(self.ctx.load_state().settings().get("restart_app", False))
            except Exception as exc:
                _log_exception(exc)
                enabled = False
            if not enabled:
                return
            try:
                was_running, error = request_codex_restart(
                    NSWorkspace.sharedWorkspace().runningApplications()
                )
            except Exception as exc:
                _log_exception(exc)
                was_running = False
                error = str(exc).strip() or exc.__class__.__name__
            if error:
                self._notify("couldn't restart Codex", error)
                return
            if not was_running:
                # This is a restart option, not a request to start a desktop app the user left
                # closed.  The CLI/menubar credentials were still switched successfully.
                return
            self._codex_restart_pending = True
            # `terminate()` is asynchronous. Poll the running-app list until it has actually
            # exited; `open -a` while the old process still exists merely activates it, then
            # leaves no replacement when it later finishes quitting.
            self._codex_restart_attempts = 0
            self._codex_restart_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                0.25, self, objc.selector(self.waitForCodexExit_, signature=b"v@:@"), None, True)

        def waitForCodexExit_(self, timer):
            self._codex_restart_attempts += 1
            try:
                still_running = any(
                    _codex_desktop_app(app)
                    for app in NSWorkspace.sharedWorkspace().runningApplications()
                )
            except Exception as exc:
                _log_exception(exc)
                timer.invalidate()
                self._codex_restart_timer = None
                self._codex_restart_pending = False
                detail = str(exc).strip() or exc.__class__.__name__
                self._notify("couldn't restart Codex", f"couldn't confirm it exited: {detail}")
                return
            if still_running and self._codex_restart_attempts < 40:  # ten seconds, never force-kill
                return
            timer.invalidate()
            self._codex_restart_timer = None
            if still_running:
                self._codex_restart_pending = False
                self._notify("couldn't restart Codex", "Codex did not quit within 10 seconds")
                return
            self.launchCodexAfterSwap_(None)

        def launchCodexAfterSwap_(self, _timer):
            # `open` is a short subprocess but still belongs off AppKit's main thread.  Its result
            # is returned to the main thread so an unavailable/misnamed app is never silent.
            self.performSelectorInBackground_withObject_(
                objc.selector(self.launchCodexBg_, signature=b"v@:@"), None)

        def launchCodexBg_(self, _arg):
            error = launch_codex_desktop()
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.finishCodexLaunch_, signature=b"v@:@"), error or "", False)

        def finishCodexLaunch_(self, error):
            self._codex_restart_pending = False
            if error:
                self._notify("couldn't restart Codex", error)

        @objc.python_method
        def _notifyAccountWarnings(self, result):
            """Toast each shared-account warning ONCE per session — the user needs to know two seats
            are secretly the same account (no real headroom). Keyed on the exact message so a new or
            changed warning re-notifies. The warning also rides `status --json`; the toast is the
            in-app surface today (a persistent popover banner is a follow-up). Warnings live under the
            nested state payload (bridge returns {ok, state}), same level as the dot."""
            for w in ((result.get("state") or {}).get("warnings") or []):
                if w not in self._acctWarned:
                    self._acctWarned.add(w)
                    self._notify("heads up — seats share one account", w)

        @objc.python_method
        def _notifyEngineWarnings(self, result):
            """Toast each app/engine drift warning ONCE per session. A terminal on an older engine
            shares this app's store and can sign every session out, so it must not wait for the
            popover to be opened; the persistent banner (render.mjs engineBanner) carries the fix."""
            for w in ((result.get("state") or {}).get("engine_warnings") or []):
                should_notify, new_ids = engine_warning_toast(w, self._engineWarned)
                if should_notify:
                    self._engineWarned.update(new_ids)
                    text = w["text"]
                    self._notify("heads up — terminals run an older engine"
                                 if w.get("kind") != "app" else "AI Guest List is out of date", text)

        # --- JS → Python (WKScriptMessageHandler) -------------------------------------------
        def userContentController_didReceiveScriptMessage_(self, _ucc, message):
            try:
                msg = dict(message.body())
            except Exception as exc:
                _log_exception(exc)
                return
            action = msg.get("action")
            if action == "client_error":
                self._web_failed = True
                NSLog("[agl web] client_error: %@", _client_error_message(msg.get("message")))
                return
            if action == "client_health":
                self._web_failed = msg.get("ok") is not True
                # A reloaded hidden webview starts with no countdown timer. Restore visibility
                # after it can receive JS, including recovery while the popover is still open.
                if not self._web_failed:
                    self._setWebVisible(bool(self.popover and self.popover.isShown()))
                return
            if action == "reload":
                self._web_failed = True
                self._reloadWebPage()
                return
            if action == "resize":
                resize_popover(self.popover, msg.get("height"), NSMakeSize)
                return
            if action == "quit":
                NSApplication.sharedApplication().terminate_(self)
                return
            if action == "key_pricing":
                url = KEY_PRICING_URLS.get(msg.get("provider"))
                if url:
                    NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(url))
                return
            if action in bridge.KEY_ACTIONS:
                # Catalog fetches, validation, Keychain and flock waits belong off AppKit's thread.
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.keyBg_, signature=b"v@:@"), msg)
                return
            if action == "login":
                # Give each login an op id so a late failure from an abandoned attempt can only drop
                # ITS OWN baseline, not a newer one for the same tool.
                self._login_seq += 1
                op = self._login_seq
                # Baseline the OUTGOING live creds NOW — before anything can rewrite them — so a "save
                # my seat" tapped before sign-in completes (creds unchanged) is rejected instead of
                # silently re-adding the old seat. (sync_back doesn't change live creds, so capturing
                # here == capturing just before launch.) Reading creds is a quick, lock-free read.
                from acctsw.keychain import KeychainError
                try:
                    digest = self._credDigest(msg["tool"])
                except (KeychainError, OSError):
                    self._pushResult({"ok": False, "add_op": True, "tool": msg["tool"],
                                      "error": "couldn't read the current login; unlock Keychain and try again"})
                    return
                self._login_baseline[msg["tool"]] = (op, digest)
                # Off the main thread: prepare_then_login holds ctx.locked() and spawns `open` to launch
                # the sign-in terminal — on the main thread it would beachball behind a usage poll
                # holding the same lock.
                m = dict(msg); m["_op"] = op
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.loginBg_, signature=b"v@:@"), m)
                return
            if action == "reveal":
                # Reveal ~/.codex/auth.json in Finder (helper for the paste flow). OS-level, so it's
                # handled natively rather than via the bridge. Fire-and-forget so it can't block the UI.
                self._revealCodexAuth()
                return
            if action in ("paste", "snapshot", "import_current"):
                # off the main thread (see addBg_) — paste/snapshot verify creds against the provider
                # (Claude shells out / hits the network); import_current does a keychain snapshot. All
                # run behind the connecting spinner and would otherwise beachball the app.
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.addBg_, signature=b"v@:@"), msg)
                return

            if action == "adopt_engine":
                # Probes the existing wrapper (a subprocess) before replacing it; keep AppKit free.
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.adoptEngineBg_, signature=b"v@:@"), msg)
                return
            if action == "update_check":
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.updateCheckBg_, signature=b"v@:@"), msg)
                return
            if action == "update_install":
                if not self._update_inflight:   # the page guards too; this one can't be raced
                    self._update_inflight = True
                    self.performSelectorInBackground_withObject_(
                        objc.selector(self.updateInstallBg_, signature=b"v@:@"), msg)
                return
            if action == "update_notes":
                self._openUpdateNotes()
                return
            if action == "switch":
                # Claude identity can take seconds; keep paints and usage updates responsive.
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.switchBg_, signature=b"v@:@"), msg)
                return
            if action == "usage_history":
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.usageHistoryBg_, signature=b"v@:@"), msg)
                return
            if action == "usage_export":
                self.performSelectorInBackground_withObject_(
                    objc.selector(self.usageExportBg_, signature=b"v@:@"), msg)
                return
            result = bridge.handle(self.ctx, msg)
            if action == "dot":
                self._updateDot(result.get("state"))
                return
            self._pushResult(result)
            self._updateDot(result.get("state"))

        def keyBg_(self, msg):
            try:
                result = dict(bridge.handle(self.ctx, dict(msg)))
                if result.get("ok") and result.get("key_terminal"):
                    from app.terminal import open_key_terminal
                    open_key_terminal(self.ctx, result["key_terminal"])
                    result["message"] = "your key terminal is opening — approval happens before paid use"
            except Exception as exc:
                _log_exception(exc, msg.get("secret") if isinstance(msg.get("secret"), str) else "")
                # Provider exceptions can echo a credential, so raw text is still never
                # forwarded wholesale. But collapsing everything into "try again" left the app
                # unable to say why anything failed — to the user or to us. Our own errors are
                # prose we wrote and are safe to show; for anything else only the exception's
                # class name is added, which cannot contain a credential. The result is then
                # redacted anyway, belt and braces.
                from acctsw.errors import AcctswError
                if isinstance(exc, (AcctswError, RuntimeError)):
                    reason = str(exc).strip()
                elif isinstance(exc, ModuleNotFoundError) and exc.name:
                    # The missing module's name is the whole diagnosis and cannot carry a
                    # credential. Without it this reads as "something is missing, good luck".
                    reason = f"missing module {exc.name}"
                else:
                    reason = f"unexpected {type(exc).__name__}"
                secret = msg.get("secret")
                result = bridge._redact_key(
                    {"ok": False,
                     "error": f"couldn't complete that key request — {reason or type(exc).__name__}"},
                    secret if isinstance(secret, str) else "")
            result["key_action"] = msg.get("action")
            result["key_request_id"] = msg.get("key_request_id")
            result["key_target_id"] = msg.get("id")
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.applyResult_, signature=b"v@:@"), result, False)

        # --- in-app updates -------------------------------------------------------------------
        # App checks are automatic and quiet; app installs require a click. The same timer also
        # starts optional CLI maintenance, which owns its worker and six-hour throttle. The engine
        # (acctsw.updater) validates the manifest, downloads and verifies the signed app; this side
        # only knows where the running bundle lives and how to hand over to the install helper.
        @objc.python_method
        def _startUpdateChecks(self):
            # Soon after launch, then a few times a day; the engine throttles to one real request
            # every 20 hours, so these are cheap no-ops in between.
            self.performSelector_withObject_afterDelay_(
                objc.selector(self.autoUpdateCheck_, signature=b"v@:@"), None, UPDATE_FIRST_CHECK_S)
            self._update_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                UPDATE_CHECK_EVERY_S, self, objc.selector(self.autoUpdateCheck_, signature=b"v@:@"),
                None, True)

        def autoUpdateCheck_(self, _sender):
            from acctsw import toolupdate
            toolupdate.start_updates(self.ctx, notify=lambda text: self._notify("AI Guest List", text))
            self.performSelectorInBackground_withObject_(
                objc.selector(self.updateCheckBg_, signature=b"v@:@"), {"background": True})

        def updateCheckBg_(self, msg):
            msg = dict(msg or {})
            try:
                result = dict(bridge.handle(self.ctx, {"action": "update_check",
                                                       "force": bool(msg.get("force"))}))
            except Exception as exc:
                _log_exception(exc)
                result = {"ok": False, "update_check": {"ok": False, "error": "unexpected error"}}
            if msg.get("background"):
                result.pop("update_check", None)   # a quiet check only refreshes the line
                result["background"] = True
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.applyResult_, signature=b"v@:@"), result, False)

        @objc.python_method
        def _pushUpdateState(self):
            """The page takes only snapshots with a newer state revision, and update progress lives
            outside state.json: bump the revision so each phase reaches the popover."""
            try:
                with self.ctx.locked():
                    self.ctx.load_state().save()
                result = dict(bridge.handle(self.ctx, {"action": "status"}))
            except Exception as exc:
                _log_exception(exc)
                return
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.applyResult_, signature=b"v@:@"), result, False)

        def updateInstallBg_(self, _msg):
            from acctsw import updater
            data_dir = Path(self.ctx.data_dir)
            quitting = False
            try:
                target = Path(str(NSBundle.mainBundle().bundlePath()))
                # Find out before downloading anything whether this copy can be replaced in place.
                if target.suffix != ".app" or "AppTranslocation" in target.parts:
                    raise updater.UpdateError("can't update in place: open the app from Applications")
                if not os.access(target.parent, os.W_OK):
                    raise updater.UpdateError(f"can't update in place: {target.parent} isn't writable")
                resources = Path(str(NSBundle.mainBundle().resourcePath()))
                requirement = updater.load_requirement([resources / "update-requirement.txt"])
                updater.set_phase(data_dir, "downloading")
                self._pushUpdateState()
                workdir = data_dir / "updates"
                workdir.mkdir(mode=0o700, exist_ok=True)
                staged = updater.prepare(data_dir, workdir=workdir, requirement=requirement,
                                         target_parent=target.parent)
                backup = target.parent / f".{target.stem}.previous-{os.getpid()}.app"
                from acctsw import __version__
                argv = updater.install_command(staged, target, os.getpid(), backup,
                                               ack=data_dir / updater.ACK_FILE,
                                               expected_current=__version__,
                                               requirement=requirement)
                updater.set_phase(data_dir, "installing")
                self._pushUpdateState()
                # The helper outlives this process: keep what it says, or a failed restore is silent.
                log = open(data_dir / "update-helper.log", "ab")
                try:
                    spawn_update_helper(argv, log)
                finally:
                    log.close()
                quitting = True
                # The helper waits for this process to exit, swaps the bundle and reopens it.
                self.performSelectorOnMainThread_withObject_waitUntilDone_(
                    objc.selector(self.quitForUpdate_, signature=b"v@:@"), None, False)
            except updater.UpdateError as exc:
                updater.set_phase(data_dir, "failed", str(exc))
                self._pushUpdateState()
            except Exception as exc:
                _log_exception(exc)
                updater.set_phase(data_dir, "failed", "unexpected error")
                self._pushUpdateState()
            finally:
                if not quitting:
                    self._update_inflight = False

        def quitForUpdate_(self, _sender):
            NSApplication.sharedApplication().terminate_(self)

        @objc.python_method
        def _openUpdateNotes(self):
            from acctsw import updater
            known = updater.status(self.ctx.data_dir) or {}
            url = known.get("notes_url")
            # Only the release page of a validated manifest, never a URL from the page itself.
            if isinstance(url, str) and url.startswith(f"{updater.REPO_URL}/releases/tag/v"):
                NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(url))

        def adoptEngineBg_(self, msg):
            try:
                result = dict(bridge.handle(self.ctx, msg))
            except Exception as exc:
                _log_exception(exc)
                result = {"ok": False, "error": str(exc).strip() or exc.__class__.__name__}
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.applyResult_, signature=b"v@:@"), result, False)

        def usageHistoryBg_(self, msg):
            try:
                result = dict(bridge.handle(self.ctx, msg))
            except Exception:
                result = {"ok": False, "usage_history_error": "Could not read usage history"}
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.applyResult_, signature=b"v@:@"), result, False)

        def usageExportBg_(self, msg):
            try:
                result = dict(bridge.handle(self.ctx, {"action": "usage_export",
                                                     "directory": str(Path.home() / "Downloads")}))
            except Exception:
                result = {"ok": False, "usage_export_error": "Could not export usage"}
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.applyResult_, signature=b"v@:@"), result, False)

        def switchBg_(self, msg):
            try:
                result = dict(bridge.handle(self.ctx, msg))
            except Exception as exc:
                _log_exception(exc)
                result = {"ok": False, "error": str(exc).strip() or exc.__class__.__name__}
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.finishSwitch_, signature=b"v@:@"), [msg, result], False)

        def finishSwitch_(self, response):
            msg, result = response
            self.applyResult_(result)
            if result.get("ok") and self.ctx.load_state().settings().get("notify", True):
                self._notify("just switched you ✨", "your seat's on the floor")
            if result.get("ok"):
                self._restartCodexAfterSwap_(msg.get("tool"))
                # A manual switch is equally entitled to a current card; if a background sweep is
                # still running this is retained as the one coalesced follow-up request.
                self.pollUsage_({"scope": "active", "tool": msg.get("tool"),
                                 "only": msg.get("email"), "force": True})

        # --- helpers ------------------------------------------------------------------------
        @objc.python_method
        def _pushResult(self, result):
            self._key_notices.deliver(result.get("state"), self._notify)
            # Deliberately does NOT stamp _last_state_sig: this runs for pushes from other paths
            # (the usage poll, a user action) whose state may already be older than what is on disk.
            # Stamping here could swallow a change; the state timer records its OWN signature before
            # it pushes, so the worst case is one redundant, network-free re-render.
            if self.webview:
                self.webview.evaluateJavaScript_completionHandler_(
                    f"window.AGL.result({json.dumps(result)});", None)

        @objc.python_method
        def _setWebVisible(self, visible):
            if self.webview:
                flag = "true" if visible else "false"
                self.webview.evaluateJavaScript_completionHandler_(
                    f"window.AGL && window.AGL.setVisible({flag});", None)

        @objc.python_method
        def _updateDot(self, state):
            if not state:
                return
            self._setBarDoor(state.get("door", "open"))

        @objc.python_method
        def _setBarDoor(self, door):
            """Set the bar mark to the open/shut door — SF Symbol (template) when available, emoji
            fallback otherwise. Swaps live with availability."""
            btn = self.statusItem.button()
            img = None
            name = DOOR_SYMBOL.get(door)
            if name and hasattr(NSImage, "imageWithSystemSymbolName_accessibilityDescription_"):
                img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(
                    name, "a model's free" if door == "open" else "every seat is resting")
            if img is not None:
                img.setTemplate_(True)
                btn.setTitle_("")
                btn.setImage_(img)
            else:
                btn.setImage_(None)
                btn.setTitle_(DOOR_EMOJI.get(door, "🎟️"))

        @objc.python_method
        def _notify(self, title, text):
            # Always deliver on the main thread — _notify is called from background poll threads too,
            # and AppKit/NSUserNotification UI off-main can silently drop or assert.
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                objc.selector(self.notifyMain_, signature=b"v@:@"), [title, text], False)

        def notifyMain_(self, pair):
            n = NSUserNotification.alloc().init()
            n.setTitle_(pair[0])
            n.setInformativeText_(pair[1])
            NSUserNotificationCenter.defaultUserNotificationCenter().deliverNotification_(n)


def _migrate_claude_in_background(ctx) -> None:
    """Once per install: drop the Claude token copies older versions kept (claude auth status runs
    per seat, so never on the main thread)."""
    import threading
    from acctsw import claudemigrate

    def work():
        try:
            claudemigrate.run(ctx)
        except Exception as exc:
            logging.getLogger(__name__).warning("Claude migration failed (%s)", type(exc).__name__)

    if not claudemigrate.done(ctx):
        threading.Thread(target=work, name="claude-migrate", daemon=True).start()


def main() -> int:
    shed_seat_env(os.environ)
    if objc is None:
        print("pyobjc not installed; run `pip install '.[app]'`", file=sys.stderr)
        return 1
    if "--check-app" in sys.argv[1:]:
        # Exercise the native app entrypoint in packaging checks without starting polling,
        # changing shell setup, or opening any account credentials.
        from app.terminal import open_key_terminal, prepare_then_login
        from app.menubar import usage_poll_interval, usage_poll_scope, KeySwitchNotices
        import app.terminal
        import app.menubar
        assert callable(open_key_terminal) and callable(prepare_then_login)
        assert usage_poll_interval(True) < usage_poll_interval(False)
        assert usage_poll_scope(False, 0, at=1) == "all"
        assert not KeySwitchNotices().seen
        bundle = NSBundle.mainBundle()
        info = bundle.infoDictionary()
        icon_name = str(info.get("CFBundleIconFile") or "")
        icon_path = Path(str(bundle.resourcePath())) / icon_name
        icon = NSImage.alloc().initWithContentsOfFile_(str(icon_path)) if icon_name else None
        print(json.dumps({
            "bundle_identifier": str(bundle.bundleIdentifier() or ""),
            "bundle_name": str(info.get("CFBundleName") or ""),
            "icon_path": str(icon_path),
            # Decode the icon without isValid(), which asks WindowServer to choose a display
            # representation and aborts in a headless/sandboxed smoke process.
            "icon_valid": bool(icon and any(rep.pixelsWide() > 0 and rep.pixelsHigh() > 0
                                            for rep in icon.representations())),
            "python": sys.executable,
            "engine_file": str(Path(bridge.__file__)),
            "terminal_file": app.terminal.__file__,
            "menubar_file": app.menubar.__file__,
            "main_file": __file__,
        }), flush=True)
        return 0
    # A GUI launch gives us only launchd's minimal PATH; add the dirs where claude/codex/node live
    # BEFORE resolving them, or the app can't run the CLIs (identify a login → seat, poll usage).
    hydrate_path()
    ctx = Context.default()
    ctx.ensure_dirs()
    _migrate_claude_in_background(ctx)
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # menubar only, no dock icon
    delegate = AGLDelegate.alloc().initWithContext_(ctx)
    app.setDelegate_(delegate)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
