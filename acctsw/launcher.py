"""Supervised launcher: run an agent, auto-switch on usage limit, resume the same work.

Design (testability): the *decisions* (limit detection, what to do on a limit) are pure functions;
the messy PTY I/O is isolated behind an injectable ``spawn`` callable so ``run()`` is unit-tested
with a scripted fake child (no real PTY, no network).

Flow:
  1. pick a seat (prefer active; else available; else soonest-unlock + report) and switch to it
  2. spawn the agent under a PTY, teeing output while a TICK_INTERVAL_S heartbeat polls the
     STRUCTURED signals beside it — the child's own rollout JSONL (codex writes its rate-limit
     windows and the server's error code there) and the engine state file (another process, e.g.
     the menubar's usage poll, can rest the seat we are running on while we hold no lock)
  3. on any confirmed signal: DECIDE BEFORE KILLING — while the child is still running, stamp the
     seat, choose a different seat, and check the switch budget. Only when all three pass do we
     stop, commit that exact hop, and relaunch with RESUME; unverifiable signals and confirmed
     limits with nowhere to land leave the live session alone
  4. on normal exit: sync-back the (refreshed) creds and return the child's exit status

Authority order for "this seat is out" (highest first) — banner strings are the WEAKEST evidence
and never decide anything on their own when something better is available:
  1. the child's rollout JSONL (``rollout.RolloutWatcher``): the tool's own structured record,
     carrying the server's error code and the real reset time
  2. the usage endpoint's authoritative flags (``usage.snapshot_says_out`` / ``_is_limited``):
     ``allowed:false``, ``rate_limit_reached_type``, spend control, a window at 100%
  3. engine state: a seat rested by ANOTHER process with ``limit_source`` "usage"/"hard" (never our
     own weakest "reactive" guess) means hop now, mid-session
  4. stdout regexes: a HINT that triggers a probe, and a fallback only when nothing better exists
     (no rollout attached). A fresh structured "healthy" reading dismisses limit prose outright.
"""
from __future__ import annotations

from .util import email_key

import fcntl
import json
import logging
import os
import pty
import re
import select
import shutil
import signal
import sys
import termios
import threading
import time
import tty
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from uuid import uuid4

from . import codexexec, handoff, keyhome, keyseats, pricing, providers
from . import rollout
from . import session as session_mod
from . import usage as usage_mod
from . import appalive, enginerestart, toolupdate
from . import claudeusage, claudetranscript
from .context import Context
from .errors import AcctswError
from .procenv import harden_env
from .selection import Selection, choose, choose_key, pinned_key_eligible
from .session import active_session, clear_session, mark_session
from .switch import switch
from .util import iso, now, parse_iso

# A spawn function: (argv, on_output, on_tick=None, *, env=None) -> exit_status.
# ``env`` is passed ONLY for key children; existing subscription spawns keep their call contract.
#   on_output(chunk: bytes) -> bool ; returning True asks the supervisor to stop the child.
#   on_tick() -> bool           ; called about every TICK_INTERVAL_S, INDEPENDENTLY of output (a
#                                 silent child still has to be supervised); True also stops it.
SpawnFn = Callable[..., int]
Notifier = Callable[[str], None]

# Default cooldown when a limit is caught but no authoritative reset is known (owned by usage so
# its limit-flagging can share it; re-exported here for the handlers and existing callers/tests).
DEFAULT_COOLDOWN = usage_mod.DEFAULT_COOLDOWN
MAX_SWITCHES = 6      # safety bound on auto-relaunches within one `run`
HANDOVER_QUIET_S = 10.0     # a manual-click restart waits for this much silence on the child's PTY
                            # and transcript/subagent files: a running tool redraws its spinner
AUTO_CONTINUE_PROMPT = "continue"  # positional prompt appended to `claude --resume <id>` after a
                                   # limit- or auth-driven hop so the session continues automatically
CROSSING_POLL_S = 5.0       # while a business/personal question is open, a wait re-checks this often
TICK_INTERVAL_S = 2.0   # heartbeat for the structured signals (rollout JSONL + state file). Cheap
                        # by construction: one incremental read of an already-open path and one
                        # os.stat, so a silent child is still supervised without polling the network.
TICK_BLOCK_S = 60.0     # after a tick decision that could NOT stop the child (no landing seat), wait
                        # this long before re-deciding — a permanently rested seat must not re-run
                        # the whole decision (and its notifications) every TICK_INTERVAL_S.
MAX_FALSE_ALARMS = 3  # dismissed stdout matches per run before stdout scanning is switched OFF
                      # (supervision continues — only the untrustworthy signal is dropped)
PROBE_COOLDOWN_S = 30.0  # after a dismissed or inconclusive match, skip re-probing usage for this
                         # long: a TUI redraws the same prose every frame, and without a cooldown
                         # each redraw would force-hit the usage endpoint
RELOGIN_COOLDOWN_S = 600.0  # a signed-out Claude child is restarted on its SAME seat at most once
                           # per seat in this window; a banner that returns sooner means the restore
                           # did not take, so it goes down the ordinary dead-seat path instead
# A stdout limit-signal is dismissed as a false positive (model prose, not a real banner) when the
# usage endpoint says the active seat's busiest window is still below this (owned by usage, which
# uses the same bar to clear stale reactive flags; re-exported for _seat_confirmed_healthy/tests).
FALSE_ALARM_MAX_PCT = usage_mod.FALSE_ALARM_MAX_PCT
EXIT_GAVE_UP = 75     # EX_TEMPFAIL: distinguishes "we gave up / all limited" from a child failure
# How fresh a status-line recording must be to corroborate or dismiss a banner (seconds).
CLAUDE_READING_FRESH_S = 120.0
# A status-line recording confirms the seat is out when any window reaches this percentage.
CLAUDE_LIMIT_PCT = usage_mod.LIMIT_PCT          # 100.0
# A reading below this for every window dismisses the banner as a false positive.
CLAUDE_DISMISS_PCT = usage_mod.FALSE_ALARM_MAX_PCT  # 90.0

WAIT_ON_ALL_RESTING_ENV = "ACCTSW_WAIT_ON_ALL_RESTING"
_ENV_FALSE = frozenset({"0", "false", "no", "off"})
# A usage-limit exit is an ordinary POSITIVE failure code; a user abort is not. Signal deaths come
# back NEGATIVE (os.waitstatus_to_exitcode), and a tool that catches the signal exits 128+N — so the
# exit-time safety net skips both rather than pay a usage fetch (and delay teardown) on a Ctrl-C/kill.
_ABORT_EXITS = frozenset({129, 130, 131, 143})   # SIGHUP, SIGINT (Ctrl-C), SIGQUIT, SIGTERM

# Limit signals in the agents' output. This buffer ALSO carries the model's own generated prose —
# which, especially when THIS repo is the thing under development, routinely mentions "usage limit"
# and "out of credits" in passing. A false positive kills+restarts a healthy session, so every phrase
# here must be the tool's actual out-of-quota BANNER (committal wording), never a word the model can
# utter mid-sentence. Bare "usage limit" / "limit reached" / "out of credits" are intentionally NOT
# here for exactly this reason. A missed real limit is corroborated separately by the usage endpoint
# (handle_limit), so erring toward specificity here is safe.
_LIMIT_SHARED = [
    r"usage limit (?:reached|exceeded)",
    r"you[''`]?ve (?:hit|reached) your (?:usage )?limit",
    # A limit paired with a reset time IS a committal banner ("usage limit · resets 8pm",
    # "your limit will reset at …"), not mid-sentence prose. Requiring "reset(s)" close after the
    # word "limit" keeps benign mentions out ("approaching the recursion limit", "the cache resets
    # at midnight" — neither has both), and any false positive is still vetoed by the usage endpoint.
    r"\blimit\b[^.\n]{0,20}?\bresets?\b",
    r"rate[ -]?limit(?:ed| reached| exceeded)",
    r"too many requests",
]
LIMIT_PATTERNS = {
    # "out of credits" is real ChatGPT/Codex wording, but it's also exactly what the model narrates
    # about Codex — so it stays out of the CLAUDE list (a Claude session never emits it as a banner).
    "codex": [*_LIMIT_SHARED, r"out of (?:credits?|usage)"],
    # "5-hour limit" / "weekly limit" are Claude's OWN window-limit banners (e.g. a status line
    # "5-hour limit · resets 8pm" that omits "reached"). They're specific enough to rarely appear in
    # the model's prose, and the corroboration guard (handle_limit) vetoes any that slip through — so
    # we keep them loose here to catch the real banner regardless of its exact committal wording.
    "claude": [*_LIMIT_SHARED, r"5-?hour limit", r"weekly limit"],
}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# A transient SERVER-side throttle (HTTP 429/529 overload) is NOT the account's usage limit — Claude
# Code says so verbatim: "Server is temporarily limiting requests (not your usage limit) · Rate
# limited". Switching or resting a seat for a server blip is a false positive (the same class that
# killed healthy sessions), so an explicit disclaimer vetoes an otherwise-matching limit phrase.
_NOT_A_LIMIT = re.compile(r"not (?:your|a) usage limit|temporarily limiting requests", re.IGNORECASE)

# NOTE (deferred): Claude Code also prints a benign pre-limit WARNING ("Approaching your 5-hour limit")
# that trips the loose window patterns and, in the 90-100% band, the usage-probe corroboration cannot
# dismiss it (healthy requires < FALSE_ALARM_MAX_PCT). A text veto for it was attempted and removed:
# distinguishing the warning from a real hit in the ANSI-mangled rolling byte tail is not reliably
# doable by proximity heuristics (a fixed window either crosses a newline and masks a real reset-paired
# banner, or admits benign trailing text and misfires). This matches shipped behaviour and is best
# fixed with real Claude output samples in a focused change, not guessed at here.

# Auth-death signals (token revoked / signed out). DISTINCT from a usage limit: switching+resuming on
# the SAME seat can't help — the seat needs re-login — so we hop to a DIFFERENT seat. Kept to the
# tools' SPECIFIC error wording (not loose phrases like "sign in again") because this buffer also
# carries the model's own generated text; a loose match would kill a healthy session on benign output.
# Shared base + per-tool extras (one source of truth, so the common patterns can't drift apart).
_AUTH_DEAD_SHARED = [r"refresh token (?:was |is )?revoked", r"log ?out and sign in again"]
AUTH_DEAD_PATTERNS = {
    "codex": _AUTH_DEAD_SHARED,
    "claude": [*_AUTH_DEAD_SHARED, r"oauth token (?:has )?expired"],
}

# Claude Code's own "this process has no usable credential" banners all share one shape,
# "<reason> · (Please )?run /login": "Not logged in · Please run /login" (reply) and "… · Run /login"
# (status area), "Login expired · …" (Claude wiped the item's tokens after an invalid_grant), "OAuth
# token revoked · …", older builds' "Missing API key · Run /login". Unlike the patterns above it
# usually means the credential LOCATION this child reads is missing or unreadable (another tool
# rewrote or deleted the item, a race, a locked keychain), not that the account's tokens died — so
# it gets its own remedy first (restore the seat's login, restart on the same seat; see run()).
# The model can quote this wording, so the match is the banner's SHAPE, not its words: a short
# reason, a punctuation separator, then "run /login", standing alone — at a line start (after TUI
# glyphs like ⏺/⎿) or behind a status-line column gap — and ending the line or the column. Prose
# ("you're not logged in, please run /login to …", a quoted `Not logged in · Run /login`) always has
# a neighbour on one side. Whitespace runs between words tolerate terminal wrapping, and the
# separator is any short run of glyphs ("·", "•", "|", a dash) since "·" is not guaranteed to survive
# every terminal — but never sentence punctuation or quotes, which is what prose puts there.
_CLAUDE_LOGGED_OUT = re.compile(
    r"(?:^|[^\S\n]{2})[^\w\n'\"`]{0,8}?[a-z][\w'-]*(?:\s+[a-z][\w'-]*){0,4}"
    r"\s*[^\w\s:;,.!?'\"`()\[\]]{1,3}\s*"
    r"(?:please\s+)?run\s+/\s*login(?=[^\S\n]*$|[^\S\n]{2})",
    re.IGNORECASE | re.MULTILINE)

# Compile once at import — detect_* runs once per PTY output chunk (a hot interactive path).
_LIMIT_RE = {t: [re.compile(p, re.IGNORECASE) for p in pats] for t, pats in LIMIT_PATTERNS.items()}
_AUTH_RE = {t: [re.compile(p, re.IGNORECASE) for p in pats] for t, pats in AUTH_DEAD_PATTERNS.items()}

# Exact Codex error, including terminal line wrapping. A still-valid access token can read usage
# even after the refresh token has been revoked, so a usage 200 cannot disprove this banner.
# Require the TUI error glyph and full wording; ordinary prose still goes through the probe.
_CODEX_REFRESH_REVOKED = re.compile(
    r"(?m)^\s*■\s+Your access token could not be refreshed because your refresh token was"
    r"\s+revoked\.\s+Please log out and sign in again\.", re.IGNORECASE)

# Codex's hard billing banner (the ChatGPT workspace has no credits left). This is a HINT and a
# FALLBACK, never the primary evidence: the decision belongs to the structured signals (the rollout
# JSONL's own error code / reached-type, and the usage endpoint's flags), and when we are tailing
# this child's rollout we WAIT for that fact instead of acting on prose. The old pattern also pinned
# the trailing sentence ("Add credits to continue"), and codex 0.153.4 shipped different wording
# ("Ask your workspace owner to refill in order to continue") — so the whole hop silently stopped
# working. Only the line anchor and the leading-glyph allowance remain, which is what keeps the
# model's own narration about credits (mid-sentence, never at a line start) out.
HARD_LIMIT_PATTERNS = {
    "codex": [
        r"(?m)^[^\w\n]{0,8}\s*your\s+workspace\s+is\s+out\s+of\s+credits?\b",
    ],
    "claude": [],
}
_HARD_LIMIT_RE = {
    t: [re.compile(p, re.IGNORECASE) for p in pats]
    for t, pats in HARD_LIMIT_PATTERNS.items()
}


# Classification on ALREADY-ANSI-stripped text; detect_event owns the one _ANSI.sub so no strip
# is done twice on the hot per-chunk path.
def _is_limit(tool: str, clean: str) -> bool:
    if _NOT_A_LIMIT.search(clean):
        return False  # server throttle explicitly disclaims the usage limit → not a limit banner
    return any(rx.search(clean) for rx in _LIMIT_RE[tool])


def _is_auth_dead(tool: str, clean: str) -> bool:
    return any(rx.search(clean) for rx in _AUTH_RE[tool])


def detect_refresh_revoked(tool: str, text: str) -> bool:
    clean = _ANSI.sub("", text)
    # Wrapping can occur between any words, not just before "revoked".
    lines = re.sub(r"(?<=\S)[ \t]*\r?\n[ \t]*(?=\w)", " ", clean)
    return tool == "codex" and bool(_CODEX_REFRESH_REVOKED.search(lines))


def detect_logged_out(tool: str, text: str) -> bool:
    """True when recent Claude output shows Claude Code's own "Not logged in · … /login" banner.

    Escapes become a SPACE here, not nothing: a TUI that positions words with cursor moves must not
    glue them together, and the pattern's whitespace runs absorb the extra spaces."""
    return tool == "claude" and bool(_CLAUDE_LOGGED_OUT.search(_ANSI.sub(" ", text)))


def detect_hard_limit(tool: str, text: str) -> bool:
    """True for a trusted tool-side limit banner that does not need usage API corroboration."""
    clean = _ANSI.sub("", text)
    return any(rx.search(clean) for rx in _HARD_LIMIT_RE[tool])


def detect_event(tool: str, text: str) -> str | None:
    """Classify a PTY output chunk in ONE ANSI strip (the hot path runs this per chunk): returns
    "auth" (creds dead), "limit" (usage limit), or None. Auth is checked first — it's not a usage
    limit and needs a DIFFERENT seat, not a resume on the same one."""
    clean = _ANSI.sub("", text)
    if _is_auth_dead(tool, clean):
        return "auth"
    if _is_limit(tool, clean):
        return "limit"
    return None


class NoSeats(AcctswError):
    """No seats configured for a tool."""


def _wait_on_all_resting_enabled(environ: dict[str, str] | None = None) -> bool:
    environ = os.environ if environ is None else environ
    return environ.get(WAIT_ON_ALL_RESTING_ENV, "1").strip().lower() not in _ENV_FALSE


POLL_INTERVAL_S = 300.0  # while waiting on resting seats, wake at least this often to re-check
POLL_MIN_FETCH_S = 240   # unforced in-wait polls: per-seat floor between usage fetches


def _seat_id_for(ctx: Context, email: str | None) -> str | None:
    """The stable seat identifier for a Claude email, used to find status-line recordings.

    For now this is the seat home directory's basename (``ctx.claude_home(email).name``).  Step 4
    will introduce random-id folders; changing this ONE function is all that is needed then.
    Returns None when ``email`` is None or the home cannot be determined.
    """
    if not email:
        return None
    try:
        return ctx.claude_home(email).name
    except Exception:
        return None


def _claude_session_transcript(ctx: Context, email: str | None, session_id: str):
    """The JSONL of Claude session *session_id*: from its own status-line recording when there is
    one, else found under the shared projects tree. None until Claude Code has written it."""
    seat_id = _seat_id_for(ctx, email)
    if seat_id:
        try:
            rec = json.loads((ctx.data_dir / "claude-usage" / seat_id / f"{session_id}.json")
                             .read_bytes())
            tp = rec.get("transcript_path")
            if isinstance(tp, str) and tp.startswith("/") and Path(tp).is_file():
                return Path(tp)
        except (OSError, ValueError, AttributeError):
            pass
    return claudetranscript.find_transcript(ctx._claude_real / "projects", session_id)


def _claude_recording_says(ctx: Context, email: str | None,
                            transcript_watcher: "claudetranscript.TranscriptWatcher | None" = None,
                            *, within_seconds: float = CLAUDE_READING_FRESH_S) -> str:
    """Check the most recent status-line recording and transcript watcher for a Claude seat.

    Returns:
      "confirmed"  — watcher has a LimitHit since spawn, OR a fresh recording shows a window
                     at or above CLAUDE_LIMIT_PCT (100%).
      "dismissed"  — a fresh recording shows every window below CLAUDE_DISMISS_PCT (90%).
      "unknown"    — no reading yet, stale reading, or no windows to judge.

    Never raises.  This is the token-free replacement for the usage endpoint probe on Claude.
    """
    # 1. TranscriptWatcher: a LimitHit is the highest-confidence signal.
    if transcript_watcher is not None:
        try:
            events = transcript_watcher.poll()
            hit = any(isinstance(e, claudetranscript.LimitHit) for e in events)
            # Hand back what this check doesn't act on (a lapsed subscription, a dead login):
            # the tick loop must still see it.
            transcript_watcher.requeue(
                [e for e in events if not isinstance(e, claudetranscript.LimitHit)])
            if hit:
                return "confirmed"
        except Exception:
            pass

    # 2. Status-line recording.
    seat_id = _seat_id_for(ctx, email)
    if not seat_id:
        return "unknown"
    try:
        reading = claudeusage.read(ctx, seat_id)
        if reading is None:
            return "unknown"
        recorded_at = reading.get("recorded_at")
        if not isinstance(recorded_at, (int, float)) or isinstance(recorded_at, bool):
            return "unknown"
        import time as _time
        if _time.time() - float(recorded_at) > within_seconds:
            return "unknown"   # stale — cannot corroborate or dismiss
        u = claudeusage.to_usage(reading)
        if not u.windows:
            return "unknown"
        pcts = [w.used_pct for w in u.windows.values() if w.used_pct is not None]
        if not pcts:
            return "unknown"
        if max(pcts) >= CLAUDE_LIMIT_PCT:
            return "confirmed"
        if max(pcts) < CLAUDE_DISMISS_PCT:
            return "dismissed"
        return "unknown"
    except Exception:
        return "unknown"


def _claude_store_reading(ctx: Context, state, email: str | None) -> str | None:
    """Read the most recent status-line recording for *email* and store it via store_fetch.

    Returns the store_fetch status string ("ok", "cached", …) or None if there is no reading.
    Does NOT hold the store lock — caller must save state afterwards if needed.
    """
    seat_id = _seat_id_for(ctx, email)
    if not seat_id or not email:
        return None
    try:
        reading = claudeusage.read(ctx, seat_id)
        if reading is None:
            return None
        u = claudeusage.to_usage(reading)
        return usage_mod.store_fetch(state, "claude", email, u)
    except Exception:
        return None


def _verify_capacity(ctx: Context, tool: str, get, *, at, force: bool,
                     exclude: set | frozenset = frozenset(), ua: str | None = None,
                     trust_reactive_lag: bool = True, origin: str | None = None,
                     home: str | None = None) -> Selection:
    """Fresh ground truth before blocking or giving up: fetch usage for the tool's seats, persist
    the results (store_fetch → _apply_limit, which clears flags a confirmed-healthy fetch disproves
    and re-stamps ones it confirms), drop rest markers that have expired by ``at``, and return a
    fresh choose(). Local ``limited_until`` flags alone are NOT trusted — a stale reactive flag from
    a false positive is exactly what wrongly announced "all seats resting" when capacity existed.

    Lock discipline (same as _probe / store_fetch's contract): the state flock is held only for the
    quick reads/writes on either side — NEVER across the network fetches. ``force=False`` polls are
    gated per-seat by usage._due with a POLL_MIN_FETCH_S floor, which includes the endpoint's
    exponential error backoff — sustained 429s stretch a seat's polls instead of hammering it.
    ``origin``/``home``: the seat a running session is billed to and the one it was launched on, so
    the business/personal rule judges the move this session would make (default: the active seat)."""
    # Claude usage comes from local recordings — no network call in _verify_capacity for Claude.
    if tool == "claude":
        # Signin detection (local credentials only) and recording-based usage update.
        # refresh_live handles both without making network calls for Claude.
        only_email: str | None = None
        if exclude:
            with ctx.locked():
                st = ctx.load_state()
                remaining = [e for e in st.accounts(tool) if e not in exclude]
                only_email = remaining[0] if len(remaining) == 1 else None
        usage_mod.refresh_live(ctx, tool, force=force, only=only_email)
        # Store any local recordings and clear expired rest markers.
        with ctx.locked():
            state = ctx.load_state()
            changed = False
            for email in list(state.accounts(tool)):
                if email in exclude:
                    continue
                status = _claude_store_reading(ctx, state, email)
                if status is not None:
                    changed = True
            for email, seat in list(state.accounts(tool).items()):
                until = parse_iso(seat.get("limited_until"))
                if until is not None and until <= at:
                    state.set_limited_until(tool, email, None)
                    changed = True
                elif (not trust_reactive_lag
                      and seat.get("limit_source") == "reactive"
                      and until is not None and until > at):
                    # At cold start, reactive flags are estimates (stdout pattern matches).
                    # Without network verification, treat them as stale and clear them so the
                    # session can start. Mid-session keeps them (trust_reactive_lag=True).
                    state.set_limited_until(tool, email, None)
                    changed = True
            if changed:
                state.save()
        with ctx.locked():
            state = ctx.load_state()
            return choose(state, tool, exclude=exclude, origin=origin, home=home)

    with ctx.locked():
        state = ctx.load_state()
        due = []
        for email in list(state.accounts(tool)):
            if email in exclude:
                continue   # auth-dead this run: choose() skips it, so its fetch is a wasted 401
            prev = (state.get_seat(tool, email) or {}).get("usage") or {}
            # The ACTIVE seat's error backoff is capped short (usage.ACTIVE_MAX_BACKOFF_SECONDS):
            # the seat we're actually running on must re-validate promptly, not sit out the 1h cap.
            if not force and not usage_mod._due(prev, at, POLL_MIN_FETCH_S,
                                                active=(state.active(tool) == email)):
                continue
            due.append((email, prev))
    pending = []
    for email, prev in due:   # Keychain reads are subprocesses — no lock held; the commit re-checks
        try:
            blob = usage_mod._seat_blob(ctx, state, tool, email, strict=True)
            # Same verdict and dead-credential gate as the app's poll: a signed-out seat is
            # recorded without a request, and identical dead bytes are not re-read until max backoff.
            signin, digest, login = usage_mod._signin_for(ctx, tool, email, blob, at)
        except usage_mod.UNREADABLE:
            continue   # proves nothing: the seat keeps its stored verdict
        if not force and usage_mod._dead_unchanged(prev, digest, at):
            continue
        if login or signin.signed_out:
            pending.append((email, blob, signin, digest, login))
    results = []
    for email, blob, signin, digest, login in pending:   # network — no lock held
        try:
            # Carry the EXACT blob the fetch used into store_fetch: it re-derives plan/account_id
            # from it, so a re-subscription is caught here too — not only on the menubar's poll.
            u = (usage_mod.Usage(error="no_token", fetched_at=iso(now())) if signin.signed_out
                 else usage_mod._fetch_for(tool, login, get, ua))
            results.append((email, blob, signin, digest, login, u))
        except Exception:
            pass  # a broken blob/transport must not kill the wait — the seat just isn't refreshed
    with ctx.locked():
        state = ctx.load_state()
        changed = False
        for email, blob, signin, digest, login, u in results:
            seat = state.get_seat(tool, email)
            if seat is None or not _same_signin(ctx, state, tool, email, blob, digest, at):
                continue  # removed, re-authenticated, or changed identity while the request ran
            previous = seat.get("usage") or {}
            previous_attempt = parse_iso(previous.get("last_attempted_at") or previous.get("fetched_at"))
            fetched_at = parse_iso(u.fetched_at)
            if previous_attempt and fetched_at and previous_attempt > fetched_at:
                continue  # a newer GUI/launcher observation already superseded this result
            usage_mod.store_fetch(state, tool, email, u, at=at,
                                  trust_reactive_lag=trust_reactive_lag, blob=login,
                                  signin=signin, signin_digest=digest)
            changed = True
        # Trust the clock for markers the fetches did not re-stamp: clear EVERY seat whose rest has
        # expired by ``at`` (the old wait cleared only the one chosen seat, leaving stale siblings).
        for email, seat in state.accounts(tool).items():
            until = parse_iso(seat.get("limited_until"))
            if until is not None and until <= at:
                state.set_limited_until(tool, email, None)
                changed = True
        if changed:
            state.save()   # skip the fsync'd rewrite on idle polls (nothing fetched, nothing expired)
        return choose(state, tool, at=at, exclude=exclude, origin=origin, home=home)


def _same_signin(ctx: Context, state, tool: str, email: str, blob: str | None,
                 digest: str | None, at) -> bool:
    """Whether a seat still holds the credentials a verdict was read from: the primary blob and,
    when the verdict also rested on the snapshot, every credential behind it (its digest). An
    unreadable credential counts as changed: nothing is committed on it."""
    try:
        current = usage_mod._seat_blob(ctx, state, tool, email, strict=True)
        if current != blob:
            return False
        return (digest == usage_mod._credential_digest(current)
                or usage_mod._signin_for(ctx, tool, email, current, at)[1] == digest)
    except usage_mod.UNREADABLE:
        return False


def _wait_for_unlock(ctx: Context, tool: str, notify: Notifier,
                     sleep: Callable[[float], None], get=usage_mod._default_get,
                     exclude: set | frozenset = frozenset(), cold_start: bool = False,
                     on_all_resting: Callable[[], bool] | None = None,
                     origin: str | None = None, home: str | None = None,
                     on_crossing: Callable[[], tuple[str | None, bool]] | None = None
                     ) -> str | None:
    """Verify-then-poll until a seat is actually usable. Returns the seat's email, or None to give up.

    Never sleeps on stored flags alone: a FORCED verify sweep runs first, so a launch against stale
    rest markers starts immediately instead of announcing "all seats resting". While waiting it
    wakes every POLL_INTERVAL_S to re-check (unforced, backoff-gated) and can resume EARLY the
    moment a seat frees; at the advertised unlock time one more forced sweep is the moment of truth
    — after its expired-flag sweep either a seat is free or a NEW future target was stamped.
    A give_up that carries no unlock time polls too, bounded by DEFAULT_COOLDOWN, instead of
    instantly killing the session. Ctrl-C propagates out of sleep (cli prints a clean message).

    Even with waiting DISABLED we still run ONE forced verify sweep first: a stale reactive flag left
    over from a prior false positive is exactly what wrongly reports "all seats resting" at startup,
    and at COLD START that sweep (trust_reactive_lag=False) also clears a near-max reactive guess — so
    if capacity really exists now the session starts immediately instead of an instant give-up. Only
    if that authoritative sweep still finds no free seat do we give up (without waiting).

    ``cold_start`` gates the near-max-reactive relaxation to the INITIAL launch only. A MID-SESSION
    give-up (a limit caught during the run, then this wait) must NOT clear its own just-stamped
    reactive rest on an endpoint that merely lags below 100% — that would resume the maxed seat at
    once and busy-loop. Mid-session entries keep the conservative lag guard (trust_reactive_lag=True);
    only the cold start, where the flag is old and untrusted, relaxes it.

    ``on_crossing`` runs whenever no seat is free: it asks the user about a seat held back only by
    the business/personal rule (once) and returns ``(seat, asking)`` — the seat once the move is
    approved, and whether a question is open. While one is, the wait goes on even with nothing
    else to wait for, and re-checks every CROSSING_POLL_S so an answer is taken at once."""
    start = now()
    virtual = start

    def vnow():
        # Virtual clock: real sleeps track wall time via now(); the injected test sleep returns
        # instantly, and max() with the slept-forward ``virtual`` keeps the loop terminating for both.
        return max(now(), virtual)

    # The Claude UA shells out to `claude --version` — compute it ONCE per wait, not per poll.
    ua = usage_mod.claude_user_agent(getattr(ctx, "claude_bin", None)) if tool == "claude" else None
    hard_cap = start + DEFAULT_COOLDOWN   # bound for a give_up that advertised NO unlock time
    # Forced verify sweep before any give-up (Fix A, all entries). At COLD START only,
    # trust_reactive_lag=False also lets a fresh "still has credit" reading clear a stale near-max
    # reactive guess (see usage._apply_limit); mid-session keeps the conservative lag guard so a
    # just-stamped reactive rest isn't cleared into a same-seat resume busy-loop.
    asking = False

    def sweep(force: bool, **kw) -> Selection:
        nonlocal asking
        sel = _verify_capacity(ctx, tool, get, at=vnow(), force=force, exclude=exclude, ua=ua,
                               origin=origin, home=home, **kw)
        asking = False
        if not sel.available and on_crossing is not None:
            approved, asking = on_crossing()
            if approved:
                return Selection(email=approved, available=True, unlocks_at=None,
                                 all_limited=False)
        return sel

    sel = sweep(True, trust_reactive_lag=not cold_start)
    # This is the existing verified all-resting boundary, including wait-disabled launches.
    # The callback can finish a metered confirmation; False retains the subscription wait verbatim.
    if sel.all_limited and on_all_resting is not None and on_all_resting():
        return None
    if not _wait_on_all_resting_enabled():
        # Waiting disabled: don't poll, but the forced verify above still self-heals a stale reactive
        # flag — start immediately if capacity actually exists now, else give up as before.
        return sel.email if (sel.available and sel.email) else None
    announced = None
    while True:
        if sel.available and sel.email:
            return sel.email                    # capacity actually exists — use it now
        if sel.email is None and not asking:
            return None                         # no seats left to wait for (all excluded/removed)
        target = sel.unlocks_at or hard_cap
        if vnow() >= target:
            if sel.unlocks_at is None:
                return None                     # hard_cap exhausted
            # An advertised unlock slipped past while a sweep's network fetches were in flight
            # (its ``at`` is captured before the calls): re-verify with a FRESH clock instead of
            # giving up — the expired sweep then frees the seat or stamps a new future target.
            sel = sweep(True)
            continue
        if announced != target and sel.email is not None:
            notify(f"all {tool} seats are resting; waiting until {target.isoformat()} to resume "
                   f"on {sel.email} (re-checking every {POLL_INTERVAL_S / 60:.0f} min)")
            announced = target
        # +1ms pads float/µs truncation so a final chunk lands PAST the target, not 1µs short of it
        # (which would cost a pointless extra 1s sleep before the forced moment-of-truth sweep).
        base = vnow()
        remaining = (target - base).total_seconds() + 0.001
        chunk = max(1.0, min(CROSSING_POLL_S if asking else POLL_INTERVAL_S, remaining))
        sleep(chunk)
        virtual = base + timedelta(seconds=chunk)   # anchor to the base ``remaining`` was cut from
        reached = vnow() >= target
        sel = sweep(reached)


# --- commands ---------------------------------------------------------------------------------

def build_cmd(ctx: Context, tool: str, args: list) -> list:
    exe = (ctx.codex_bin if tool == "codex" else ctx.claude_bin) or tool
    return [exe, *args]


def exec_stock(ctx: Context, tool: str, args: list) -> int:
    """Replace this process with the STOCK tool — no supervision, no auto-switch.

    Ordinary invocations and non-login auth commands exec the real tool with its TTY/signals.
    Browser login uses an isolated foreground child; shared stock logout removes only local creds.
    --revoke opts into official logout. Returns 127 if exec fails; a successful exec never returns.
    """
    from . import authflows
    login = authflows.OFFICIAL_LOGIN[tool]
    logout = ["logout"] if tool == "codex" else ["auth", "logout"]
    if (args[:len(login)] == login
            and not (tool == "codex" and args[1:2] == ["status"])
            and "--help" not in args and "-h" not in args):
        return authflows.signin(ctx, tool, args=args[len(login):])
    if args[:len(logout)] == logout and "--help" not in args and "-h" not in args:
        if "--revoke" in args[len(logout):]:
            print("WARNING: official logout revokes this login, including any seat sharing it.",
                  file=sys.stderr)
            args = [arg for arg in args if arg != "--revoke"]
        elif authflows.safe_logout(ctx, tool):
            return 0
    argv = build_cmd(ctx, tool, args)
    try:
        os.execvpe(argv[0], argv, harden_env())
    except OSError:
        return 127
    return 127


def resume_cmd(ctx: Context, tool: str) -> list:
    """Resume the most recent session so the work continues after a swap."""
    exe = (ctx.codex_bin if tool == "codex" else ctx.claude_bin) or tool
    if tool == "codex":
        return [exe, "resume", "--last"]
    return [exe, "--continue"]


# --- decision logic (pure-ish; persists state) ------------------------------------------------

@dataclass
class Decision:
    action: str          # "switch" | "resume" | "give_up"
    email: str | None
    unlocks_at: str | None = None


def _seat_confirmed_healthy(state, tool: str, email: str, summary: dict) -> bool:
    """True only when a FRESH usage fetch confirmed this seat has clear headroom — so a stdout
    limit-signal can be safely dismissed as a false positive (the model narrating about limits rather
    than a real banner). Unknown/errored/absent usage → False: we can't confirm, so we fall back to
    trusting the stdout signal exactly as before."""
    if (summary.get(tool) or {}).get(email) != "ok":
        return False  # cached / unauthorized / rate_limited / network / no_creds → can't tell
    u = (state.get_seat(tool, email) or {}).get("usage") or {}
    if usage_mod.snapshot_says_out(u):
        # Authoritative API flags say the seat really is out. NOT just ``limit_reached``: the
        # credits-depleted payload reports NULL windows and says so only via allowed/reached_type,
        # so a percentage-only reading would call a creditless seat "healthy" and dismiss a real hit.
        return False
    pcts = [w.get("used_pct") for w in (u.get("windows") or {}).values()
            if isinstance(w, dict) and w.get("used_pct") is not None]
    return bool(pcts) and max(pcts) < FALSE_ALARM_MAX_PCT


def _hop_or_give_up(state, tool: str, *, exclude, active, home: str | None = None) -> Decision:
    """Shared decision tail for the limit/auth/exhausted handlers: hop to a free OTHER seat, else
    give_up carrying the soonest unlock time. (``exclude`` may already contain ``active``; the
    ``!= active`` guard is a belt-and-braces so we never 'switch' to the seat we're leaving.)
    ``active`` is the seat being left and ``home`` the session's launch seat: a move back home is
    never a business/personal crossing."""
    sel = choose(state, tool, exclude=exclude, origin=active, home=home)
    if sel.email and sel.available and sel.email != active:
        return Decision("switch", sel.email)
    return Decision("give_up", sel.email,
                    sel.unlocks_at.isoformat() if sel.unlocks_at else None)


def handle_limit(ctx: Context, state, tool: str, *, get=usage_mod._default_get,
                 exclude: set | frozenset = frozenset(), corroborated: bool = False,
                 hard: bool = False, reset_at: str | None = None, source: str | None = None,
                 detail: str | None = None, home: str | None = None) -> Decision:
    """A limit was caught for the active seat. Flag it, then choose the next seat. ``exclude`` carries
    seats that already failed auth this run, so a limit never re-selects a known-dead-token seat.
    ``corroborated``: the verify-before-kill probe force-refreshed usage moments ago and it confirmed
    the limit — don't refetch (state already carries the fresh snapshot) or second-guess it here.
    ``hard``: the signal was a trusted tool-side BILLING/entitlement stop (the rollout's own error
    code or reached-type, or the banner as a fallback) — the usage windows can look healthy while
    the seat is unusable, so the rest is stamped ``source="hard"`` and usage polls must not clear it
    before it expires.
    ``reset_at``/``source``/``detail``: what a STRUCTURED signal knew and a stdout match never
    could — the server's own unlock time, which evidence class stamped it, and the human phrase to
    keep on the seat. Omitted by every pre-existing caller, which therefore behaves exactly as
    before (reactive guess, blind DEFAULT_COOLDOWN)."""
    active = state.active(tool)
    # Claude usage comes from local status-line recordings — no network call.
    # For Claude the corroboration works via the transcript watcher and recordings, both handled
    # by _probe() in the live supervisor. Direct callers of handle_limit for Claude (e.g. tests
    # and transcript-watcher events) pass corroborated=True when they already have positive evidence,
    # or rely on the recording check below.
    if tool == "claude" and active and not corroborated:
        status = _claude_store_reading(ctx, state, active)
        if status is not None:
            # Store the reading so the seat view carries it.
            state.save()
        verdict = _claude_recording_says(ctx, active)
        if verdict == "dismissed":
            return Decision("resume", active)
        if verdict != "confirmed" and state.get_seat(tool, active) is not None:
            # Inconclusive (no reading, stale, or in the 90–100% band): stay, never rest.
            return Decision("resume", active)
        # verdict == "confirmed" → fall through to stamp the rest and hop
    # Authoritative reset from the usage endpoint for the seat that just hit the limit (only the
    # active seat — others keep their known state; their stale snapshot tokens would 401 anyway).
    elif tool != "claude" and active and not corroborated:
        summary = usage_mod.refresh(ctx, state, tool, only=active, force=True, get=get)
        # Corroboration guard: the stdout match can be a false positive (the model discussing limits —
        # routine when THIS repo is under development). If the endpoint FRESHLY confirms the active
        # seat still has clear headroom, don't rest a healthy seat — resume the same work instead.
        if _seat_confirmed_healthy(state, tool, active, summary):
            return Decision("resume", active)
        # Only rest on POSITIVE evidence that the seat is really out: the endpoint answered "ok" and
        # its windows show the seat maxed (else _seat_confirmed_healthy would have resumed above).
        # Anything else is inconclusive and must NOT burn a 5h rest — that false positive, cascaded
        # across every seat, is exactly what wrongly killed sessions with "all seats resting":
        #   • network / unauthorized (401) / cached / no_creds → we simply couldn't reach or read the
        #     endpoint (network down, the Headroom proxy in front of it flapping, a stale snapshot
        #     token). A 401 is routine and inconclusive — it must never rest a seat.
        #   • rate_limited (429) is the USAGE ENDPOINT throttling us (it "rate-limits hard" — see
        #     usage._backoff_seconds), NOT the account's quota; a transient server 429 is not an out-
        #     of-quota banner (Claude Code even says "temporarily limiting requests (not your usage
        #     limit)").
        # So on anything but "ok" we keep working on the same seat. In the live supervisor `_probe`
        # tracks these unknowns separately from PROVEN false alarms, keeping scanning enabled so a
        # later genuine limit is still caught after the endpoint recovers.
        # (Only when the active seat is still a real, selectable seat; if the active pointer is stale
        # — the account was removed mid-run — fall through to choose() a valid seat instead of
        # resuming a phantom, exactly as the pre-guard reactive path did.)
        status = (summary.get(tool) or {}).get(active)
        # 403 is the one non-"ok" status that IS positive evidence: the endpoint answered, and it
        # answered "this account is not entitled" — a cancelled/terminated subscription, not a
        # quota. Resting it would advertise a reset that will never come, so treat it exactly like
        # a dead token: leave this seat for an entitled one (or, with none, keep running and say so).
        # The production live path normally catches this earlier as `_probe`'s "revoked" verdict;
        # keep this branch as the defensive fallback for direct/non-corroborated callers.
        if status == "forbidden":
            return handle_auth_dead(ctx, state, tool, exclude=exclude)
        if status != "ok" and state.get_seat(tool, active) is not None:
            return Decision("resume", active)
    seat = state.get_seat(tool, active) if active else None
    # ...else a reactive fallback so we don't immediately re-pick the maxed seat.
    if seat is not None:
        existing = parse_iso(seat.get("limited_until"))
        src = source or ("hard" if hard else "reactive")
        # Re-stamp when the signal is authoritative (hard), when it brought a real reset time, or
        # when nothing is stamped yet. A soft signal that knows no more than an existing flag does
        # must NOT re-anchor it to now() — that would make the wait target recede on every poll.
        if hard or reset_at or existing is None:
            until = parse_iso(reset_at) or (now() + DEFAULT_COOLDOWN)
            if existing is not None and existing > until:
                until = existing   # never shorten a rest we already believed in
            state.set_limited_until(tool, active, iso(until), source=src)
            if detail:
                seat["limit_detail"] = detail   # the server's own phrase, for the UI/notifications
    state.save()
    return _hop_or_give_up(state, tool, exclude=exclude, active=active, home=home)


def handle_auth_dead(ctx: Context, state, tool: str, *, exclude: set | frozenset = frozenset(),
                     home: str | None = None) -> Decision:
    """The active seat's credentials are dead (revoked/signed out) for THIS run. Choose a DIFFERENT
    seat, skipping the active one plus any that already failed auth this session (``exclude``).

    This helper does NOT persist a "dead" flag on the seat: a usage-poll ``unauthorized`` is not a
    reliable health signal (a non-active seat shows it from a stale cached access token), and a benign
    output match shouldn't disable a seat beyond the current run. Only the caller handling Codex's
    exact refresh-token-revoked error persists a re-login requirement.
    """
    active = state.active(tool)
    skip = set(exclude) | ({active} if active else set())
    return _hop_or_give_up(state, tool, exclude=skip, active=active, home=home)


def plan_claude_login(ctx: Context, state, email: str) -> tuple[str, str, str | None] | None:
    """A child on ``email`` says it is not logged in. Which login of this seat could it use, and
    what would putting it back where THAT child reads it (the seat home's private item, keyed by
    the exact CLAUDE_CONFIG_DIR the launcher hands it) take? Returns ``(how, blob, raw)``:

    - ``"intact"``: the home item is readable and usable as is — only the child's view is stale;
    - ``"repair"``: the home item decodes to a usable login but is not stored as the raw JSON
      Claude Code parses (e.g. an old engine's base64) — rewrite the same login raw;
    - ``"restore"``: the home item is missing, wiped or unreadable as a login — reinstall the seat's
      snapshot;

    and ``raw`` is the item's stored bytes now, for apply's compare-and-swap. None when the seat has
    no usable login: removed/quarantined, or no snapshot that is provably not stale. Caller holds
    ctx.locked(); this only reads (a base64 item is healed by the read itself, as everywhere).

    Which login that is, is ``usage.claude_launch_login`` — the same decision the seat's sign-in
    verdict reports, so a seat shown signed in is one this can put back. The caller still has to
    verify a snapshot against the usage endpoint before installing it."""
    if state.get_seat("claude", email) is None \
            or (ctx.claude_home(email) / ".acctsw-quarantined").exists():
        return None
    from . import claudesync
    item = ctx.claude_cred(email)
    raw = item.keychain.get_raw(item.service, item.account)
    current = item.get_live()
    seen = claudesync.tracker(ctx).seen.get(email)
    launch = usage_mod.claude_launch_login(current, lambda: ctx.snapshot_get("claude", email),
                                           seen.blob if seen else None)
    if launch is None:
        return None
    where, blob = launch
    if where == "home":
        return ("intact" if raw == current else "repair"), current, raw
    return "restore", blob, raw


def apply_claude_login(ctx: Context, email: str, how: str, blob: str, raw: str | None) -> bool:
    """Write a planned login into the seat's home item as raw JSON. Caller holds ctx.locked().

    A cooperative compare-and-swap (as claudesync does — the Keychain has none against Claude):
    if the item changed since it was planned, a fresh /login or a sibling's write landed, and it
    is used as is rather than overwritten with our copy. True when the item now holds a usable
    login."""
    item = ctx.claude_cred(email)
    stored = item.keychain.get_raw(item.service, item.account)
    if stored == blob:
        return True
    if how == "intact" or stored != raw:
        return usage_mod.login_usable("claude", item.get_live())
    item.set_live(blob)
    return True


def _verify_claude_login(blob: str, get, ua: str | None) -> str:
    """Check whether a Claude login is still usable WITHOUT calling the usage endpoint.

    Uses ``claude auth status`` via ``claudeauth.status()``.  Returns:
      "ok"      — the seat's folder reports logged in,
      "dead"    — the seat's folder reports logged out or the check failed definitively,
      "unknown" — could not determine (tool not found, timeout, etc.).

    ``blob`` and ``get``/``ua`` are accepted for call-site compatibility but are not used here;
    all checks are local (``claude auth status --json`` is a subprocess, no network token call).
    """
    # Local check only: Claude usage is never fetched over the network.
    # Instead: a usable blob (has a valid access or refresh token) is "ok".
    if not usage_mod.login_usable("claude", blob):
        return "dead"
    return "ok"


def handle_exhausted(ctx: Context, state, tool: str, *, get=usage_mod._default_get,
                     exclude: set | frozenset = frozenset(),
                     user_agent: str | None = None, seat: str | None = None,
                     home: str | None = None) -> Decision:
    """Post-exit safety net: the child exited on its own WITHOUT a stdout limit banner we could catch
    mid-session (codex often just errors/exits on a real limit, and this repo's own limit-prose can
    have turned scanning off earlier in the run). FORCE-refresh the active seat; only if the endpoint
    now POSITIVELY confirms it is out AND another seat is free do we hop. No confirmation → give_up,
    so an ordinary non-zero exit (build failure, crash) is surfaced untouched, never a spurious
    switch. ``seat`` is the seat the child was billed to (default: the active seat), ``home`` the
    one it was launched on."""
    active = seat or state.active(tool)
    if not active or state.get_seat(tool, active) is None:
        return Decision("give_up", active)
    # Claude usage comes from local recordings — no network call on exit.
    if tool == "claude":
        status = _claude_store_reading(ctx, state, active)
        if status is not None:
            state.save()
        verdict = _claude_recording_says(ctx, active)
        if verdict != "confirmed":
            # Inconclusive (no reading or stale): honour the child's own exit without guessing.
            return Decision("give_up", active)
        # Recording confirms the seat is out — fall through to hop logic below.
        status = "ok"
    else:
        summary = usage_mod.refresh(
            ctx, state, tool, only=active, force=True, get=get, user_agent=user_agent
        )
        status = (summary.get(tool) or {}).get(active)
    # A 403 is positive evidence that this seat is no longer entitled, not an inconclusive fetch
    # and not a quota rest. Leave it through the dead-token path without inventing a reset time.
    if status == "forbidden":
        return _hop_or_give_up(state, tool, exclude=set(exclude) | {active}, active=active,
                               home=home)
    until = parse_iso((state.get_seat(tool, active) or {}).get("limited_until"))
    out = until is not None and until > now()
    # A seat can be authoritatively out (limit_reached / a window at 100%) yet carry NO reset
    # timestamp, so usage stamps no ``limited_until``. Treat that "ok but not healthy" reading — the
    # same positive evidence handle_limit rests on — as out, and reactively rest it so choose() won't
    # re-pick it. Anything other than a clean "ok" fetch stays inconclusive → give_up.
    if not out and status == "ok" \
            and not _seat_confirmed_healthy(state, tool, active, summary):
        state.set_limited_until(tool, active, iso(now() + DEFAULT_COOLDOWN), source="reactive")
        state.save()
        out = True
    if not out:
        return Decision("give_up", active)
    return _hop_or_give_up(state, tool, exclude=exclude, active=active, home=home)


# --- real PTY supervisor ----------------------------------------------------------------------

def _real_fd(stream) -> int | None:
    """Return a stream's OS fd, or None if it has none (e.g. captured/replaced under tests)."""
    try:
        fd = stream.fileno()
    except (AttributeError, ValueError, OSError):
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


def _set_winsize(master_fd: int, out_fd: int) -> None:
    try:
        sz = fcntl.ioctl(out_fd, termios.TIOCGWINSZ, b"\0" * 8)
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, sz)
    except Exception:
        pass


# Terminal private modes a TUI child (claude/codex) turns on but cannot reset when we KILL it:
# on a limit/auth hop the child gets SIGTERM→SIGKILL and never runs its own cleanup, so the shell
# that inherits the terminal is left in mouse-reporting mode and spews coordinates (e.g. the
# "\e[<35;86;2M" garbage seen at the prompt after a session ends). We disable every mouse-tracking
# variant (including SGR-pixel 1016, which modern Ink-based TUIs set), focus reporting and
# bracketed paste, and re-show the cursor. Alt-screen is deliberately left alone so an inline
# session's visible output stays in the scrollback.
_TERM_RESET = (
    b"\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1015l\x1b[?1016l"  # all mouse-tracking modes off
    b"\x1b[?1004l"  # focus reporting off
    b"\x1b[?2004l"  # bracketed paste off
    b"\x1b[?25h"    # cursor visible
)


def _reset_terminal(out_fd: int) -> None:
    """Undo the terminal private modes a TUI leaves set. No-op unless out_fd is a real terminal."""
    try:
        if os.isatty(out_fd):
            os.write(out_fd, _TERM_RESET)
    except OSError:
        pass


def _exitcode(raw_status: int) -> int:
    return (os.waitstatus_to_exitcode(raw_status)
            if hasattr(os, "waitstatus_to_exitcode") else raw_status)


# Standard-library modules the engine imports inside functions. A test keeps this list complete.
LAZY_STDLIB = ("datetime", "email.utils", "hashlib", "importlib", "json", "math", "pathlib",
               "pkgutil", "plistlib", "random", "shlex", "signal", "time")


def preload_engine() -> list[str]:
    """Import every engine module, and what they import lazily, now. A supervisor runs for days
    from the app bundle; an app update replaces that bundle, and a module first imported afterwards
    (on a seat switch, say) would come from the new archive into an old process, or not load at all.
    What a standard-library module imports lazily itself is out of reach; an idle session restarts
    onto the new engine to close that gap. Returns what failed, which then loads lazily as before."""
    import importlib
    import pkgutil
    from . import __path__ as package_path
    names = [*LAZY_STDLIB, *(f"{__package__}.{m.name}" for m in pkgutil.iter_modules(package_path)
                             if m.name != "__main__")]
    failed = []
    for name in names:
        try:
            importlib.import_module(name)
        except Exception:
            failed.append(name)
    return failed


# What the user typed into this terminal: an engine restart must not discard an unsent draft.
USER_INPUT = enginerestart.InputTracker()
ENGINE_REPROBE_S = 3600.0   # a wrapper that wasn't newer yet may be by now


def pty_spawn(argv: list, on_output: Callable[[bytes], bool],
              on_tick: Callable[[], bool] | None = None,
              tick_interval: float = TICK_INTERVAL_S, *, env: dict | None = None,
              wake_fd: int | None = None) -> int:
    """Run ``argv`` in a PTY, copying I/O to the real terminal and teeing output to ``on_output``.

    If ``on_output`` returns True, the child is terminated (SIGTERM→SIGKILL) so the caller can
    relaunch. Returns the child's exit status. The child is reaped exactly once.

    ``on_tick`` is the supervisor's heartbeat, called about every ``tick_interval`` seconds and
    independently of output: the structured signals (the child's rollout log, the engine state) are
    the ones that actually decide, and a child can sit silent for minutes — or flood the terminal so
    fast that select() never times out. It is therefore driven from BOTH ends of the loop: a timeout
    when there is nothing to copy, and an elapsed-time check after each copy. True stops the child
    exactly like ``on_output`` does.

    ``env`` is child-only: a metered credential must never enter argv or os.environ, where another
    supervisor/helper could inherit it. None preserves the stock subscription environment.

    ``wake_fd`` (the in-place seat proxy's pipe) is a doorbell: when it turns readable it is
    drained and ``on_tick`` runs at once, so a proxy thread waiting on a decision is answered
    within one loop pass instead of up to a whole ``tick_interval`` later.
    """
    # Resolve real fds up front; under test capture / non-tty these may be missing — guard them
    # so we never pass an object with a raising fileno() into select() (which would busy-loop).
    stdin_fd = _real_fd(sys.stdin)
    out_fd = _real_fd(sys.stdout)
    if out_fd is None:
        out_fd = 1
    stdin_is_tty = stdin_fd is not None and os.isatty(stdin_fd)
    out_is_tty = os.isatty(out_fd)

    pid, master_fd = pty.fork()
    if pid == 0:
        os.execvpe(argv[0], argv, harden_env(env))
        os._exit(127)

    stop_requested = False
    old_attrs = None
    prev_winch = None
    prev_term = None
    prev_hup = None
    terminating = False
    pending_signal = None
    watch = ([master_fd] + ([stdin_fd] if stdin_fd is not None else [])
             + ([wake_fd] if wake_fd is not None else []))

    def _restore_terminal() -> None:
        # Undo mouse-tracking et al. and put the tty back into cooked mode. Idempotent, so it's
        # safe to call from both the signal handler and the finally block.
        _reset_terminal(out_fd)
        if old_attrs is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSAFLUSH, old_attrs)
            except (termios.error, OSError):
                pass

    try:
        if stdin_is_tty:
            old_attrs = termios.tcgetattr(stdin_fd)
            tty.setraw(stdin_fd)
        _set_winsize(master_fd, out_fd)

        def _winch(_sig, _frm):
            if master_fd is not None:
                _set_winsize(master_fd, out_fd)
        try:
            prev_winch = signal.signal(signal.SIGWINCH, _winch)
        except (ValueError, OSError):
            prev_winch = None

        # If the supervisor itself is killed (tab closed → SIGHUP, `kill` → SIGTERM) the finally
        # below never runs, so the child's terminal modes would leak. Restore the terminal and
        # kill the child from a handler, then die with the signal's default disposition.
        def _stop_child():
            nonlocal terminating, master_fd
            terminating = True
            # Transfer ownership: _terminate closes it exactly once, even after a bounded timeout.
            fd, master_fd = master_fd, None
            return _terminate(pid, fd)

        def _on_term(sig, _frm):
            nonlocal pending_signal
            pending_signal = sig
            if terminating:
                return  # Includes signals interrupting an auto-switch's shutdown/drain.
            try:
                _stop_child()
            except Exception:
                pass
            _restore_terminal()
            signal.signal(sig, signal.SIG_DFL)
            os.kill(os.getpid(), sig)
        try:
            prev_term = signal.signal(signal.SIGTERM, _on_term)
            prev_hup = signal.signal(signal.SIGHUP, _on_term)
        except (ValueError, OSError):
            pass

        next_tick = time.monotonic() + tick_interval
        while True:
            timeout = None if on_tick is None else max(0.0, next_tick - time.monotonic())
            try:
                rlist, _, _ = select.select(watch, [], [], timeout)
            except InterruptedError:
                continue
            except OSError:
                break  # an fd went bad — stop the copy loop and reap
            if master_fd in rlist:
                try:
                    data = os.read(master_fd, 65536)
                except OSError:
                    data = b""
                if not data:
                    break  # child closed the pty → exited
                try:
                    os.write(out_fd, data)
                except OSError:
                    if out_is_tty:
                        # The terminal was revoked (window closed) without a SIGHUP reaching us.
                        pending_signal = signal.SIGHUP
                        stop_requested = True
                    break
                if on_output(data):
                    stop_requested = True
                    break
            if stdin_fd is not None and stdin_fd in rlist:
                try:
                    inp = os.read(stdin_fd, 65536)
                except BlockingIOError:
                    inp = None  # spurious wakeup, not a hangup
                except OSError:
                    inp = b""
                if inp is None:
                    pass
                elif inp:
                    USER_INPUT.note(inp, time.monotonic())
                    os.write(master_fd, inp)
                elif stdin_is_tty:
                    # A tty only reads EOF/EIO once it is revoked: the window was closed but no
                    # SIGHUP reached us (shell/Terminal setups differ). Without this the supervisor
                    # — and a paid child — would run on headless, and the session never clears.
                    pending_signal = signal.SIGHUP
                    stop_requested = True
                    break
                else:
                    watch.remove(stdin_fd)  # piped stdin EOF → stop watching (avoid busy-loop)
            woken = wake_fd is not None and wake_fd in rlist
            if woken:
                try:
                    if not os.read(wake_fd, 4096):   # a doorbell only: the bytes carry nothing
                        watch.remove(wake_fd)        # writer gone: stop watching, never spin
                except BlockingIOError:
                    pass
                except OSError:
                    watch.remove(wake_fd)
            # Checked on EVERY iteration, not only on a select timeout: a chatty TUI keeps the
            # master fd readable forever, so a timeout-only tick would never fire on the one child
            # that most needs supervising.
            if on_tick is not None and (woken or time.monotonic() >= next_tick):
                next_tick = time.monotonic() + tick_interval
                if stdin_is_tty and not _tty_alive(stdin_fd):
                    pending_signal = signal.SIGHUP
                    stop_requested = True
                    break
                if on_tick():
                    stop_requested = True
                    break
        if stop_requested:
            # Keep the PTY open while the child handles SIGTERM and saves its conversation.
            # Keep READING it too: tty close can wait for queued output to drain on macOS.
            result = _stop_child()
            if pending_signal is not None:
                _restore_terminal()
                signal.signal(pending_signal, signal.SIG_DFL)
                os.kill(os.getpid(), pending_signal)
            return result
    finally:
        # Re-assert the terminal's default private modes the child TUI may have left set (mouse
        # tracking especially) — on the kill path the child never got to do this itself.
        _restore_terminal()
        for sig, prev in ((signal.SIGWINCH, prev_winch),
                          (signal.SIGTERM, prev_term),
                          (signal.SIGHUP, prev_hup)):
            if prev is not None:
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass
        try:
            if master_fd is not None:
                os.close(master_fd)
        except OSError:
            pass

    # Reap exactly once. The stop path above already killed and reaped before closing the PTY.
    try:
        _, status = os.waitpid(pid, 0)
        return _exitcode(status)
    except ChildProcessError:
        return 0


def pipe_spawn(argv: list, on_output: Callable[[bytes], bool],
               on_tick: Callable[[], bool] | None = None,
               tick_interval: float = TICK_INTERVAL_S, *, env: dict | None = None,
               stdin_null: bool = False) -> int:
    """``pty_spawn``'s contract for a NON-interactive child (``codex exec``), without a PTY.

    A PTY breaks exec jobs: a piped prompt (``cx exec - < spec.md``) never delivers EOF through the
    master, so codex waits for the rest of its prompt forever; output gets CRLF translation; and
    codex can no longer tell that stdin is piped. Here the child inherits our stdin (or /dev/null
    for a resumed job, whose prompt is in argv and whose stdin was consumed by the first child),
    and its stdout and stderr each go through their own pipe, copied byte for byte to ours and
    teed to ``on_output``. The heartbeat and the stop path are the same as ``pty_spawn``'s.

    The child shares our process group, so a terminal Ctrl-C reaches it directly. A SIGINT sent to
    the supervisor alone is forwarded; the supervisor itself never dies of it mid-copy.
    """
    stdin_fd = _real_fd(sys.stdin)
    targets = {}
    for stream, fallback in ((sys.stdout, 1), (sys.stderr, 2)):
        fd = _real_fd(stream)
        targets[stream] = fallback if fd is None else fd
    devnull = os.open(os.devnull, os.O_RDONLY) if stdin_null or stdin_fd is None else None
    child_stdin = devnull if devnull is not None else stdin_fd
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    try:
        pid = os.fork()
    except OSError:
        for fd in (out_r, out_w, err_r, err_w, devnull):
            if fd is not None:
                os.close(fd)
        raise
    if pid == 0:  # pragma: no cover - replaced by exec
        try:
            if child_stdin != 0:
                os.dup2(child_stdin, 0)
            os.dup2(out_w, 1)
            os.dup2(err_w, 2)
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGPIPE):
                signal.signal(sig, signal.SIG_DFL)
            # The pipe ends are non-inheritable (PEP 446), so exec closes every other copy.
            os.execvpe(argv[0], argv, harden_env(env))
        finally:
            os._exit(127)
    for fd in (out_w, err_w, devnull):
        if fd is not None:
            os.close(fd)
    route = {out_r: targets[sys.stdout], err_r: targets[sys.stderr]}
    watch = [out_r, err_r]
    terminating = False
    stop_requested = False
    reaped = None
    previous = {}

    def _stop_child():
        nonlocal terminating
        terminating = True
        return _terminate(pid, None, drain=tuple(watch))

    def _on_term(sig, _frm):
        nonlocal reaped
        if terminating:
            return
        try:
            reaped = _stop_child()
        except Exception:
            pass
        signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)

    def _on_int(_sig, _frm):
        # A Ctrl-C at the terminal already reached the child (same foreground process group);
        # only a SIGINT aimed at the supervisor alone needs passing on.
        for fd in {stdin_fd, *targets.values()} - {None}:
            try:
                if os.isatty(fd) and os.tcgetpgrp(fd) == os.getpgrp():
                    return
            except OSError:
                continue
        try:
            os.kill(pid, signal.SIGINT)
        except OSError:
            pass

    try:
        for sig, handler in ((signal.SIGTERM, _on_term), (signal.SIGHUP, _on_term),
                             (signal.SIGINT, _on_int)):
            try:
                previous[sig] = signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        next_tick = time.monotonic() + tick_interval
        while watch:
            timeout = None if on_tick is None else max(0.0, next_tick - time.monotonic())
            try:
                rlist, _, _ = select.select(watch, [], [], timeout)
            except InterruptedError:
                continue
            except OSError:
                break
            for fd in rlist:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b""
                if not data:
                    watch.remove(fd)
                    os.close(fd)
                    continue
                try:
                    os.write(route[fd], data)
                except OSError:
                    # Our reader went away (`cx exec … | head`). Close this pipe so the child
                    # meets EPIPE on its next write, exactly as it would without us.
                    watch.remove(fd)
                    os.close(fd)
                    continue
                if on_output(data):
                    stop_requested = True
                    break
            if stop_requested:
                break
            if on_tick is not None and time.monotonic() >= next_tick:
                next_tick = time.monotonic() + tick_interval
                if on_tick():
                    stop_requested = True
                    break
        if stop_requested:
            return _stop_child()
    finally:
        for sig, prev in previous.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass
        for fd in watch:
            try:
                os.close(fd)
            except OSError:
                pass
        watch.clear()

    if reaped is not None:
        return reaped
    try:
        _, status = os.waitpid(pid, 0)
        return _exitcode(status)
    except ChildProcessError:
        return 0


def _tty_alive(fd: int) -> bool:
    """False once the terminal behind ``fd`` has been revoked (its window was closed)."""
    try:
        termios.tcgetattr(fd)
        return True
    except (termios.error, OSError):
        return False


def _terminate(pid: int, master_fd: int | None = None, drain: tuple = ()) -> int:
    """Stop the child (SIGTERM→SIGKILL) and reap it. Returns its exit/signal status.

    We signal the child's whole PROCESS GROUP: ``pty.fork`` makes the child a session leader, so
    its children (e.g. a shell's subprocesses) share its pgid and must be killed too — otherwise
    an orphan keeps the pty open and we'd hang. Takes ownership of master_fd, if supplied.
    Shutdown output is discarded: forwarding to a closed/stalled terminal can itself block.
    ``drain`` fds (a pipe child's stdout/stderr) are read and discarded the same way, but stay
    owned by the caller: a child blocked writing to a full pipe could never act on SIGTERM.
    """
    def _signal(sig):
        try:
            pgid = os.getpgid(pid)
            if pgid == pid:
                os.killpg(pgid, sig)
            else:
                os.kill(pid, sig)  # non-PTY callers may share our own process group
        except (ProcessLookupError, OSError):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass

    def _close_master():
        nonlocal master_fd
        if master_fd is not None:
            fd, master_fd = master_fd, None
            try:
                os.close(fd)
            except OSError:
                pass

    def _wait(seconds):
        deadline = time.monotonic() + seconds
        while True:
            try:
                wpid, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return -signal.SIGKILL
            if wpid == pid:
                return _exitcode(status)
            delay = min(0.05, max(0, deadline - time.monotonic()))
            if not delay:
                return None
            fds = ([master_fd] if master_fd is not None else []) + [fd for fd in drain
                                                                     if fd not in drained]
            if not fds:
                time.sleep(delay)
                continue
            try:
                readable, _, _ = select.select(fds, [], [], delay)
                for fd in readable:
                    if not os.read(fd, 65536):
                        if fd == master_fd:
                            # EOF; keep the fd until the grace ends but avoid spinning.
                            time.sleep(delay)
                        else:
                            drained.add(fd)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                time.sleep(delay)

    drained: set = set()
    try:
        if master_fd is not None:
            os.set_blocking(master_fd, False)
        for fd in drain:
            try:
                os.set_blocking(fd, False)
            except OSError:
                drained.add(fd)
        # About five seconds for the TUI to save its session, without an early SIGHUP.
        for sig, grace in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 1.0)):
            _signal(sig)
            result = _wait(grace)
            if result is not None:
                return result
        # tty drain can wedge even an exiting SIGKILLed child. Closing releases that wait.
        _close_master()
        result = _wait(1.0)
        if result is not None:
            return result
        logging.getLogger(__name__).warning(
            'Child %s did not reap after SIGKILL and PTY close; leaving it for init', pid)
        return -signal.SIGKILL
    finally:
        _close_master()


# --- orchestration ----------------------------------------------------------------------------

def _noop(_msg: str) -> None:
    pass


def _claude_transcripts(ctx: Context | None = None) -> dict[Path, int]:
    from . import paths
    root = (ctx._claude_real if ctx is not None else paths.CLAUDE_CONFIG_DIR) / "projects"
    found = {}
    for path in root.glob("*/*.jsonl"):
        try:
            found[path] = path.stat().st_mtime_ns
        except OSError:
            pass
    return found


def _claude_transcript_meta(path: Path) -> dict:
    # Read records, not the encoded project-directory name: different cwd spellings can collapse
    # to the same name. Queue/snapshot records before the first message may have no session id.
    try:
        with path.open() as source:
            for line in source:
                row = json.loads(line)
                if row.get("sessionId") and row.get("cwd"):
                    return row
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def _same_cwd(left, right: str) -> bool:
    return isinstance(left, str) and bool(left) and os.path.realpath(left) == os.path.realpath(right)


def _claude_restart_thread(ctx: Context, cwd: str, before: dict[Path, int],
                           original: str | None, moved: bool, *,
                           sibling: bool, fallback: bool = False,
                           seen_candidates: set[str] | None = None
                           ) -> tuple[bool, str | None, str | None, bool]:
    """Return (known, thread, blocker, fallback) without changing other seat handovers' ID.

    Claude's encoded project names can collide. Include a project's changed files before checking
    the newest one's metadata, so a foreign cwd or sidechain can't make us fall back to stale work.
    The shallow transcript scan excludes nested subagents; old agent-*.jsonl files and top-level
    sidechains also need rejecting explicitly.

    ``fallback`` retains discovery mode across every resolution for the current child: a missing
    or now-invalid candidate must not silently send the user back to the old original conversation.
    """
    fallback = fallback or moved or original is None
    if sibling and fallback:
        return False, None, "ambiguous_cwd", True
    transcripts = {path: (stamp, _claude_transcript_meta(path))
                   for path, stamp in _claude_transcripts(ctx).items()}
    projects = {path.parent for path, (_, meta) in transcripts.items()
                if _same_cwd(meta.get("cwd"), cwd) or path.stem == original}
    project_changed = [(path, stamp, meta) for path, (stamp, meta) in transcripts.items()
                       if path.parent in projects and before.get(path) != stamp]
    changed = [(path, stamp, meta) for path, stamp, meta in project_changed
               if _same_cwd(meta.get("cwd"), cwd)
               and not (meta.get("isSidechain") or meta.get("agentId")
                        or path.stem.startswith("agent-"))]
    if seen_candidates is not None:
        seen_candidates.update(path.stem for path, _, _ in project_changed)
    foreign = any(path.stem != original for path, _, _ in changed)
    fallback = fallback or foreign
    if not fallback:
        # An idle sibling alone doesn't make a known conversation ambiguous. Until that
        # conversation has a transcript, preserve the existing fresh-start behavior too.
        found = [(path, meta) for path, (_, meta) in transcripts.items() if path.stem == original]
        if not found:
            return True, None, None, False
        if len(found) != 1:
            return False, None, "ambiguous_transcript", False
        path, meta = found[0]
    else:
        if sibling:
            return False, None, "ambiguous_cwd", True
        # Without a sibling, a foreign delta can be an unobserved terminal move. Retain the
        # project-level guards: a newer unsafe file must not send us back to older work.
        if not project_changed:
            return False, None, "no_transcript", True
        newest = max(stamp for _, stamp, _ in project_changed)
        candidates = [(path, meta) for path, stamp, meta in project_changed if stamp == newest]
        if len(candidates) != 1:
            return False, None, "ambiguous_transcript", True
        path, meta = candidates[0]
    if fallback and not _same_cwd(meta.get("cwd"), cwd):
        return False, None, "cwd_mismatch", fallback
    if meta.get("isSidechain") or meta.get("agentId") or path.stem.startswith("agent-"):
        return False, None, "sidechain", fallback
    thread = meta.get("sessionId")
    if not isinstance(thread, str) or not thread or thread != path.stem:
        return False, None, "invalid_transcript", fallback
    if seen_candidates is not None:
        seen_candidates.add(thread)
    return True, thread, None, fallback


# Sub-commands that establish/replace credentials rather than run an agent session: codex login,
# claude auth login / auth status / setup-token, logout. They must NOT be supervised — there is no
# seat to pick, switch, or auto-switch, and the interactive OAuth flow needs the tool to fully own the
# real TTY. Under our PTY the sign-in never completes: the browser redirects to
# http://localhost:PORT/callback but the callback server (running in the supervised child) is torn
# down / never handed the request, so the seat is never actually added. exec_stock routes browser
# login through isolated foreground sign-in and guards logout; other commands stay stock.
_PASSTHROUGH_CMDS = frozenset({"login", "logout", "auth", "setup-token"})


# Commands/aliases from Claude 2.1.309 --help, plus older config/migrate-installer commands.
# Match only the first positional word: a bare prompt is also a work session.
_CLAUDE_SUBCOMMANDS = _PASSTHROUGH_CMDS | frozenset({
    "agents", "attach", "auto-mode", "doctor", "gateway", "import", "install", "logs", "mcp",
    "plugin", "plugins", "purge", "respawn", "rm", "stop", "kill", "ultrareview", "update",
    "upgrade", "config", "migrate-installer",
})
_CLAUDE_VARIADIC_OPTIONS = frozenset({
    "--add-dir", "--allowedTools", "--allowed-tools", "--betas", "--disallowedTools",
    "--disallowed-tools", "--file", "--mcp-config", "--tools",
})
_CLAUDE_VALUE_OPTIONS = _CLAUDE_VARIADIC_OPTIONS | frozenset({
    "--agent", "--agents", "--append-system-prompt", "--autocompact", "--cloud", "-d", "--debug",
    "--debug-file", "--effort", "--environment", "--fallback-model", "--from-pr", "--input-format",
    "--json-schema", "--max-budget-usd", "--model", "-n", "--name", "--output-format",
    "--permission-mode", "--permission-prompts", "--plugin-dir", "--plugin-url",
    "--prompt-suggestions", "--remote-control", "--remote-control-session-name-prefix",
    "-r", "--resume", "--session-id", "--setting-sources", "--settings", "--system-prompt",
    "--system-prompt-snapshot", "--teleport", "--tmux", "-w", "--worktree",
})


def _claude_is_session(args: list) -> bool:
    first = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break  # The remaining words are a literal prompt, including command/flag spellings.
        if arg in ("--version", "-v", "--help", "-h"):
            return False
        if arg in _CLAUDE_VALUE_OPTIONS:
            if i + 1 < len(args) and (not args[i + 1].startswith("-") or arg not in {
                    "-d", "--debug", "--cloud", "--from-pr", "--prompt-suggestions",
                    "--remote-control", "-r", "--resume", "--teleport", "--tmux", "-w", "--worktree"}):
                i += 1
                if arg in _CLAUDE_VARIADIC_OPTIONS:
                    while i + 1 < len(args) and not args[i + 1].startswith("-"):
                        i += 1
        elif not arg.startswith("-") and first is None:
            first = arg
        i += 1
    return first not in _CLAUDE_SUBCOMMANDS


def _claude_env(ctx: Context, email: str) -> dict:
    env = harden_env()
    env["CLAUDE_CONFIG_DIR"] = str(ctx.claude_home(email))
    env["ACCTSW_CLAUDE_SHARED_DIR"] = str(ctx._claude_real)
    env["ACCTSW_CLAUDE_SHARED_EXPLICIT"] = str(int(ctx.claude_config_explicit))
    env["ACCTSW_CLAUDE_STOCK_CONFIG"] = ctx._claude_config_value or ""
    env["USER"] = ctx.cred["claude"].account
    env.pop("CLAUDE_SECURESTORAGE_CONFIG_DIR", None)
    return env


def _load_seatkind():
    """business/personal crossing rules, or None on an engine that has none yet."""
    try:
        from . import seatkind
    except ImportError:
        return None
    return seatkind


def _restart_seat_usable(state, tool: str, email: str | None) -> bool:
    """May this exact seat carry a session across an engine restart?"""
    if not email or state.get_seat(tool, email) is None:
        return False
    return choose(state, tool, exclude=set(state.accounts(tool)) - {email}).available


def _crossing_candidate(state, tool: str, exclude, origin: str, home: str | None) -> str | None:
    """The best landing seat that choose() left out only because it crosses business/personal."""
    from . import selection
    return selection.crossing_candidate(state, tool, exclude=exclude, origin=origin, home=home)


def run(ctx: Context, tool: str, args: list, *, spawn: SpawnFn = pty_spawn,
        notify: Notifier = _noop, get=usage_mod._default_get,
        price_get=pricing._default_get,
        max_switches: int = MAX_SWITCHES,
        sleep: Callable[[float], None] = time.sleep,
        key: str | None = None, confirm: Callable[[dict], bool] | None = None,
        seatkind=None) -> int:
    """Launch ``tool`` with the best seat, auto-switching + resuming on limits. Returns exit code.

    ``seatkind`` carries the business/personal crossing rules (default: the real module)."""
    if key is not None and args and args[0] in _PASSTHROUGH_CMDS:
        raise AcctswError("a pinned key is for a work session, not a sign-in command")
    if args and args[0] in _PASSTHROUGH_CMDS:
        # Credential flow (e.g. `claude auth login`): use exec_stock routing so the OAuth
        # localhost-callback + interactive prompts work exactly as they do for a plain invocation.
        return exec_stock(ctx, tool, args)
    if tool == "claude" and key is None:
        from . import claudehome, claudesync
        claudesync.converge(ctx)
        claudehome.prepare_all(ctx)
    state = ctx.load_state()
    if tool == "claude" and not _claude_is_session(args):
        if key is not None:
            raise AcctswError("a pinned key is for a work session")
        email = state.active(tool)
        if not email:
            return exec_stock(ctx, tool, args)
        # Management/info commands spend no conversation capacity. Keep the active seat even if
        # resting, and exec directly so dashboard `agents --json` has no PTY, probes or hop loop.
        from . import claudehome
        with ctx.locked():
            claudehome.ensure_home(ctx, email)
        argv = build_cmd(ctx, tool, args)
        try:
            os.execvpe(argv[0], argv, _claude_env(ctx, email))
        except OSError:
            return 127
        return 127
    claude_options = args[:args.index("--")] if "--" in args else args
    claude_fork = (tool == "claude" and "--fork-session" in claude_options and any(
        a.split("=", 1)[0] in ("--resume", "-r", "--continue", "-c") for a in claude_options))
    # A non-interactive `claude -p` run has no prompt to go quiet at: never hand it over.
    claude_print = tool == "claude" and any(a in ("-p", "--print") for a in claude_options)
    pinned_seat = keyseats.resolve(ctx, key, harness=tool) if key is not None else None
    pin = uuid4().hex if pinned_seat is not None else None
    if pin and not state.settings()["key_fallback"]:
        raise AcctswError("paid use is off — turn on 'allow paid key use' before using --key")
    if pin and not pinned_key_eligible(state, tool, pinned_seat["id"]):
        raise AcctswError("that key seat failed its key or quota check — check it before using --key")
    if not pin and not state.accounts(tool):
        raise NoSeats(f"no {tool} seats yet — add one first")
    seen_manual_switch = state.data["tools"][tool].get("manual_switch")
    # `codex exec` is unattended: a hop must relaunch it as `codex exec … resume <thread> <prompt>`
    # on pipes, never the TUI `codex resume` (which waits forever for a keyboard nobody is at).
    exec_job = codexexec.parse(args) if tool == "codex" else None
    user_args = list(args)     # as typed, before any session id is pinned below
    # Told to the app through the heartbeat: a session that can't reopen itself keeps its warning.
    launch_blocker = ("exec_job" if exec_job is not None else "print" if claude_print else
                      "fork" if claude_fork else "pinned" if pin is not None else
                      "non_tty" if not sys.stdin.isatty() else
                      "flags" if enginerestart.restart_args(tool, user_args, "thread") is None else
                      None)
    could_restart = launch_blocker is None
    session_mod.SELF_RESTART = could_restart
    session_mod.RESTART_BLOCKER = launch_blocker
    exec_thread = exec_job.thread if exec_job is not None else None
    exec_claimed = None
    exec_stay_notified = False
    exec_spawn = pipe_spawn if spawn is pty_spawn else spawn
    if exec_job is not None:
        exec_cwd = os.path.join(os.getcwd(), os.path.expanduser(exec_job.cwd or "."))
        exec_cwds = {os.path.abspath(exec_cwd), os.path.realpath(exec_cwd)}

    # NB: legacy-Headroom cleanup deliberately lives in `cli._cmd_run`, BEFORE the app-running split
    # — the passthrough and NoSeats branches above return without ever reaching this far, so cleaning
    # here would miss exactly the fresh-install / `cx login` cases that most need it.

    def _activate_home(email):
        """Point codex at the account's own home so it maintains that account's tokens in place."""
        if tool == "codex" and email:
            from . import codexhome
            # Promotion MOVES shared files (incl. live SQLite databases) out of the home into
            # ~/.codex, so ask for it only when no supervised codex session is alive to have them
            # open — ours included, once this run has marked itself. Skipping costs nothing: the
            # heal happens at the next launch that finds the coast clear.
            promote = active_session(ctx.data_dir, "codex") is None
            home = codexhome.ensure_home(email, codex_home=ctx._codex_real, root=ctx._homes_root,
                                         promote=promote)
            os.environ["CODEX_HOME"] = str(home)
        elif tool == "claude" and email:
            from . import claudehome
            claudehome.ensure_home(ctx, email,
                                   promote=active_session(ctx.data_dir, "claude") is None)


    def _commit_switch(state, email):
        """Persist a seat hop and prepare its private home. Caller holds ctx.locked()."""
        switch(ctx, state, tool, email, sync=False, mirror=(tool != "claude"), save=False)
        _activate_home(email)
        state.save()

    claude_home_warnings = set()
    claude_exit_verifications = set()

    def _sync_claude_home(email):
        from . import claudehome, claudesync
        unverified = ((ctx.claude_home(email) / ".acctsw-unverified").exists()
                      and email not in claude_exit_verifications)
        claude_exit_verifications.add(email)
        claudesync.converge(ctx, verify=email if unverified else None)
        current = ctx.claude_cred(email).get_live()
        seen = claudesync.tracker(ctx).seen.get(email)
        with ctx.locked():
            st = ctx.load_state()
            if st.get_seat("claude", email) is None:
                return
            if (email not in claude_home_warnings and seen and seen.blob == current
                    and ((seen.email and email_key(seen.email) != email_key(email))
                         or (not seen.email and current != ctx.snapshot_get("claude", email)))):
                claude_home_warnings.add(email)
                notify(f"claude: login in {email}'s home could not be identified as {email}; "
                       "credentials retained there, re-add the intended account")
            claudehome.merge_config(ctx, email)

    auth_failed: set = set()   # seats whose token died THIS run — skip them for the rest of it
    relogin_at: dict = {}      # seat → monotonic time of its last same-seat login restore (loop guard)
    # Set by a login restore: the next child runs on THIS seat, not active. An engine restart hands
    # over the seat it was billing, so another terminal's switch can't move this conversation.
    handed_seat = relaunch_seat = os.environ.pop(enginerestart.SEAT_ENV, None)

    # A key is a separate runtime, NEVER an OAuth account installed behind state.active(). Keep
    # the pending consent separate from the runtime too: neither config nor env exists pre-approval.
    key_runtime = None
    key_env = None
    key_request = None
    key_seat = pinned_seat
    key_answer = None
    key_attempted = False
    key_session = None              # (thread id, source transcript, relative destination)
    rollout_source = None
    ledger_claimed = None
    claude_before = None
    child_started = False
    key_cold_start = False

    exec_claims = {"at": None, "threads": set()}

    def _exec_accept(meta: dict) -> bool:
        """Which rollout is this exec job's? Structured fields only, never the child's output."""
        if exec_thread:
            return meta.get("id") == exec_thread   # a resumed job keeps its thread id
        if not (codexexec.is_exec_meta(meta) and meta.get("cwd") in exec_cwds):
            return False
        # Sibling claims cost a `ps` each; read them at most once per discovery scan.
        if exec_claims["at"] is None or time.monotonic() - exec_claims["at"] >= 1.0:
            exec_claims["threads"] = session_mod.threads_claimed_by_others(ctx.data_dir, tool)
            exec_claims["at"] = time.monotonic()
        return meta.get("id") not in exec_claims["threads"]

    def _exec_thread_known(*, look: bool = False) -> str | None:
        """This job's thread, once identified; claimed so a sibling job never resumes it.

        ``look`` re-runs discovery past its rate limit: a hop decision must not fail just because
        the child's first rollout line landed inside the scan cooldown."""
        nonlocal exec_thread, exec_claimed
        if look and not exec_thread and rollout_source is not None:
            rollout_source.discover()
        if not exec_thread and rollout_source is not None and rollout_source.unambiguous:
            thread = rollout_source.meta.get("id")
            if rollout_source.attached is not None and isinstance(thread, str) and thread:
                exec_thread = thread
        if exec_thread and exec_claimed != exec_thread:
            try:
                session_mod.claim_thread(ctx.data_dir, tool, exec_thread)
                exec_claimed = exec_thread
            except OSError:
                pass
        return exec_thread

    def _exec_blocker() -> str | None:
        """Why this exec job cannot be carried to another seat right now, else None."""
        if exec_job is None:
            return None
        if exec_job.blocker:
            return exec_job.blocker
        if not _exec_thread_known(look=True):
            return "acctsw couldn't tell which codex session is this job's"
        return None

    def _exec_stay(why: str) -> None:
        nonlocal exec_stay_notified
        if exec_stay_notified:
            return
        exec_stay_notified = True
        hint = f" (or `codex exec resume {exec_thread}`)" if exec_thread else ""
        notify(f"codex exec: this job can't move to another seat — {why}. It keeps its seat; "
               f"if it stops on the limit, re-run it{hint}")

    def _remember_key_session(thread, path):
        nonlocal key_session
        relative = Path("projects") / path.parent.name / path.name
        if tool == "codex":
            # Retain the dated rollout layout expected by resume discovery. Homes may share the
            # source sessions tree, but the destination is always an ordinary private copy.
            root = next((p for p in path.parents if p.name == "sessions"), path.parent)
            relative = Path("sessions") / path.relative_to(root)
        key_session = (thread, path, relative)

    def _capture_key_session() -> bool:
        if claude_fork and child_started:
            return False
        if tool == "codex" and rollout_source is not None:
            rollout_source.poll(force_attach=True)
            path = rollout_source.attached
            if path is not None and rollout_source.unambiguous:
                meta = rollout.session_meta(path) or {}
                if isinstance(meta.get("id"), str) and meta["id"]:
                    _remember_key_session(meta["id"], path)
                    return True
            return False
        if tool == "claude" and child_started:
            candidates = [(path, _claude_transcript_meta(path))
                          for path, stamp in _claude_transcripts(ctx).items()
                          if (claude_before or {}).get(path) != stamp]
            candidates = [(path, meta) for path, meta in candidates
                          if meta.get("cwd") == os.getcwd()]
            if len(candidates) == 1:
                path, meta = candidates[0]
                _remember_key_session(meta["sessionId"], path)
                return True
            return False
        # A cold launch can start fresh. A resume must resolve to a transcript BEFORE asking for
        # money; --last in an empty private home would silently lose the work we promised to carry.
        wants_resume = (bool(args) and args[0] == "resume" if tool == "codex"
                        else any(a in ("--resume", "-r", "--continue", "-c") for a in args))
        if not wants_resume:
            return not child_started
        candidates = (rollout.scan_rollouts(rollout.sessions_roots(ctx, state.active(tool)))
                      if tool == "codex" else _claude_transcripts(ctx))
        # A stopped paid session lives in its private home. Include it in an explicit/last resume
        # so enabling paid use later cannot replace its newer turns with the subscription copy.
        from . import codexhome
        home = ctx.codex_home(codexhome.key_home_identity(tool, key_seat['id']))
        if tool == "codex":
            candidates.update(rollout.scan_rollouts([home / "sessions"]))
        else:
            for path in (home / "projects").glob("*/*.jsonl"):
                try:
                    candidates[path] = path.stat().st_mtime_ns
                except OSError:
                    pass
        matches = []
        for path, stamp in candidates.items():
            meta = (rollout.session_meta(path) or {} if tool == "codex"
                    else _claude_transcript_meta(path))
            thread = meta.get("id" if tool == "codex" else "sessionId")
            if thread and (thread in args or meta.get("cwd") == os.getcwd()):
                matches.append((thread in args, stamp, thread, path))
        explicit = [m for m in matches if m[0]]
        latest = "--last" in args or "--continue" in args or "-c" in args
        if not explicit and not latest:
            return False  # an interactive picker has not selected a conversation yet
        if not matches:
            return False
        _, _, thread, path = max(explicit or matches)
        _remember_key_session(thread, path)
        return True

    def _fallback_key(st):
        # Pins never become a global active seat. Nor may a subscription child join one by
        # accident: only another explicit --key invocation can share that metered seat.
        selected = choose_key(st, tool)
        if not selected.seat_id:
            return selected  # disabled/healthy/no-key paths need no extra session liveness probe
        pinned = {s["email"] for s in session_mod.active_sessions(ctx.data_dir, tool)
                  if s.get("pin")}
        return choose_key(st, tool, pinned=pinned)

    def _key_eligible(st, *, cold_start=False) -> bool:
        if pin:
            return pinned_key_eligible(st, tool, key_seat["id"])
        selected = _fallback_key(st)  # deliberately NO auth-failure exclusion list
        if not selected.seat_id or (key_seat and selected.seat_id != key_seat["id"]):
            return False
        if not cold_start and not st.settings().get("auto_switch", True):
            return False
        # The legacy stdout handler conservatively rests the 90–100% band. Preserve that rule for
        # subscriptions, but it is not permission to spend: a merely near-full reading cannot buy
        # a key hop. Hard/usage evidence remains authoritative, including null-window credit stops.
        for seat in st.accounts(tool).values():
            u = seat.get("usage") or {}
            if (seat.get("limit_source") == "reactive" and u.get("ok")
                    and not usage_mod.snapshot_says_out(u)):
                return False
        return True

    def _offer_key(*, cold_start=False) -> bool:
        nonlocal key_request, key_seat, key_attempted
        if key_attempted:
            return key_request is not None
        if exec_job is not None and exec_job.blocker:
            return False   # a paid seat could only ever restart this job, never continue it
        with ctx.locked():
            st = ctx.load_state()
            if not _key_eligible(st, cold_start=cold_start):
                return False
            if not pin:
                selected = _fallback_key(st)
                if not selected.seat_id:
                    return False  # another terminal pinned the last candidate during the probe
                key_seat = dict(st.data["keys"][selected.seat_id])
            from_seat = None if pin else st.active(tool)
        key_attempted = True  # declining or timing out must not prompt again on every TUI redraw
        if not _capture_key_session():
            notify(f"{tool}: couldn't pin down this session — keeping the paid-per-token seat waiting")
            return False
        notify((f"{tool}: pinning this terminal — " if pin else f"all {tool} seats are resting 💤 — ")
               + f"checking the price estimate for {key_seat['model']}")
        try:
            provider = providers.get_provider(key_seat["provider"], region=key_seat.get("region"),
                                              base_url=key_seat.get("base_url"))
            secret = keyseats.get_secret(ctx, key_seat["id"], harness=tool)
            if not secret:
                raise ValueError("missing key")
            # Dedicated redirect-disabled transport: the subscription usage getter follows a
            # different contract. Neither catalog I/O nor its cache write holds the state flock.
            catalog = pricing.fetch_catalog(provider, secret, get=price_get,
                                             cache_path=ctx.data_dir / "pricing.json",
                                             wire_api="responses" if tool == "codex" else "messages")
            model = next((m for m in catalog.models if m.id == key_seat["model"]), None)
            with ctx.locked():
                st = ctx.load_state()
                if (not _key_eligible(st, cold_start=cold_start)
                        or st.data["keys"].get(key_seat["id"]) != key_seat):
                    return False
            key_request = handoff.request(ctx, tool, from_seat, key_seat["id"], model=model,
                                          session_id=key_session[0] if key_session else None,
                                          **({"pinned": True} if pin else {}))
        except Exception:
            # A provider/Keychain exception can echo the key. Report the step, never its payload.
            notify(f"{tool}: couldn't ready the paid-per-token seat — staying with the guest list")
            return False
        notify(f"{key_seat['label']} can take the floor with {key_seat['model']} (paid per token) "
               f"— waiting for your approval in the app; the invitation expires in two minutes")
        return True

    def _poll_key(*, at=None) -> str | None:
        nonlocal key_request, key_answer
        if key_request is None:
            return key_answer
        record = handoff.resolve(ctx, key_request, at=at, require_enabled=True)
        if record is not None and record["status"] == "pending":
            return "pending"
        key_request = None
        key_answer = record["status"] if record else "expired"
        if key_answer == "approved":
            notify(f"{tool}: invitation accepted — getting {key_seat['model']} ready, paid per token")
        elif key_answer == "declined":
            notify(f"{tool}: paid-per-token invitation declined — keeping your subscription seats")
        elif key_answer == "withdrawn":
            notify(f"{tool}: paid use is off — the setting withdrew the invitation; your session is safe")
        else:
            notify(f"{tool}: paid-per-token invitation expired — freeing your terminal")
        return key_answer

    def _wait_key() -> str | None:
        nonlocal key_answer, key_request
        # No child is alive on the cold/post-exit paths. Use the SAME heartbeat, with the wait's
        # virtual-clock convention so an injected sleep can exercise real expiry without minutes.
        virtual = now()
        if confirm is not None and key_request is not None:
            record = handoff.resolve(ctx, key_request, require_enabled=True)
            if record is not None and record["status"] == "pending":
                handoff.answer(ctx, key_request, confirm(record))
            elif record is not None:
                # Terminal outcomes are consumed once; let the common poll process this one.
                key_answer, key_request = record["status"], None
        while _poll_key(at=max(now(), virtual)) == "pending":
            base = max(now(), virtual)
            sleep(TICK_INTERVAL_S)
            virtual = base + timedelta(seconds=TICK_INTERVAL_S)
        return key_answer

    def _activate_key(*, cold_start=False) -> bool:
        nonlocal key_runtime, key_env, key_cold_start
        if key_answer != "approved":
            return False
        key_cold_start = cold_start
        if not _key_approval_current(cold_start=cold_start):
            return False
        try:
            key_runtime = keyhome.prepare(ctx, key_seat["id"], **({"pin": pin} if pin else {}))
            key_env = keyhome.build_env(ctx, key_runtime)
            if key_session:
                _, source, relative = key_session
                destination = key_runtime.home / relative
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                # Copy AFTER shutdown so the last turn is flushed. No auth/config/SQLite files
                # and no links back into a subscription home: only this conversation travels.
                if source != destination:
                    shutil.copyfile(source, destination)
                destination.chmod(0o600)
        except Exception:
            notify(f"{tool}: couldn't prepare the paid-per-token seat — your saved session is safe")
            return False
        return True

    def _key_approval_current(*, cold_start=False) -> bool:
        nonlocal key_answer
        with ctx.locked():
            st = ctx.load_state()
            disabled = not st.settings()["key_fallback"]
            eligible = (_key_eligible(st, cold_start=cold_start)
                        and st.data["keys"].get(key_seat["id"]) == key_seat)
        if not eligible:
            key_answer = "withdrawn" if disabled else "cancelled"
            notify(f"{tool}: paid use is off — no paid session started; your saved session is safe"
                   if disabled else
                   f"{tool}: the guest list changed before the paid-per-token handoff — please try again")
        return eligible

    def _key_command() -> list:
        argv = build_cmd(ctx, tool, [])
        options = ["--model", key_runtime.model]
        if tool == "codex":
            options += ["-c", "model_provider=" + json.dumps(key_runtime.model_provider)]
        if exec_job is not None and key_session:
            return exec_job.resume_argv(argv[0], key_session[0], drop_model=True, extra=options)
        if key_session:
            argv += ["resume" if tool == "codex" else "--resume", key_session[0]]
        else:
            # A cold invocation may already name a model. The confirmation names the model we
            # are buying, so replace that option rather than sending conflicting flags to the CLI.
            # Respect --: words in a prompt are not options, and our flags must precede it.
            rest = iter(args)
            for arg in rest:
                if arg == "--":
                    argv += [arg, *rest]
                    break
                if arg == "--model" or (tool == "codex" and arg == "-m"):
                    next(rest, None)
                elif not arg.startswith("--model="):
                    argv.append(arg)
        boundary = argv.index("--") if "--" in argv else len(argv)
        argv[boundary:boundary] = options
        return argv

    def _auto_switch_is_on() -> bool:
        """Read the live preference at an unlocked decision boundary.

        A hard-limit landing pre-flight performs network I/O, so the toggle may change while it is
        in flight.  Every path that can stop a child rechecks at such a boundary rather than treating
        the setting sampled before the fetch as a lease to swap credentials later.
        """
        with ctx.locked():
            return bool(ctx.load_state().settings().get("auto_switch", True))

    def _wait_and_activate(cold_start: bool = False) -> bool:
        if not cold_start and not _auto_switch_is_on():
            return False
        def all_resting():
            if not _offer_key(cold_start=cold_start):
                return False
            return _wait_key() != "declined"

        nonlocal relaunch_seat
        # The seat being left: the one this session is billed to, or at cold start the active one.
        origin = ctx.load_state().active(tool) if cold_start else running_seat()
        email = _wait_for_unlock(ctx, tool, notify, sleep, get, exclude=auth_failed,
                                 cold_start=cold_start, on_all_resting=all_resting,
                                 origin=origin, home=_home(),
                                 on_crossing=lambda: _crossing_wait(origin))
        if key_answer == "approved":
            return _activate_key(cold_start=cold_start)
        if email is None or (not cold_start and not _auto_switch_is_on()):
            return False
        hopped = False
        with ctx.locked():
            state = ctx.load_state()
            if not cold_start and not state.settings().get("auto_switch", True):
                return False
            if not _spend_crossing(state, origin, email):
                return False   # the approval lapsed while we waited: nothing moves
            if email != state.active(tool):
                _commit_switch(state, email)
                hopped = True
            else:
                state.save()
        relaunch_seat = email   # launch on the seat committed here, whatever moves active next
        if hopped:
            mark_session(ctx.data_dir, tool, email, thread=_ledger_thread())
        return True

    # A confirmed limit with no landing seat must not kill the live child. Keep one lightweight
    # watcher beside it so the user gets a single heads-up when another seat later becomes usable;
    # the watcher is advisory only — it never signals the child or commits a switch.
    watcher_stop = threading.Event()
    watcher_thread: threading.Thread | None = None
    watcher_started = False

    def _start_capacity_watcher(blocked_email: str | None) -> None:
        nonlocal watcher_thread, watcher_started
        if watcher_started:
            return
        watcher_started = True
        excluded = set(auth_failed)
        if blocked_email:
            excluded.add(blocked_email)  # a landing seat must differ from the still-running seat
        ua = (usage_mod.claude_user_agent(getattr(ctx, "claude_bin", None))
              if tool == "claude" else None)

        def _watch() -> None:
            while not watcher_stop.is_set():
                # Default real sleeps are made interruptible so run()'s finally can always join
                # promptly. Injected sleeps mirror _wait_for_unlock and make watcher tests instant.
                if sleep is time.sleep:
                    if watcher_stop.wait(POLL_INTERVAL_S):
                        return
                else:
                    sleep(POLL_INTERVAL_S)
                    if watcher_stop.is_set():
                        return
                try:
                    sel = _verify_capacity(ctx, tool, get, at=now(), force=False,
                                           exclude=excluded, ua=ua, origin=blocked_email,
                                           home=_home())
                except Exception:
                    continue
                if sel.email and sel.available:
                    notify(f"{sel.email} is available for {tool} now")
                    return

        watcher_thread = threading.Thread(
            target=_watch, name=f"acctsw-{tool}-seat-watcher", daemon=True
        )
        watcher_thread.start()

    # Crossing business <-> personal needs the user's say-so. One request per move per session;
    # ``pending`` is the (from, to) the heartbeat watches for an approval.
    kinds = seatkind if seatkind is not None else _load_seatkind()
    # One session id for every question about this session — the supervisor's pid, which is also
    # what the app uses when a click asks this session — so withdraw() reaches all of them.
    crossing = {"requested": set(), "pending": None, "sid": str(os.getpid())}
    # Whether the pending restart should auto-continue (limit/auth hops only, never manual clicks).
    auto_continue = False

    def _guarded(decide: Callable[..., bool], *args) -> bool:
        """A supervisor decision that raises must never unwind the spawn loop and take the
        child with it: log it and leave the child running."""
        try:
            return decide(*args)
        except Exception:
            logging.getLogger(__name__).info("supervisor decision failed; child left running",
                                             exc_info=True)
            return False

    def running_seat() -> str | None:
        """The seat this child is billed to — always the launch seat (no in-place switching)."""
        return launch_email

    def _ledger_thread() -> str | None:
        if tool == "claude":
            return resume_thread
        if rollout_source is not None and rollout_source.unambiguous:
            thread = rollout_source.meta.get("id")
            if isinstance(thread, str) and thread:
                return thread
        return exec_thread or resume_thread

    def _ledger_attach() -> None:
        nonlocal ledger_claimed
        thread = _ledger_thread()
        if thread and thread != ledger_claimed:
            try:
                session_mod.claim_thread(ctx.data_dir, tool, thread)
                ledger_claimed = thread
            except OSError:
                pass

    def _home() -> str | None:
        """The seat this child was launched on (its own login), once there is a child."""
        return launch_email if child_started else None

    def _spend_crossing(st, frm, to) -> bool:
        """In the locked write that commits a switch: spend the approval a business/personal
        crossing uses ("once" goes, "always" stays) and retract this session's open questions,
        which the move answers. False: the approval lapsed since the decision, so no switch.
        Caller saves."""
        if kinds is None:
            return True
        if not kinds.consume(st, tool, frm, to, now(), home=_home()):
            return False
        _withdraw_crossings(st)
        return True

    def _ask_crossing(st, frm: str, target: str) -> bool:
        """Record the question ``frm`` -> ``target`` for this session (once per move) and what the
        heartbeat must watch for. Caller holds the lock and saves; notifies when True."""
        crossing["pending"] = (frm, target)
        if (frm, target) in crossing["requested"]:
            return False
        crossing["requested"].add((frm, target))
        kinds.request(st, tool, frm, target, crossing["sid"], now(), home=_home())
        return True

    def _crossing_notice(frm: str, target: str) -> None:
        kind = kinds.kind(ctx.load_state().get_seat(tool, target) or {})
        notify(f"{frm} is out. continue this session on {target} ({kind})? "
               f"approve in ai guest list")

    def _crossing_wait(origin: str | None) -> tuple[str | None, bool]:
        """For the waits (cold start, all resting, exit-time): ask about a seat held back only by
        the business/personal rule, once; return it as soon as the user approved the move, and
        whether a question is open for this wait."""
        if kinds is None or not origin:
            return None, False
        with ctx.locked():
            st = ctx.load_state()
            pending = crossing["pending"]
            if (pending is not None and pending[0] == origin
                    and kinds.approved(st, tool, *pending, now(), home=_home())):
                return pending[1], True
            target = _crossing_candidate(st, tool, set(auth_failed) | {origin}, origin, _home())
            fresh = target is not None and _ask_crossing(st, origin, target)
            if fresh:
                st.save()
        if fresh:
            _crossing_notice(origin, target)
        pending = crossing["pending"]
        return None, pending is not None and pending[0] == origin

    def _withdraw_crossings(st) -> bool:
        """Retract every open question about this session (ours, and the app's for a click).
        Caller holds the lock and saves; True when anything was retracted."""
        if kinds is None:
            return False
        before = json.dumps(st.data["tools"][tool].get("crossings"), sort_keys=True)
        kinds.withdraw(st, tool, crossing["sid"])
        crossing["requested"].clear()
        crossing["pending"] = None
        return json.dumps(st.data["tools"][tool].get("crossings"), sort_keys=True) != before

    try:
        initial_resting: Decision | None = None
        if pin:
            # Explicit paid intent bypasses subscription selection/reconciliation entirely. It
            # still enters the SAME offer, recorded consent, preparation and pre-spawn recheck.
            if not (_offer_key(cold_start=True) and _wait_key() == "approved"
                    and _activate_key(cold_start=True)):
                return EXIT_GAVE_UP
        else:
            with ctx.locked():
                state = ctx.load_state()
                if tool == "codex":
                    from . import accounts as _acct
                    if active_session(ctx.data_dir, tool) is None:
                        _acct.reconcile_codex(ctx, state)
                if relaunch_seat is not None and not _restart_seat_usable(state, tool, relaunch_seat):
                    # Falling back to another seat could cross work and personal without asking.
                    notify(f"{tool}: {relaunch_seat} can't take this session right now. Your work "
                           f"is saved: start {tool} again when it can.")
                    return EXIT_GAVE_UP
                sel = choose(state, tool)
                if not sel.email and all(s.get("auth_error") for s in state.accounts(tool).values()):
                    notify(f"all {tool} seats need you to sign in again — re-add them via the app")
                    return EXIT_GAVE_UP
                if (sel.available and sel.email and sel.email != state.active(tool)
                        and _spend_crossing(state, state.active(tool), sel.email)):
                    switch(ctx, state, tool, sel.email, sync=False, mirror=(tool != "claude"))
                _activate_home(state.active(tool))
            if sel.all_limited:
                # The wait verifies against the live endpoint and recomputes targets from state, so it
                # does not need a pre-known unlock time (unlocks_at may be None for reactive marks).
                initial_resting = Decision("give_up", sel.email,
                                           sel.unlocks_at.isoformat() if sel.unlocks_at else None)
            elif not sel.available and kinds is not None and _crossing_candidate(
                    state, tool, set(auth_failed), state.active(tool), None):
                # Nothing usable that doesn't cross: the active seat is dead, every other one is
                # across the business/personal line. Ask and wait — never launch on a dead seat.
                initial_resting = Decision("give_up", None, None)

        switches = 0
        resuming = False
        resume_thread = None
        if tool == "claude":
            options = claude_options
            resumed = any(a.split("=", 1)[0] in ("--resume", "-r", "--continue", "-c")
                          for a in options)
            for i, arg in enumerate(options):
                if arg in ("--session-id", "--resume", "-r") and i + 1 < len(options):
                    if not options[i + 1].startswith("-"):
                        resume_thread = options[i + 1]
                elif arg.startswith(("--session-id=", "--resume=")):
                    resume_thread = arg.split("=", 1)[1]
            if resume_thread is None and not resumed:
                # Pin fresh sessions to an ID before the child starts. A global --continue could
                # otherwise resume a different tab's newest transcript after a concurrent hop.
                resume_thread = str(uuid4())
                args = ["--session-id", resume_thread, *args]

        def _capture_claude_resume():
            nonlocal resume_thread
            # Forks write a NEW ID. A shared-tree delta may belong to the parent or another tab;
            # leave the child running rather than risk resuming its pre-fork conversation.
            if claude_fork:
                return False
            if resume_thread:
                return True
            candidates = [(path, _claude_transcript_meta(path))
                          for path, stamp in _claude_transcripts(ctx).items()
                          if (claude_before or {}).get(path) != stamp]
            candidates = [(path, meta) for path, meta in candidates if meta.get("cwd") == os.getcwd()]
            if len(candidates) == 1:
                resume_thread = candidates[0][1].get("sessionId")
                if resume_thread:
                    try:
                        session_mod.claim_thread(ctx.data_dir, tool, resume_thread)
                    except OSError:
                        pass
            return bool(resume_thread)

        def _claude_resumable() -> bool:
            """Is there a conversation to resume? A brand-new session keeps the id it was pinned
            to, but until something was said in it there is no transcript, and `--resume <id>`
            would fail."""
            return _capture_claude_resume() and any(
                path.stem == resume_thread for path in _claude_transcripts(ctx))

        if initial_resting is not None:
            # No child has run yet. Even after waiting, honor the original invocation (including
            # a fresh prompt); only a handoff during a session should add resume.
            if not _wait_and_activate(cold_start=True):
                notify(f"all {tool} seats are resting; soonest unlocks at "
                       f"{initial_resting.unlocks_at}")
                return EXIT_GAVE_UP
        buf = bytearray()
        # Decide-before-kill scanning state. A stdout match is corroborated and its landing seat is
        # selected while the child is STILL RUNNING. A dismissed or unverifiable match costs only a
        # brief output-copy stall. Only PROVEN dismissals consume MAX_FALSE_ALARMS and can turn the
        # generic scan off; endpoint noise is tracked separately so recovery can reveal a later real
        # limit. Trusted hard-limit banners bypass that off switch but still need a free landing seat
        # and switch budget before they may stop the child.
        scan = {
            "on": True,
            "next_probe": 0.0,
            "dismissed": 0,
            "unknown": 0,
            "unknown_notified": False,
            "limit_stay_notified": False,
            "auth_stay_notified": False,
            "revoked_stay_notified": False,
            "budget_notified": False,
            "auto_switch_off_notified": False,
        }

        def _dismissed() -> None:
            scan["dismissed"] += 1
            scan["next_probe"] = time.monotonic() + PROBE_COOLDOWN_S
            if scan["on"] and scan["dismissed"] > MAX_FALSE_ALARMS:
                scan["on"] = False
                notify(f"{tool}'s output keeps mentioning limits while usage says the seat is fine "
                       f"— ignoring limit/auth text for the rest of this session")

        def _unknown() -> None:
            # A failed/throttled endpoint says nothing about whether the text is trustworthy. Keep a
            # separate count for diagnosis and only rate-limit retries; unlike _dismissed this may
            # never disable scanning during the Headroom-proxy-flapping field failure.
            scan["unknown"] += 1
            scan["next_probe"] = time.monotonic() + PROBE_COOLDOWN_S

        def _probe(reason: str) -> str:
            """Fresh usage check for the active seat while the child is still running. Returns
            "dismiss" when fresh usage disproves the signal; "confirmed" when a LIMIT signal agrees
            the seat is out; "revoked" when a 403 positively proves the seat lost entitlement; or
            "unknown" when the endpoint could not decide. For a limit, unknown always leaves the
            child alive. For a tool-specific auth-death banner, unknown does not override that
            trusted signal, so the supervisor may still hop after it preflights a healthy landing.

            The state flock is held only for the quick reads/writes on either side of the fetch —
            NEVER across the network call (locked()'s contract; a slow endpoint must stall neither
            other lock takers like the menubar poll nor this probe's caller longer than needed)."""
            try:
                with ctx.locked():
                    st = ctx.load_state()
                    # ALWAYS the seat this child was SPAWNED with — CODEX_HOME is process-global, so
                    # the credentials behind this fetch are that seat's no matter where ``active``
                    # points now. Judging st.active() instead would fetch with the running seat's
                    # creds and file the answer (windows, limit flags, account_id) under a sibling's
                    # name — resting a healthy seat and tripping the re-subscription branch.
                    billed = running_seat()
                    seat = (billed
                            if billed and st.get_seat(tool, billed) is not None
                            else st.active(tool))
                if not seat:
                    return "unknown"
                # Claude: use local recordings and TranscriptWatcher — no network call.
                if tool == "claude":
                    with ctx.locked():
                        st = ctx.load_state()
                        status = _claude_store_reading(ctx, st, seat)
                        if status is not None:
                            st.save()
                    verdict = _claude_recording_says(ctx, seat,
                                                     transcript_watcher=transcript_watcher)
                    if verdict == "confirmed":
                        return "confirmed"
                    if verdict == "dismissed":
                        return "dismiss"
                    return "unknown"
                blob = usage_mod._seat_blob(ctx, st, tool, seat) if seat else None
                if not blob:
                    return "unknown"
                ua = None
                u = usage_mod._fetch_for(tool, blob, get, ua)  # network — no lock held
                with ctx.locked():
                    st = ctx.load_state()
                    status = usage_mod.store_fetch(st, tool, seat, u, blob=blob)
                    st.save()
                    if status == "forbidden":
                        return "revoked"  # positive lost-entitlement evidence, never a quota rest
                    if reason == "auth":
                        # Dismiss loose auth prose when access still works. The exact refresh-token
                        # revocation banner bypasses this probe: usage cannot test a refresh token.
                        return "dismiss" if status == "ok" else "unknown"
                    if _seat_confirmed_healthy(st, tool, seat, {tool: {seat: status}}):
                        return "dismiss"
                    return "confirmed" if status == "ok" else "unknown"
            except Exception:
                return "unknown"


        def _approval_holds(frm: str | None, to: str) -> bool:
            """Checked right before a stop for a restart: is the business/personal approval the
            move needs still there? A child is never killed for a move that can't be committed."""
            if kinds is None:
                return True
            with ctx.locked():
                return kinds.approved(ctx.load_state(), tool, frm, to, now(), home=launch_email)

        def _ask_again(frm: str, target: str) -> None:
            """Ask about ``frm`` -> ``target`` now, even if this session asked before (the approval
            was spent or lapsed, or the user clicked a seat across the line): stay, and ask."""
            if kinds is None:
                return
            crossing["requested"].discard((frm, target))
            with ctx.locked():
                st = ctx.load_state()
                fresh = _ask_crossing(st, frm, target)
                st.save()
            if fresh:
                _crossing_notice(frm, target)

        def _crossing_gate(state, frm: str | None, dec: Decision) -> tuple[str | None, bool]:
            """Under the lock: the landing seat this decision may NOT take because it crosses
            business <-> personal without the user's approval, and whether that request is new.
            Records the request (once per move per session) and what the heartbeat must watch.
            A move back to this session's own launch seat is never a crossing."""
            if kinds is None or not frm:
                return None, False
            if dec.action == "switch":
                if kinds.approved(state, tool, frm, dec.email, now(), home=launch_email):
                    return None, False
                target = dec.email
            elif dec.action == "give_up":
                # choose() never auto-picks a crossing seat; ask whether one was all there was.
                target = _crossing_candidate(state, tool, set(auth_failed) | {frm}, frm,
                                             launch_email)
                if not target:
                    return None, False
            else:
                return None, False
            fresh = _ask_crossing(state, frm, target)
            if fresh:
                state.save()
            return target, fresh

        def _decide_and_maybe_stop(*, reason: str, hard: bool = False,
                                   refresh_revoked: bool = False,
                                   reset_at: str | None = None, source: str | None = None,
                                   detail: str | None = None,
                                   clear: Callable[[], None] = lambda: None) -> bool:
            """The ONE decision tail every confirmed signal goes through — stdout, the rollout
            JSONL, a seat another process rested, or the in-place proxy's Hit. Stamp the seat,
            choose the exact landing seat, check the switch budget; then carry the child there in
            place when the proxy can, else return True (with ``hit`` filled in) to restart it —
            only when all of them pass. Otherwise leave the live child alone and say why once.

            DECIDE BEFORE KILLING: nothing here kills anything. It reports whether a stop is
            justified while the child is still running, so an unverifiable signal or a confirmed
            limit with nowhere to land costs nothing but a brief stall.
            """
            # ``hit`` is rebound per loop iteration; the closure reads the current one.
            hit["handled"] = True   # recognized — the exit-time net must not re-derive this signal
            if key_request is not None:
                return False  # the heartbeat owns consent; TUI redraws cannot create more prompts
            # The seat this child is billed to: after an in-place hop that is the proxy's bound
            # seat, not the one it was launched on.
            billed = running_seat()
            crossed, crossed_fresh = None, False
            with ctx.locked():
                state = ctx.load_state()
                active = state.active(tool)
                prev_active = active
                # Another process (the menubar's usage poll) may already have moved ``active`` off
                # the seat this child is running on — that is exactly the field failure this whole
                # tick exists for. CODEX_HOME was pointed at ``launch_email`` before the spawn and
                # is process-global, so the seat to rest and leave is ALWAYS the billed seat.
                realigned = (bool(billed) and active != billed
                             and state.get_seat(tool, billed) is not None)
                if realigned:
                    state.set_active(tool, billed)
                    active = billed
                if reason in ("auth", "revoked"):
                    if active:
                        auth_failed.add(active)
                        seat = state.get_seat(tool, active)
                        if refresh_revoked and seat is not None:
                            seat["auth_error"] = "refresh_token_revoked"
                            state.save()
                    dec = handle_auth_dead(ctx, state, tool, exclude=auth_failed,
                                           home=launch_email)
                else:
                    dec = handle_limit(ctx, state, tool, get=get, exclude=auth_failed,
                                       corroborated=True, hard=hard, reset_at=reset_at,
                                       source=source, detail=detail, home=launch_email)
                # The app can continue to supervise a session and record a confirmed rest while
                # automatic hopping is disabled.  In that mode the running child keeps ownership
                # of its terminal and exit code; a later cold start can still safely select a
                # non-resting seat.  This check sits in the shared decision tail so rollout,
                # stdout, the menubar state signal and auth/revocation paths all obey it.
                auto_switch = bool(state.settings().get("auto_switch", True))
                if auto_switch:
                    # A landing that crosses business <-> personal waits for the user: until they
                    # approve it, this limit has nowhere to go, exactly as if every seat rested.
                    crossed, crossed_fresh = _crossing_gate(state, active, dec)
                    if crossed is not None:
                        dec = Decision("give_up", None, dec.unlocks_at)
                restart_ok = switches < max_switches
                approved = auto_switch and dec.action == "switch" and restart_ok
                if realigned and not approved:
                    # Not hopping after all: put the pointer back so a seat the user picked in the
                    # GUI still applies to their next session.
                    state.set_active(tool, prev_active)
                    state.save()
            if crossed_fresh:
                _crossing_notice(active, crossed)

            def _undo_realign() -> None:
                """Same promise as above for the paths that give up AFTER the lock was released:
                we only borrowed ``active`` to name the seat this child runs on, so a decision that
                ends in no hop must not leave the user's own choice overwritten. Re-read under a
                fresh lock and only undo what is still ours — another process may have moved on."""
                if not realigned:
                    return
                with ctx.locked():
                    st = ctx.load_state()
                    if st.active(tool) == billed:
                        st.set_active(tool, prev_active)
                        st.save()

            if approved:
                landing = dec.email
                if hard:
                    # HARD means billing/entitlement, and two codex seats routinely share ONE
                    # workspace — a depleted workspace would ping-pong the session between siblings
                    # until MAX_SWITCHES is gone. So prove the landing seat against the live
                    # endpoint first (no lock held — locked()'s contract). The fetch also RESTS a
                    # sibling that is out, so the next signal won't re-pick it either. Shared
                    # account_id is deliberately NOT a veto: the field report had both seats on one
                    # workspace and the sibling member was still usable.
                    skip = set(auth_failed) | ({billed} if billed else set())
                    sel = _verify_capacity(ctx, tool, get, at=now(), force=True, exclude=skip,
                                           ua=None, origin=billed, home=launch_email)
                    if sel.email and sel.available and sel.email != billed:
                        landing = sel.email   # the fresh sweep may name a different seat than choose
                    else:
                        _undo_realign()   # the pre-flight refused: this is a no-hop after all
                        if switches < max_switches and _offer_key():
                            clear()
                            return False
                        if not scan["limit_stay_notified"]:
                            notify(f"{active} hit a hard billing limit and no other {tool} seat is "
                                   f"usable right now (the whole workspace may be out of credits) "
                                   f"— staying on this seat")
                            scan["limit_stay_notified"] = True
                        _start_capacity_watcher(active)
                        clear()
                        scan["next_probe"] = time.monotonic() + PROBE_COOLDOWN_S
                        return False
                # A settings change while the hard-seat pre-flight was in flight wins.  Do this
                # immediately before filling `hit`: the spawn callback stops the child only after
                # this function returns True.
                if not _auto_switch_is_on():
                    _undo_realign()
                    clear()
                    if not scan["auto_switch_off_notified"]:
                        notify(f"{tool} hit a confirmed limit, but auto-switch is off — staying on this seat")
                        scan["auto_switch_off_notified"] = True
                    return False
                if not _approval_holds(active, landing):
                    # The approval this crossing needed is gone: stay put and ask again.
                    _undo_realign()
                    _ask_again(active, landing)
                    clear()
                    scan["next_probe"] = time.monotonic() + PROBE_COOLDOWN_S
                    return False
                if tool == "claude" and not _capture_claude_resume():
                    _undo_realign()
                    notify("claude: couldn't identify this session for resume — staying on this seat")
                    clear()
                    return False
                exec_why = _exec_blocker()
                if exec_why:
                    _undo_realign()
                    _exec_stay(exec_why)
                    clear()
                    return False
                hit.update({
                    "reason": reason,
                    "email": landing,
                    "active": active,
                    "hard": hard,
                })
                return True

            # No approved landing means no stop. Clear the rolling match so subsequent ordinary
            # output is not mistaken for a fresh banner; the child keeps its terminal and argv.
            clear()
            scan["next_probe"] = time.monotonic() + PROBE_COOLDOWN_S
            if not auto_switch:
                if not scan["auto_switch_off_notified"]:
                    notify(f"{tool} hit a confirmed limit, but auto-switch is off — staying on this seat")
                    scan["auto_switch_off_notified"] = True
                return False
            if dec.action == "switch":  # a seat exists, but the budget is already spent
                if not scan["budget_notified"]:
                    suffix = (
                        f"; {active} needs you to sign in again" if reason == "auth"
                        else (f"; {active} is no longer entitled"
                              if reason == "revoked" else "")
                    )
                    notify(f"hit the switch limit ({max_switches}){suffix} — staying on this seat")
                    scan["budget_notified"] = True
                return False
            if dec.action == "give_up" and switches < max_switches and _offer_key():
                return False  # leave the PTY responsive until the heartbeat sees an answer
            if reason == "auth":
                if not scan["auth_stay_notified"]:
                    if dec.unlocks_at:
                        notify(f"{active} needs you to sign in again 🔑 — the only other {tool} "
                               f"seat is resting until {dec.unlocks_at}; staying on this seat")
                    else:
                        notify(f"{active} needs you to sign in again (token revoked) and no "
                               f"other {tool} seat is ready — re-add it via the app or "
                               f"`acctsw add {tool}`; staying on this seat")
                    scan["auth_stay_notified"] = True
                return False
            if reason == "revoked":
                if not scan["revoked_stay_notified"]:
                    notify(f"{active} is no longer entitled and no other {tool} seat is ready "
                           f"— staying on this seat")
                    scan["revoked_stay_notified"] = True
                return False
            if not scan["limit_stay_notified"] and crossed is None:
                label = "hit a hard billing limit" if hard else "hit its usage limit"
                notify(f"{active} {label}, but no other {tool} seat is ready — staying on this "
                       f"seat")
                scan["limit_stay_notified"] = True
            _start_capacity_watcher(active)
            return False

        def _relogin(clear: Callable[[], None]) -> bool | None:
            """Claude printed its own "… · run /login" banner. That is usually the child's credential
            LOCATION (gone, rewritten, unreadable), not a dead account, and a hop would abandon a
            perfectly good seat. So put the seat's login back where the child reads it and restart
            it on the SAME seat with resume. True: stop for that restart (``hit`` filled). False:
            the login is back but the child is left alone, said why once. None: not ours to fix —
            the seat has no usable login (none stored, a stale or disproved one, an unreadable
            keychain), it already got a restore within RELOGIN_COOLDOWN_S (so it did not take), or
            the relaunch budget is spent — so the caller takes the ordinary dead-seat path.

            Claude re-reads its item about every 30s and adopts a changed one on a 401, but its
            status-area notice only clears on its own credentials-changed event, so the banner stays
            up either way: the restart is what reliably brings the session back. The write happens
            before the stop checks, so even a child we may not restart finds its login there."""
            seat = launch_email
            last = relogin_at.get(seat)
            if (not seat or switches >= max_switches
                    or (last is not None and time.monotonic() - last < RELOGIN_COOLDOWN_S)):
                return None
            relogin_at[seat] = time.monotonic()   # one attempt per window, whatever it finds
            try:
                with ctx.locked():
                    plan = plan_claude_login(ctx, ctx.load_state(), seat)
                if plan is None:
                    return None
                how, blob, raw = plan
                # The state flock is never held across this network call (locked()'s contract).
                verdict = _verify_claude_login(
                    blob, get, usage_mod.claude_user_agent(getattr(ctx, "claude_bin", None)))
                # A disproved token is a dead seat whatever its location; a snapshot we would WRITE
                # needs positive proof, since a stale one can cost every process on this seat.
                if verdict == "dead" or (how == "restore" and verdict != "ok"):
                    return None
                with ctx.locked():
                    if not apply_claude_login(ctx, seat, how, blob, raw):
                        return None
            except Exception:
                return None   # e.g. a locked keychain: nothing a restart can fix
            clear()
            why = ("auto-switch is off, so restart claude to pick it up"
                   if not _auto_switch_is_on() else
                   None if _capture_claude_resume() else
                   "this session couldn't be identified for resume; restart claude yourself")
            if why:
                # Left alive: its redraws of the same banner must not re-decide every frame.
                scan["next_probe"] = time.monotonic() + PROBE_COOLDOWN_S
                notify(f"claude: {seat} was signed out of this session — its login is back; {why}")
                return False
            hit.update({"reason": "relogin", "email": seat, "active": seat, "hard": False})
            return True

        while True:
            if key_runtime is not None:
                # Interactive key sessions remain PTY sessions. app-server cannot own a TUI, and
                # subscription probes/credential reconciliation have no meaning for this child.
                if not _key_approval_current(cold_start=key_cold_start):
                    return EXIT_GAVE_UP
                argv = _key_command()
                session_mod.SELF_RESTART = False   # a paid child never restarts itself
                session_mod.RESTART_BLOCKER = "pinned" if pin else "paid"
                notify(f"{key_seat['label']} is taking the floor ✨ — {key_runtime.model}, paid per token; "
                       + ("your work's coming with you" if key_session else "ready for your work"))
                mark_session(ctx.data_dir, tool, key_runtime.seat_id,
                             thread=key_session[0] if key_session else resume_thread,
                             **({"pin": pin, "key_seat": key_seat} if pin else {}))
                source = None
                if tool == "codex":
                    roots = [key_runtime.home / "sessions"]
                    source = rollout.RolloutWatcher(roots, cwd=os.getcwd(), started_at=now(),
                                                    before=rollout.scan_rollouts(roots))
                reported = False

                def key_tick():
                    nonlocal reported, ledger_claimed
                    # The existing PTY heartbeat owns this stop too, including silent children.
                    # Return through its normal SIGTERM/flush path; keep the private session home.
                    if not ctx.load_state().settings()["key_fallback"]:
                        notify(f"{tool}: paid use is off — stopping the session and new requests; "
                               "the turn already sent may still bill. your session is saved for later")
                        return True
                    if pin and session_mod.end_requested(ctx.data_dir, tool, pin):
                        notify(f"{tool}: ending this pinned session — your work is saved for resume")
                        return True
                    # Paid children (including pins) never enter subscription recovery or manual
                    # switch decisions. Freeing or selecting a subscription cannot move this child.
                    signals = source.poll() if source is not None else ()
                    if source is not None and source.unambiguous and source.meta.get("id"):
                        thread = source.meta["id"]
                        if thread != ledger_claimed:
                            try:
                                session_mod.claim_thread(ctx.data_dir, tool, thread)
                                ledger_claimed = thread
                            except OSError:
                                pass
                    if not reported and any(sig.kind == "limit" for sig in signals):
                        notify(f"{tool}: {key_runtime.model}'s paid-per-token seat reported a limit "
                               f"— your session is still here")
                        reported = True
                    return False

                try:
                    # Setup, session marking and notification can all yield to a settings writer.
                    # Re-read at the last boundary, with no work between this check and spawn.
                    if not _key_approval_current(cold_start=key_cold_start):
                        return EXIT_GAVE_UP
                    if exec_job is not None:
                        return exec_spawn(argv, lambda chunk: False, on_tick=key_tick, env=key_env,
                                          stdin_null=bool(key_session))
                    return spawn(argv, lambda chunk: False, on_tick=key_tick, env=key_env)
                finally:
                    if source is not None:
                        source.close()
                    if pin:
                        try:
                            keyhome.publish_resume(ctx, key_runtime)
                        except Exception:
                            notify(f"{tool}: couldn't make the resume copy; your work is still saved "
                                   f"in {key_runtime.home}")
            if exec_job is not None and resuming:
                # Every hop path checked _exec_blocker() first, so the thread is known here; and
                # resume_argv refuses rather than ever building the TUI's `codex resume`.
                argv = exec_job.resume_argv(build_cmd(ctx, tool, [])[0], exec_thread)
            else:
                argv = resume_cmd(ctx, tool) if resuming else build_cmd(ctx, tool, args)
                if resuming and resume_thread:
                    argv = [argv[0], "resume" if tool == "codex" else "--resume", resume_thread]
                    if tool == "claude" and auto_continue:
                        argv = [*argv, AUTO_CONTINUE_PROMPT]
            auto_continue = False
            if tool == "claude":
                claudesync.converge(ctx)
                claudehome.prepare_all(ctx)
            with ctx.locked():
                st = ctx.load_state()
                # The seat could have gone during the preparation above; never fall back from it.
                if (handed_seat and relaunch_seat == handed_seat
                        and not _restart_seat_usable(st, tool, handed_seat)):
                    notify(f"{tool}: {handed_seat} can't take this session right now. Your work "
                           f"is saved: start {tool} again when it can.")
                    return EXIT_GAVE_UP
                handed_seat = None
                launch_email = (relaunch_seat if relaunch_seat and st.get_seat(tool, relaunch_seat)
                                else st.active(tool))
                relaunch_seat = None
                # A click between the previous handoff and this launch may have moved active.
                # Keep the child's actual credentials and its recorded launch seat together.
                _activate_home(launch_email)
            if launch_email:
                mark_session(ctx.data_dir, tool, launch_email, thread=_ledger_thread())
            # ``reason`` is set ONLY for a fully approved stop. ``handled`` also covers matches that
            # deliberately leave this child alive, preventing the post-exit safety net from turning
            # that same banner into a re-derived hop after the child later exits on its own.
            hit = {
                "reason": None,       # None | "manual" | "crossing" | "limit" | "auth" | "revoked" | "relogin" | "handover" | "model" | "engine"
                "email": None,        # exact pre-flight landing seat
                "active": None,       # seat the still-live child was using
                "hard": False,
                "handled": False,
                "frm": None,          # the billed seat a crossing restart leaves (spends from)
            }
            buf.clear()

            # --- structured signals beside this child -------------------------------------------
            # Snapshot the sessions tree BEFORE the spawn so the child's own rollout file is
            # identified by what moves afterwards (a RESUMED thread keeps appending to its original
            # dated file, so the date in the path proves nothing). Aware datetimes only — the
            # watcher gates every replayed line on its timestamp.
            launch_cwd = os.getcwd()
            spawn_at = now()
            rollout_source = None
            transcript_watcher: claudetranscript.TranscriptWatcher | None = None
            if tool == "codex":
                roots = rollout.sessions_roots(ctx, launch_email)
                rollout_source = rollout.RolloutWatcher(
                    roots, cwd=launch_cwd, started_at=spawn_at, before=rollout.scan_rollouts(roots),
                    accept=_exec_accept if exec_job is not None else None)
            elif tool == "claude":
                transcript_watcher = claudetranscript.TranscriptWatcher(None, spawn_at)
            tick = {
                "state_mtime": 0,             # last seen st_mtime_ns of state.json (cheap change gate)
                "seen_rev": None,             # last seen state revision (mtime can move without data)
                "blocked": False,             # a confirmed limit could not be acted on (yet)
                "blocked_until": 0.0,         # monotonic: suppress re-deciding an unlandable limit
                "gui_switch_notified": False,
                "pending_click": None,        # a Claude seat clicked while busy: taken once quiet
                "healthy_at": None,           # monotonic of the last structured "still has headroom"
                "last_structured": None,      # last structured limit signal (post-exit evidence)
                "last_output": time.monotonic(),   # the child's last PTY output (handover waits)
                "child_binary": enginerestart.binary_identity(argv[0]),
                "restart_cli": False,
                "engine_next": 0.0,           # monotonic: next look for a newer engine
                "engine_probe": None,         # {"for", "done", "target"}: who the wrapper runs now
                "engine_argv": None,          # what to exec once the child has stopped
                "engine_claude": None,        # provisional resolution and safe picker argv
            }

            def _tick_state() -> bool:
                """Engine state as a signal: another process may have rested the seat we run on.

                This is the field regression — the menubar's usage poll rested the exhausted seat
                and made the sibling active, but the live child never hopped because nothing fed
                that back in. One os.stat per tick, a lock-free read only when it changed (state
                writes are atomic temp+os.replace, so a reader never sees a torn file).
                """
                nonlocal seen_manual_switch
                # A click that arrived while Claude was busy waits here until the child is
                # quiet, as long as the user hasn't picked something else since.
                waiting = tick["pending_click"]
                if waiting is not None and _quiet():
                    tick["pending_click"] = None
                    snap = ctx.load_state()
                    if (waiting != running_seat() and snap.active(tool) == waiting
                            and snap.get_seat(tool, waiting) is not None):
                        if _take_choice(waiting, frm=running_seat(), reason="manual"):
                            return True
                try:
                    m = os.stat(ctx.state_file).st_mtime_ns
                except OSError:
                    return False
                if m == tick["state_mtime"]:
                    return False
                tick["state_mtime"] = m
                snap = ctx.load_state()
                if snap.data.get("rev") == tick["seen_rev"]:
                    return False   # touched but unchanged (e.g. an idle poll's rewrite)
                tick["seen_rev"] = snap.data.get("rev")
                request = snap.data["tools"][tool].get("manual_switch")
                billed = running_seat()
                if request != seen_manual_switch:
                    seen_manual_switch = request
                    target = request.get("email") if isinstance(request, dict) else None
                    if (target and target != billed and target == snap.active(tool)
                            and snap.get_seat(tool, target) is not None
                            and ctx.snapshot_get(tool, target)):
                        if kinds is not None and not kinds.approved(
                                snap, tool, billed, target, now(), home=launch_email):
                            # The click would carry THIS session across business/personal: ask
                            # for it, like any other crossing, instead of moving.
                            _ask_again(billed, target)
                        else:
                            if _take_choice(target, frm=billed, reason="manual"):
                                return True
                        # Not moved by the click: the checks below still apply to this tick.
                pending = crossing["pending"]
                if pending is not None and kinds.approved(snap, tool, *pending, now(),
                                                          home=launch_email):
                    # The user approved the crossing this session asked for: same path as a click.
                    crossing["pending"] = None
                    if pending[0] == billed:
                        return _take_choice(pending[1], frm=billed, reason="crossing")
                # ALWAYS the seat this child is billed to: CODEX_HOME is process-global and
                # ``active`` may already point somewhere else.
                seat = snap.get_seat(tool, billed) or {}
                until = parse_iso(seat.get("limited_until"))
                # "reactive" is our OWN weakest guess (a stdout match); it must never be read back
                # as if it were someone else's evidence, or a false positive becomes a hop.
                rested_by_other = (until is not None and until > now()
                                   and seat.get("limit_source") in ("usage", "hard"))
                if rested_by_other:
                    if time.monotonic() >= tick["blocked_until"]:
                        return _tick_decide(reason="limit",
                                            hard=(seat.get("limit_source") == "hard"),
                                            reset_at=seat.get("limited_until"),
                                            source=seat.get("limit_source"),
                                            detail=seat.get("limit_detail"))
                elif snap.active(tool) != billed and not tick["gui_switch_notified"]:
                    # A healthy seat the user simply re-pointed in the GUI. Never kill for that.
                    tick["gui_switch_notified"] = True
                    notify(f"{tool} is still running on {billed}; your new seat applies to "
                           f"the next session")
                return False

            def _take_choice(target: str, *, frm: str | None, reason: str) -> bool:
                """The user chose ``target`` (a click, or approving a crossing): stop for a
                restart there. A click is not vetoed by auto-switch or the automatic hop budget;
                an approved crossing is an automatic move the user allowed, so it needs
                auto-switch on and a target that is still usable now."""
                if reason == "crossing":
                    if not _auto_switch_is_on():
                        return False
                    if not _seat_usable(target, frm=frm):
                        return False   # it rested or signed out since: nothing to take
                if reason == "manual" and tool == "claude" and not _quiet():
                    if tick["pending_click"] != target:
                        notify(f"{tool} is busy — it moves to the new seat once it's idle")
                    tick["pending_click"] = target
                    return False
                exec_why = _exec_blocker()
                if exec_why:
                    # Not even an explicit choice may kill a job we could not continue.
                    _exec_stay(exec_why)
                    tick["gui_switch_notified"] = True
                    return False
                if tool == "claude" and not _capture_claude_resume():
                    notify("claude: couldn't identify this session for resume — staying on this seat")
                    tick["gui_switch_notified"] = True
                    return False
                active = frm
                if reason == "crossing":
                    # Never kill for a move that can't be committed: the approval must still be
                    # there, and the commit after the exit compares against what active is NOW.
                    if not _approval_holds(frm, target):
                        _ask_again(frm, target)
                        return False
                    active = ctx.load_state().active(tool)
                hit.update(reason=reason, email=target, active=active, frm=frm, hard=False,
                           handled=True)
                return True

            def _tick_decide(**kw) -> bool:
                if _decide_and_maybe_stop(**kw):
                    return True
                # Nowhere to land (or no budget): don't re-decide — and re-notify — every 2s.
                tick["blocked"] = True
                tick["blocked_until"] = time.monotonic() + TICK_BLOCK_S
                return False

            def _tick_recover() -> bool:
                """Stuck on a rested seat — has a sibling come back yet?

                A confirmed limit with nowhere to land leaves the child running, and until now the
                only thing that ever changed afterwards was the advisory watcher PRINTING that a
                seat had freed. The session stayed on the dead seat. The missing half is this: a
                rest usually expires by the CLOCK, with nobody writing state.json at all, so the
                mtime gate in _tick_state can never notice it. Hence a time-driven re-check, but
                only once we are actually blocked and only every TICK_BLOCK_S — otherwise a healthy
                session would parse state on every tick for nothing.

                Same contract as every other path: the seat we run on must still be credibly rested
                (never our own "reactive" guess), there must be a real landing seat, and the switch
                budget must allow it — the decision tail re-checks all three anyway.
                """
                if not tick["blocked"] or time.monotonic() < tick["blocked_until"]:
                    return False
                tick["blocked_until"] = time.monotonic() + TICK_BLOCK_S
                snap = ctx.load_state()
                billed = running_seat()
                seat = snap.get_seat(tool, billed) or {}
                until = parse_iso(seat.get("limited_until"))
                if until is None or until <= now():
                    if crossing["requested"]:
                        # Its own seat came back: the move this session asked about is moot.
                        with ctx.locked():
                            st = ctx.load_state()
                            _withdraw_crossings(st)
                            st.save()
                    return False   # the seat we are on is not out (any more) — nothing to recover
                if seat.get("limit_source") not in ("usage", "hard"):
                    return False   # only our own weak guess says it is out
                if switches >= max_switches:
                    return False
                sel = choose(snap, tool, origin=billed, home=launch_email,
                             exclude=set(auth_failed) | ({billed} if billed else set()))
                if not (sel.email and sel.available):
                    return False   # still nowhere to go; try again after the next TICK_BLOCK_S
                return _tick_decide(reason="limit",
                                    hard=(seat.get("limit_source") == "hard"),
                                    reset_at=seat.get("limited_until"),
                                    source=seat.get("limit_source"),
                                    detail=seat.get("limit_detail"))

            def _quiet() -> bool:
                """True when the child has been silent on the PTY and all Claude transcript files
                (main session + subagents) have not been written to for HANDOVER_QUIET_S seconds."""
                if time.monotonic() - tick["last_output"] < HANDOVER_QUIET_S:
                    return False
                try:
                    threshold = time.time() - HANDOVER_QUIET_S
                    return all(mtime <= threshold for mtime in _claude_transcripts(ctx).values())
                except Exception:
                    return True

            def _seat_usable(email: str, *, frm: str | None) -> bool:
                with ctx.locked():
                    st = ctx.load_state()
                    others = set(st.accounts(tool)) - {email}
                    return choose(st, tool, exclude=others, origin=frm,
                                  home=launch_email).available

            def _login_loadable(email: str) -> bool:
                """Would a child launched on ``email`` find a login it can use?"""
                try:
                    with ctx.locked():
                        return plan_claude_login(ctx, ctx.load_state(), email) is not None
                except Exception:
                    return False   # e.g. a locked keychain: no restart into "not logged in"

            def _tick() -> bool:
                if key_request is not None:
                    answer = _poll_key()
                    if answer == "approved":
                        if not _key_approval_current():
                            return False  # settings/recovery raced the answer: do not kill the TUI
                        hit.update(reason="key", handled=True)
                        return True
                    if answer not in ("pending", "declined", "withdrawn"):
                        hit.update(reason="key_expired", handled=True)
                        return True
                    if answer == "pending":
                        return False
                    if answer == "withdrawn":
                        return False  # withdrawing paid consent must not stop a subscription child
                signals = rollout_source.poll() if rollout_source is not None else ()
                if tool == "codex":
                    if exec_job is not None:
                        _exec_thread_known()
                    else:
                        _ledger_attach()
                # Claude: follow THIS child's own transcript — the session it was pinned to.
                # Another terminal on the same seat writes its own file; never attach to that.
                if transcript_watcher is not None:
                    if transcript_watcher._main is None and resume_thread:
                        try:
                            path = _claude_session_transcript(ctx, launch_email, resume_thread)
                            if path is not None:
                                transcript_watcher.attach(path)
                        except Exception:
                            pass
                    try:
                        for t_event in transcript_watcher.poll():
                            if isinstance(t_event, claudetranscript.LimitHit):
                                reset = (iso(datetime.fromtimestamp(t_event.reset_at,
                                                                     tz=timezone.utc))
                                         if t_event.reset_at else None)
                                if _tick_decide(reason="limit", hard=False,
                                                reset_at=reset, source="usage",
                                                detail=t_event.window):
                                    return True
                            elif isinstance(t_event, claudetranscript.Revoked):
                                if _tick_decide(reason="revoked", hard=False, reset_at=None,
                                                source="usage"):
                                    return True
                            elif isinstance(t_event, claudetranscript.AuthFailed):
                                if time.monotonic() < scan["next_probe"]:
                                    pass
                                elif _probe("auth") != "dismiss":
                                    if _decide_and_maybe_stop(reason="auth", clear=buf.clear):
                                        return True
                    except Exception:
                        pass
                for sig in signals:
                    if sig.kind == "healthy":
                        tick["healthy_at"] = time.monotonic()
                        continue
                    tick["last_structured"] = sig   # recorded even when we don't act (post-exit)
                    if time.monotonic() < tick["blocked_until"]:
                        # Already decided this and could not act. A user pressing "continue" on a
                        # maxed seat writes a fresh usage_limit_exceeded per turn, and each one
                        # would otherwise cost a forced fetch (the hard landing pre-flight).
                        continue
                    if not rollout_source.unambiguous:
                        # Two sessions share this cwd, so the file may not be ours. A wrong
                        # attachment must never kill a healthy session on its own — require the
                        # endpoint to agree before acting, on the SAME cooldown stdout probes use
                        # so a burst of lines cannot hammer the endpoint.
                        if time.monotonic() < scan["next_probe"]:
                            continue
                        if _probe("limit") != "confirmed":
                            scan["next_probe"] = time.monotonic() + PROBE_COOLDOWN_S
                            continue
                    if _tick_decide(reason="limit", hard=sig.hard, reset_at=sig.reset_at,
                                    source=("hard" if sig.hard else "usage"), detail=sig.detail):
                        return True
                if exec_job is not None and exec_claimed is None:
                    _exec_thread_known()   # claim it as soon as it is ours, before a sibling looks
                # (c) engine state, then (d) the clock: a seat that frees while we are stuck must
                # actually carry the session over, not merely be announced.
                return (_guarded(_tick_state) or _guarded(_tick_recover)
                        or _guarded(_tick_engine))

            def _engine_target(newest: str | None) -> str | None:
                """The newer wrapper, probed off this thread: a probe can take 30s and the tick
                shares a thread with the terminal's I/O. None until an answer has arrived."""
                at = time.monotonic()
                probe = tick["engine_probe"]
                if (probe is None or probe["for"] != newest
                        or (probe["done"] and probe["target"] is None
                            and at - probe["at"] >= ENGINE_REPROBE_S)):
                    probe = tick["engine_probe"] = {"for": newest, "done": False, "target": None,
                                                    "at": at}

                    def _probe_wrapper() -> None:
                        probe["target"] = enginerestart.target_engine(allow_equal=newest is None)
                        probe["done"] = True
                    threading.Thread(target=_probe_wrapper, daemon=True).start()
                return probe["target"] if probe["done"] else None

            def _engine_can_see_work() -> bool:
                return True

            def _engine_idle_blocker(at: float) -> str | None:
                quiet = enginerestart.RESTART_QUIET_S
                if at - tick["last_output"] < quiet:
                    return "busy_output"
                if USER_INPUT.draft:
                    return "draft"
                if USER_INPUT.last_input is not None and at - USER_INPUT.last_input < quiet:
                    return "busy_input"
                if tool == "claude":
                    try:
                        threshold = time.time() - quiet
                        if any(mtime > threshold for mtime in _claude_transcripts(ctx).values()):
                            return "transcript_busy"
                    except Exception:
                        pass
                return "descendants" if enginerestart.has_late_descendants(os.getpid()) else None

            def _claude_cwd_ambiguous() -> bool:
                return tool == "claude" and any(
                    record["pid"] != os.getpid() and _same_cwd(record.get("cwd"), launch_cwd)
                    for record in session_mod.active_sessions(ctx.data_dir, "claude"))

            def _resolve_claude_restart(original, moved, *, sibling):
                nonlocal seen_foreign
                result = _claude_restart_thread(
                    ctx, launch_cwd, claude_before or {}, original, moved, sibling=sibling,
                    fallback=seen_foreign, seen_candidates=seen_candidates)
                seen_foreign |= result[3]  # Refused/deferred attempts still belong to this child.
                return result

            def _engine_thread() -> tuple[bool, str | None, str | None]:
                """(known, thread, blocker): can this session be named for a resume, and as what."""
                if tool == "claude":
                    # Certificate recovery still needs the original exact conversation. Only an
                    # idle engine restart has permission to choose the newest transcript.
                    thread = resume_thread if _claude_resumable() else None
                    for path, stamp in _claude_transcripts(ctx).items():
                        if ((claude_before or {}).get(path) != stamp and path.stem != thread
                                and _claude_transcript_meta(path).get("cwd") == launch_cwd):
                            return False, None, "unknown_thread"
                    return True, thread, None
                # A sibling's or a subagent's log can look like ours, and resuming the wrong
                # conversation is far worse than staying: be the only Codex here, on our own log.
                if rollout_source is None or rollout_source.attached is None \
                        or not rollout_source.unambiguous \
                        or len(session_mod.active_sessions(ctx.data_dir, "codex")) != 1 \
                        or rollout_source.other_interactive_logs():
                    return False, None, "unknown_thread"
                meta = rollout.session_meta(rollout_source.attached) or {}
                thread = meta.get("id")
                if meta.get("source") != "cli" or meta.get("cwd") != launch_cwd \
                        or not isinstance(thread, str) or not thread:
                    return False, None, "unknown_thread"
                # If nothing was typed here, a log that moved can only be a since-exited sibling's.
                if (USER_INPUT.last_input is None and thread != resume_thread
                        and thread not in user_args):
                    return False, None, "unknown_thread"
                try:
                    changed = rollout_source.attached.stat().st_mtime
                except OSError:
                    return False, None, "unknown_thread"
                quiet = time.time() - changed >= enginerestart.RESTART_QUIET_S
                return quiet, thread, None if quiet else "busy_output"

            def _engine_report(can_restart: bool, blocker: str | None) -> bool:
                # Called only by the interval-limited engine tick. Seat hops retain these globals
                # in their existing mark_session writes; unchanged diagnostics cost no write.
                if (can_restart, blocker) != (session_mod.SELF_RESTART, session_mod.RESTART_BLOCKER):
                    session_mod.SELF_RESTART = can_restart
                    session_mod.RESTART_BLOCKER = blocker
                    session_mod.update_restart_diagnostics(ctx.data_dir, tool)
                return False

            def _tick_engine() -> bool:
                """Resume an idle session on a newer engine or a replaced CLI binary."""
                at = time.monotonic()
                if at < tick["engine_next"]:
                    return False
                tick["engine_next"] = at + enginerestart.CHECK_INTERVAL_S
                blocker = (launch_blocker if not could_restart else
                           "not_routed" if not _engine_can_see_work() else
                           "moved" if tool != "claude" and USER_INPUT.moved else None)
                if blocker:
                    return _engine_report(False, blocker)
                state = ctx.load_state()
                if not state.settings().get("engine_restart", True):
                    return _engine_report(False, "setting_off")
                if key_request is not None:
                    return _engine_report(True, "key_pending")
                if toolupdate.installation_in_progress(state.data, tool):
                    return _engine_report(True, "tool_installing")
                newest = enginerestart.newer_writer(state.data)
                cli_changed = enginerestart.binary_changed(
                    tick["child_binary"], enginerestart.binary_identity(build_cmd(ctx, tool, [])[0]))
                if newest is None and not cli_changed:
                    return _engine_report(True, None)
                # Sibling verification invokes ps. Until an update exists there is no restart
                # candidate to disambiguate; known conversations need a scan only at resolution.
                if tool == "claude" and (USER_INPUT.moved or resume_thread is None) \
                        and _claude_cwd_ambiguous():
                    return _engine_report(False, "ambiguous_cwd")
                blocker = _engine_idle_blocker(at)
                if blocker:
                    return _engine_report(True, blocker)
                # The app being up means its update has finished, and that the restarted engine
                # supervises rather than falling to stock on some other login. A floor above us
                # would skip this engine's own cleanup, so that terminal is left alone too.
                if not appalive.app_running(ctx.data_dir):
                    return _engine_report(True, "app_not_running")
                if ctx.credential_writer_block():
                    return _engine_report(True, "credential_floor")
                target = _engine_target(newest)
                if target is None:
                    return _engine_report(True, "no_target")
                if tool == "claude":
                    known, thread, blocker, fallback = _resolve_claude_restart(
                        resume_thread, USER_INPUT.moved,
                        sibling=_claude_cwd_ambiguous())
                else:
                    known, thread, blocker = _engine_thread()
                # A relaunched child already runs without the flags it was first given, on purpose
                # in a model fallback's case: reopen what is running, not what was typed.
                if not known or (resuming and not thread):
                    return _engine_report(False, blocker or "unknown_thread")
                rest = enginerestart.restart_args(tool, [] if resuming else user_args, thread)
                if rest is None:
                    return _engine_report(False, "flags")
                with ctx.locked():
                    final = ctx.load_state()
                    if not _restart_seat_usable(final, tool, running_seat()):
                        return _engine_report(True, "seat_unusable")
                    # An installer may have started since the tick's first state read.
                    if toolupdate.installation_in_progress(final.data, tool):
                        return _engine_report(True, "tool_installing")
                if tool == "claude":
                    # The scan (and seat check) can race a new supervisor registering its cwd.
                    # Re-evaluate with that sibling before committing a provisional selection.
                    if _claude_cwd_ambiguous():
                        known, thread, blocker, fallback = _resolve_claude_restart(
                            resume_thread, USER_INPUT.moved, sibling=True)
                        if not known or (resuming and not thread):
                            return _engine_report(False, blocker or "unknown_thread")
                        rest = enginerestart.restart_args(
                            tool, [] if resuming else user_args, thread)
                        if rest is None:
                            return _engine_report(False, "flags")
                    picker = enginerestart.restart_args(
                        tool, [] if resuming else user_args, None, claude_picker=True)
                    if picker is None:
                        return _engine_report(False, "flags")
                    tick["engine_claude"] = {
                        "original": resume_thread, "moved": USER_INPUT.moved,
                        "fallback": fallback, "picker": [target, "run", tool, *picker],
                    }
                if tool == "codex":
                    # Nobody chose this launch: Codex's update prompt would be waiting for whoever
                    # comes back, with Enter meaning "update now".
                    rest = [*rest, "-c", "check_for_update_on_startup=false"]
                if newest is None and not enginerestart.binary_changed(
                        tick["child_binary"], enginerestart.binary_identity(build_cmd(ctx, tool, [])[0])):
                    return _engine_report(True, None)
                tick["restart_cli"] = newest is None
                tick["engine_argv"] = [target, "run", tool, *rest]
                _engine_report(True, None)
                hit.update(reason="engine", active=running_seat(), handled=True)
                update = "updated CLI" if newest is None else f"new engine ({newest})"
                notify(f"{tool}: restarting on the {update}, resuming your work ✨")
                if tool == "claude":
                    tick["engine_claude"]["stopped_at"] = time.time_ns()
                return True

            def on_output(chunk: bytes) -> bool:
                tick["last_output"] = time.monotonic()
                return _guarded(_on_output, chunk)

            def _on_output(chunk: bytes) -> bool:
                if key_request is not None:
                    return False  # consent is polled by the heartbeat, not by redrawn banners
                buf.extend(chunk)
                del buf[:-4096]  # keep a rolling tail
                text = buf.decode("utf-8", "replace")
                if detect_refresh_revoked(tool, text):
                    return _decide_and_maybe_stop(reason="auth", refresh_revoked=True,
                                                  clear=buf.clear)
                hard = detect_hard_limit(tool, text)
                if hard:
                    reason = "limit"
                elif detect_logged_out(tool, text):
                    # Claude's own banner shape, so like the codex revocation above it is read even
                    # with prose scanning off; a restore that did not take falls through to "auth".
                    hit["handled"] = True
                    if hit["reason"] == "relogin":
                        return True   # already stopping for the restart; redraws change nothing
                    if time.monotonic() < scan["next_probe"]:
                        buf.clear()
                        return False
                    restarted = _relogin(buf.clear)
                    if restarted is not None:
                        return restarted
                    reason = "auth"
                else:
                    if not scan["on"]:
                        return False
                    reason = detect_event(tool, text)  # one ANSI strip per chunk
                    if reason is None:
                        return False
                    hit["handled"] = True
                if reason == "limit" and tick["healthy_at"] is not None \
                        and time.monotonic() - tick["healthy_at"] < PROBE_COOLDOWN_S:
                    # The child ITSELF just recorded near-empty windows in its rollout. Structured
                    # evidence outranks prose, so the text is a false positive — and dismissing it
                    # here costs no network call at all.
                    hit["handled"] = True
                    buf.clear()
                    _dismissed()
                    return False
                if hard:
                    if (rollout_source is not None and rollout_source.attached is not None
                            and rollout_source.unambiguous):
                        # We are tailing THIS child's own session log: the banner is a hint, the
                        # JSONL is the fact. Wait for the structured event instead of killing on a
                        # string whose wording changes between releases. Only a file we know is
                        # ours earns that veto — an ambiguous or provisional attachment must not
                        # silence the fallback, or a wrong guess would disable the banner outright.
                        buf.clear()
                        return False
                    verdict = "confirmed"   # nothing better to consult: the banner is the fallback
                else:
                    if time.monotonic() < scan["next_probe"]:
                        # Same banner/prose redrawn inside the cooldown. It has already been handled,
                        # so neither re-probe nor the exit-time fallback gets a second bite at it.
                        buf.clear()
                        return False
                    verdict = _probe(reason)
                hit["handled"] = True
                if verdict == "dismiss":
                    buf.clear()  # don't re-trip on the text still sitting in the rolling tail
                    _dismissed()
                    return False
                if reason == "limit" and verdict == "unknown":
                    # Endpoint down / 429 / stale token is absence of evidence, never authority to
                    # Ctrl-C a live session. Rate-limit repeated probes without spending the proven
                    # false-alarm budget, and tell the user only once.
                    if not scan["unknown_notified"]:
                        notify(f"{tool}: couldn't verify — staying on this seat")
                        scan["unknown_notified"] = True
                    buf.clear()
                    _unknown()
                    return False
                # Confirmation alone is insufficient — the shared tail decides. Auth banners remain a
                # separate trusted signal: a successful usage call dismissed them above; otherwise the
                # token-dead seat is excluded for every later decision in this run. A 403 reached
                # through a limit banner is the same leave-this-seat decision, but never a rest.
                decision_reason = "revoked" if verdict == "revoked" else reason
                return _decide_and_maybe_stop(reason=decision_reason, hard=hard, clear=buf.clear)

            # Inject --settings status-line hook for Claude (OAuth seats only; not key seats).
            # Skip injection if the user already passed their own --settings on the command line
            # so we never override their invocation.
            if (tool == "claude" and launch_email and key_runtime is None
                    and not any(a == "--settings" or a.startswith("--settings=")
                                for a in argv)):
                seat_id = _seat_id_for(ctx, launch_email)
                if seat_id:
                    try:
                        from . import claudestatusline as _csl
                        settings_json = _csl.settings_arg(ctx, seat_id)
                        argv = [argv[0], "--settings", settings_json, *argv[1:]]
                    except Exception:
                        pass

            # Shared transcript deltas identify resumed Claude sessions, across seat homes.
            if tool == "claude":
                claude_before = _claude_transcripts(ctx)
                seen_foreign = False
                seen_candidates: set[str] = set()
            child_started = True
            USER_INPUT.reset()
            if tool == "claude":
                claude_exit_verifications.clear()
                env = _claude_env(ctx, launch_email)
                status = spawn(argv, on_output, on_tick=_tick, env=env)
                _sync_claude_home(launch_email)
                _capture_claude_resume()
            elif exec_job is not None:
                status = exec_spawn(argv, on_output, on_tick=_tick, stdin_null=resuming)
            else:
                status = spawn(argv, on_output, on_tick=_tick)  # NO lock held here
            if rollout_source is not None and exec_job is not None:
                # codex exec writes its limit line and quits, often inside one heartbeat. Read the
                # rest of its log now, so the exit paths below see it and know the thread.
                for sig in rollout_source.poll(force_attach=True):
                    if sig.kind != "healthy":
                        tick["last_structured"] = sig
                _exec_thread_known()
            if rollout_source is not None:
                if hit["reason"] == "manual":
                    rollout_source.poll(force_attach=True)
                if (hit["reason"] == "manual" and rollout_source.attached is not None
                        and rollout_source.unambiguous):
                    meta = rollout.session_meta(rollout_source.attached) or {}
                    thread = meta.get("id")
                    if isinstance(thread, str) and thread:
                        resume_thread = thread
                rollout_source.close()
            if transcript_watcher is not None:
                transcript_watcher.close()

            if hit["reason"] == "engine":
                if tool == "claude":
                    selected = tick["engine_claude"]
                    # spawn has stopped and drained the child, including its final session save.
                    # Capture may have learned an ID on exit; resolve against the same original,
                    # movement evidence and before-snapshot as the provisional selection instead.
                    known, thread, _, fallback = _resolve_claude_restart(
                        selected["original"], selected["moved"], sibling=_claude_cwd_ambiguous())
                    if _claude_cwd_ambiguous():
                        known, thread, _, fallback = _resolve_claude_restart(
                            selected["original"], selected["moved"], sibling=True)
                    after = _claude_transcripts(ctx)
                    missing = seen_candidates.difference(path.stem for path in after)
                    fresh = any(path.stem == thread and stamp > selected["stopped_at"]
                                for path, stamp in after.items())
                    rest = None
                    if known and not (resuming and not thread) \
                            and not (fallback and not selected["fallback"]) \
                            and (not missing or fresh):
                        rest = enginerestart.restart_args(
                            tool, [] if resuming else user_args, thread)
                    if rest is None:
                        # The child is already stopped: keep the terminal usable without guessing
                        # a conversation. A vanished candidate's ordering is lost; require a save
                        # after stop began before accepting any survivor. Flags were prevalidated.
                        tick["engine_argv"] = selected["picker"]
                        update = "updated CLI" if tick["restart_cli"] else "new engine"
                        notify(f"claude: restarted on the {update} — pick your conversation")
                    else:
                        tick["engine_argv"] = [*tick["engine_argv"][:3], *rest]
                # Raised so the cleanup below still runs before the process is replaced.
                raise enginerestart.EngineRestart(tick["engine_argv"], seat=hit["active"])

            if key_request is not None:
                if status < 0 or status in _ABORT_EXITS:
                    return status  # a user abort cancels the invitation along with the session
                # Some tools exit while their invitation is pending. The consent still has a
                # deadline; wait on the heartbeat without a PTY, never the hours-long rest timer.
                answer = _wait_key()
                if answer == "approved":
                    hit.update(reason="key", handled=True)
                elif answer == "withdrawn":
                    hit.update(reason="key_withdrawn", handled=True)
                elif answer != "declined":
                    hit.update(reason="key_expired", handled=True)
            if hit["reason"] in ("key_expired", "key_withdrawn"):
                return EXIT_GAVE_UP
            if hit["reason"] == "key":
                if _activate_key():
                    continue
                return EXIT_GAVE_UP

            if hit["reason"] == "relogin":
                # Same seat, same session: the login is back where this child reads it, so only
                # the process restarts. It counts against the relaunch budget like any hop.
                notify(f"claude: {launch_email} was signed out of this session — restored its "
                       f"login, resuming your work ✨")
                relaunch_seat = launch_email
                switches += 1
                resuming = True
                continue

            if hit["reason"] == "manual":
                # The child has flushed its session. Re-read the selection so rapid clicks
                # during shutdown cannot restore an older choice (including a switch back).
                with ctx.locked():
                    state = ctx.load_state()
                    target = state.active(tool)
                    if (not target or state.get_seat(tool, target) is None
                            or not ctx.snapshot_get(tool, target)):
                        notify(f"{tool}: selected seat is no longer available; resume after choosing a seat")
                        return status
                    # A click across business/personal rode on the user's approval: spend it.
                    lapsed = not _spend_crossing(state, hit["frm"], target)
                    if not lapsed:
                        _commit_switch(state, target)
                    seen_manual_switch = state.data["tools"][tool].get("manual_switch")
                if lapsed:
                    # It lapsed while the child stopped: carry on where it was, and ask again.
                    _ask_again(hit["frm"], target)
                    relaunch_seat = hit["frm"]
                    resuming = True
                    continue
                relaunch_seat = target
                mark_session(ctx.data_dir, tool, target, thread=_ledger_thread())
                notify(f"{tool}: switching to {target}, resuming your work")
                resuming = True
                continue

            # The child exited right after its OWN log recorded a limit (codex often just ends the
            # turn with `usage_limit_exceeded` and quits). That is positive, structured evidence in
            # hand — it does not need the usage endpoint to agree, which is the difference that
            # matters when the endpoint is 401/429/unreachable. It goes through the SAME decision
            # tail as every live signal, so it realigns the active pointer, pre-flights the landing
            # seat and respects the switch budget exactly like a mid-session hop; when it approves,
            # ``hit`` is filled and the shared commit below carries the work over. Same guards as
            # the safety net: a clean exit is a real completion and an abort is not a limit, so
            # neither is ever second-guessed.
            sig = tick["last_structured"]
            if (hit["reason"] is None and sig is not None and sig.kind == "limit"
                    and status > 0 and status not in _ABORT_EXITS):
                _decide_and_maybe_stop(reason="limit", hard=sig.hard, reset_at=sig.reset_at,
                                       source=("hard" if sig.hard else "usage"), detail=sig.detail)
                if key_request is not None:
                    if _wait_key() == "approved" and _activate_key():
                        continue
                    if key_answer != "declined":
                        return EXIT_GAVE_UP

            if hit["reason"] is None:
                if hit["handled"]:
                    return status  # recognized but intentionally left alive: surface its own exit
                # No stdout limit banner was caught — but a NON-ZERO exit can be a real limit codex
                # surfaced as a plain error (or one that slipped past after scanning turned off). Last
                # resort: confirm via the usage endpoint; if the active seat is genuinely out and a
                # healthy seat is free (and the switch budget allows), hop + resume so the work
                # continues instead of dying on a maxed seat. A clean (0) exit is a real completion —
                # never second-guess it, and a user abort (Ctrl-C/kill) is not a limit — only a
                # POSITIVE, non-abort failure code is worth a usage check. See handle_exhausted.
                with ctx.locked():
                    auto_switch = bool(ctx.load_state().settings().get("auto_switch", True))
                if (status > 0 and status not in _ABORT_EXITS and switches < max_switches
                        and auto_switch and (tool != "claude" or _capture_claude_resume())
                        and _exec_blocker() is None):
                    ua = (usage_mod.claude_user_agent(getattr(ctx, "claude_bin", None))
                          if tool == "claude" else None)  # subprocess — before the state flock
                    active = running_seat()   # the seat the child was billed to when it exited
                    with ctx.locked():
                        state = ctx.load_state()
                        dec = handle_exhausted(
                            ctx, state, tool, get=get, exclude=auth_failed, user_agent=ua,
                            seat=active, home=launch_email
                        )
                        # handle_exhausted can now hop for TWO different reasons: a real usage limit,
                        # or a 403 (entitlement gone). Decision carries no reason, so read the status
                        # the refresh just persisted — telling a user with a cancelled subscription
                        # that they "hit their usage limit" promises a reset that will never arrive.
                        exit_revoked = ((state.get_seat(tool, active) or {}).get("usage") or {}
                                        ).get("error") == "forbidden" if active else False
                    switched = False
                    if dec.action == "switch":
                        with ctx.locked():
                            state = ctx.load_state()
                            landing = choose(state, tool, exclude=auth_failed, origin=active,
                                             home=launch_email)
                            if (state.settings().get("auto_switch", True)
                                    and state.active(tool) == active and landing.available
                                    and landing.email == dec.email
                                    and _spend_crossing(state, active, dec.email)):
                                _commit_switch(state, dec.email)
                                switched = True
                    if switched:
                        relaunch_seat = dec.email
                        mark_session(ctx.data_dir, tool, dec.email, thread=_ledger_thread())
                        why = ("is no longer entitled" if exit_revoked else "hit its usage limit")
                        notify(f"{active} {why} — hopping to {dec.email}, "
                               f"resuming your work ✨")
                        switches += 1
                        resuming = True
                        auto_continue = True
                        continue
                    if dec.action == "give_up" and dec.unlocks_at:
                        # (``and dec.unlocks_at`` stays: a timestamp-less give_up here means the
                        # exit was NOT a limit — surface the child's own exit code, never wait.)
                        if _wait_and_activate():
                            resuming = True
                            auto_continue = True
                            continue
                        # A revoked active seat is not "resting" — saying so implies waiting will fix
                        # it. Name the real problem so the user knows to sign in / re-subscribe.
                        lead = (f"{active} is no longer entitled and every other {tool} seat is "
                                f"resting" if exit_revoked else f"all {tool} seats are resting")
                        notify(lead
                               + (f"; soonest unlocks at {dec.unlocks_at}" if dec.unlocks_at else ""))
                        return EXIT_GAVE_UP
                return status  # clean exit, or a plain failure — child's real exit code

            # The callback already classified the banner, selected this exact landing seat, and
            # checked the budget while the child was alive. Commit that decision without choose() or
            # another usage fetch on the corpse.
            committed = False
            handoff_blocked = ""
            with ctx.locked():
                state = ctx.load_state()
                # The preference can change after the callback approved the stop but before the
                # child exits.  Do not let that stale approval write a credential swap.
                if not state.settings().get("auto_switch", True):
                    handoff_blocked = "auto-switch was turned off before the handoff completed"
                elif state.active(tool) != hit["active"]:
                    handoff_blocked = "another switch changed the active seat before the handoff completed"
                elif _spend_crossing(state, hit["frm"] or hit["active"], hit["email"]):
                    _commit_switch(state, hit["email"])
                    committed = True
                else:
                    # The approval lapsed while the child was stopping. Its session is saved:
                    # carry on where it was rather than end it, and ask again on the next limit.
                    stay = hit["frm"] or hit["active"]
                    if stay and state.get_seat(tool, stay) is not None:
                        notify(f"{tool}: the approval to continue on {hit['email']} lapsed — "
                               f"resuming your work on {stay}")
                        relaunch_seat = stay
                        switches += 1
                        resuming = True
                        continue
                    handoff_blocked = (f"approval to continue on {hit['email']} lapsed "
                                       f"before the handoff completed")
            if not committed:
                notify(f"{tool} {handoff_blocked}")
                return status
            relaunch_seat = hit["email"]   # launch on the seat committed, whatever moves next
            mark_session(ctx.data_dir, tool, hit["email"], thread=_ledger_thread())
            reason_msg = (
                "needs you to sign in again 🔑" if hit["reason"] == "auth"
                else ("is no longer entitled" if hit["reason"] == "revoked" else "needs a rest 💤")
            )
            notify(f"{hit['active']} {reason_msg} — hopping to {hit['email']}, "
                   f"your work's coming with you ✨")
            switches += 1
            resuming = True
            auto_continue = True
            continue
    finally:
        if kinds is not None:
            try:
                # A session that ended no longer needs the move it (or a click for it) asked about.
                with ctx.locked():
                    st = ctx.load_state()
                    if _withdraw_crossings(st):
                        st.save()
            except Exception:
                pass
        watcher_stop.set()
        if watcher_thread is not None:
            watcher_thread.join()
        # Clear before credential reconciliation so observers never report a session whose child has
        # already exited merely because sync-back is waiting on the state lock or filesystem.
        clear_session(ctx.data_dir, tool)
        if exec_claimed is not None:
            session_mod.release_thread(ctx.data_dir, tool)
        if key_request is not None:
            try:
                # Ctrl-C or an exceptional spawn must not leave a live invitation behind. Use the
                # protocol so a concurrent answer/expiry still wins; consume either terminal result.
                handoff.answer(ctx, key_request, False)
                handoff.resolve(ctx, key_request)
            except Exception:
                pass
        try:
            if key_runtime is not None or pin:
                pass
            elif tool == "codex":
                with ctx.locked():
                    st = ctx.load_state()
                    active = st.active(tool)
                    if active:
                        blob = ctx.snapshot_get("codex", active)
                        if blob and not st.data["tools"][tool].get("stock_logged_out"):
                            ctx.set_live("codex", blob)
            elif child_started:
                _sync_claude_home(launch_email)
        except Exception:
            pass
