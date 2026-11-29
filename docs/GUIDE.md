# ai guest list — full guide

> The [README](../README.md) is the short version. This page has every behaviour in detail:
> switching rules, usage readings, key seats, credentials and safety. For the internal design see
> [`PLAN.md`](PLAN.md).

## What it is

If you pay for more than one AI-coding subscription — say two Codex seats, or Codex **and** Claude —
you've hit this: mid-task, the active account says *"you've reached your usage limit"* and you're
stuck until it resets. **ai guest list** treats each paid subscription as a **seat** on a guest list.
When the seat you're on runs out, it quietly **hops you to another seat of the same tool and resumes
the exact session** (`codex resume` / `claude --resume`; an unattended `codex exec` job continues
with `codex exec resume`) — so your agent keeps working. When every
seat is resting, it tells you which one **unlocks soonest** — or, if you've added an API key as a
seat, offers to carry on at pay-per-token rates once you approve it.

It's two thin pieces over your stock tools:
- a **menubar app** showing live usage + a one-glance status, and
- supervised `cx` / `cl` launchers that wrap stock `codex` / `claude` and do the hop for you.

Your stock `codex` / `claude` and their desktop apps keep working **untouched**. Each Claude seat
has its own Claude Code folder (`~/.account-switcher/clh/<id>`); you sign in there with
`claude auth login`, and Claude Code alone keeps and renews that login — the app never reads,
copies or stores a Claude token. API keys and the Codex factory backup stay in the **macOS
Keychain**; Codex seat snapshots are `0600` files at `~/.account-switcher/ch/<hash>/auth.json`.
Sessions on different accounts never log each other out. In terminals the app supervises, plain
`claude` starts on the seat you select; elsewhere it uses your own `claude auth login`.
The app talks directly to providers for sign-in, usage and model information; your coding sessions
connect through the official tools.

<p align="center">
  <img src="assets/screenshot.png" width="340" alt="The ai guest list popover: a status chip, then one block per tool with the seat on now, how much of its tighter window is left, when it resets and where work goes next; below, one line per other seat with its kind and plan, a resting seat with its return time, and an API-key seat priced per token." />
  <br><sub><i>The popover with fictional accounts, expanded to show all content.</i></sub>
</p>


## Why

- **Stay on the floor.** Hit a limit → hop seats → resume — no manual re-login, no lost context.
- **Switch a running Codex session.** Click any non-active seat's row — or its **switch anyway**
  label, or run `acctsw switch codex EMAIL` — to restart supervised Codex in the same terminal and
  resume the conversation on that seat. A resting seat can be chosen too; its limit applies at
  once, and the row says when it resets. Manual switching works even with auto-switch off. After updating,
  restart existing terminal launchers once so they load the new switching behavior.
- **Claude picks up where it stopped.** When a supervised Claude session's seat hits a limit (or
  its login dies), the session restarts in the same terminal on the next seat with
  `claude --resume`, and the launcher sends one **continue** prompt so the interrupted work goes on
  by itself. Picking another seat by hand restarts and resumes the same way, without the prompt; if
  Claude is busy at that moment, the move waits until the session has been quiet for 10 seconds.
  Claude Code talks to Anthropic directly — the app never sits between it and the API.
- **Work and personal stay apart unless you say so.** Moving a session between a business seat
  (Team/Enterprise) and a personal one (Pro/Max/Plus) asks first — **switch now** or **not now** —
  every time, unless you turn on **switch automatically between business and personal seats**.
  Cross-tier hops (e.g. Max ↔ Team) need no separate plan-tier question.
- **Stays put while a seat works.** It keeps the current seat until that seat runs out, then moves
  to the next available one. If all seats are resting, it picks the one that unlocks soonest.
- **Non-destructive & reversible.** Uninstall restores Codex's original login from its factory
  backup. Claude's own login was never changed; `--purge` also deletes the seat folders and their
  logins.

## Features

- **Auto-switch on limit _or_ dead token** — rate-limited, out of credits, or signed-out/revoked: it
  hops to a healthy same-tool seat and resumes your work; clear "sign in again" message when none is
  ready. Limits are read from Codex's own session events and the usage API's own flags — not from
  screen text — so a reworded banner can't fool it. And if a seat is put to rest while you're working
  on it (the menubar's usage poll notices first), the *running* session hops too. A Claude session
  that shows "Not logged in · Please run /login" gets its seat's verified login back and resumes on
  the same seat; a seat with no usable login hops like a revoked one.
- **Live headroom in the bar** — how much of the 5-hour and weekly window each seat has **left**,
  one row per seat with the active ones first. Codex seats are read from the official usage
  endpoint. Claude seats are never polled: while a supervised session runs, the launcher adds a
  status line to it (yours keeps working; it runs right after) that records the numbers Claude Code
  itself reports. A parked Claude seat shows its last known reading, marked `~` once it is a few
  minutes old, and a seat that never ran a session says so. Both
  windows stay visible: a missing reading shows a dash and a stale one a `~`, never a zero, and the
  popover only raises an alert when there is something to do (sign in, check a subscription). Active seats
  refresh every 30 seconds while the popover is open; background and parked-seat refreshes run
  every three minutes. Provider throttling backs off and keeps the last reading visibly stale.
  When your Mac wakes, every seat is read again within seconds. A request that couldn't reach the
  network at all (Wi-Fi or DNS not up yet) is retried after 30 seconds instead of waiting out the
  rate-limit backoff, so "no reading yet" clears by itself. A seat the provider refused (an ended
  subscription, a revoked login) keeps saying so through network blips and is never offered as
  the next seat until the provider answers differently.
- **Token usage history** — the **token usage** button in the popover header shows tokens per model and
  per seat for each calendar week or month, and per seat for its own weekly limit window or billing
  month where the tool reports one (Codex's token, Claude's profile; otherwise weekly). Count all
  tokens, everything except cache reads, cache reads only, or output only. History goes back as far
  as your local Claude and Codex logs do. A Codex session that moved to another seat is credited by
  the plan its log records (Team vs Business, say) when exactly one seat has that plan. Older Claude
  usage, from before the app tracked which seat ran a session, shows as unattributed. Indexing runs
  in the background and reads only local files. Export all indexed usage as CSV to Downloads with
  one click.
- **Desktop switching** — the menubar moves a confirmed-limited seat to a verified healthy seat of
  the same tool when auto-switch is enabled. With “restart the Codex app after a swap” enabled, a running
  Codex desktop app quits gracefully and reopens; continue in your existing thread. Supervised
  terminal sessions resume automatically. Nearly full seats stay active until a confirmed limit.
- **Zero-touch setup** — installing the app wires `codex` / `claude` to the supervised launchers; when
  the app is closed ordinary work sessions run the stock tool. Sign-in and logout stay protected.
  If your terminals or running sessions use an older engine than the app (e.g. a source checkout
  that wasn't pulled), the popover says so. An engine below the store's minimum writer version
  won't move credentials; a compatible older one still can, so restart it to get current behaviour.
  A session restarts itself in the same terminal when a newer engine or a newer Claude Code /
  Codex CLI is installed, once it has been idle for over an hour with no unsent draft and nothing
  it started still running, and resumes the conversation. A Claude session you moved with `/resume`
  or `/clear` resumes the conversation it last wrote in its folder; if another supervised Claude
  session shares that folder and it can't tell whose conversation changed, it stays and the popover
  says so. If the picture changes while Claude shuts down, it reopens with Claude's own
  conversation picker instead of guessing. `codex exec`, `claude -p`, paid key seats, sessions
  started with a prompt or flags that can't be safely rebuilt, and Codex sessions sharing the Mac
  with another Codex session stay as they are; so do sessions started on older engines, which need
  one manual restart. `acctsw status --json` lists running sessions with a `restart_blocker`
  saying why one hasn't restarted yet. Idle restarts are always enabled, subject to these checks.
- **Claude Code and Codex stay up to date** — every six hours the app checks each CLI with the
  installer it came from (a Homebrew cask or formula, or a global npm install) and installs a newer
  version, then idle sessions restart onto it as above. Claude's native installer already updates
  itself and is left alone; project-local and `npx` copies are never touched. Updates run quietly
  in the background, with one notification when a CLI was updated. Turn it off with **update claude &
  codex** in settings.
- **Switch notifications** — notices are always sent. Mute the app in macOS **System Settings > Notifications**.
- **Add / remove seats** — official browser sign-in, plus a no-browser path for Codex (paste an
  `auth.json`). Claude is browser sign-in only, with `claude auth login` in the seat's own folder.
  Removing a Claude seat deletes its folder and login (after any terminal still on it exits).
- **Rename subscription seats** — click a seat name, edit **Name**, and save; leave it blank to show the email's local part.
- **Pay-per-token key seats** — an API key becomes a seat too, for when every subscription is
  resting or when you want one terminal on a specific model. Paid use is off by default,
  and confirmation is on by default. One switch stops every paid session. See [below](#bring-your-own-key).
- **Few settings** — auto-switch, supervise terminals, restart the Codex app, switching between
  business and personal seats without asking, update claude & codex, and the two paid-key switches.
  Everything else (idle restarts, keeping parked seats signed in) is always on.
- **Version & build** shown at the bottom of the settings view.

## Bring your own key

Add a **key seat** and the guest list gains a pay-per-token option for when every subscription
seat is resting — or pin one terminal to it deliberately
with `cx --key <seat>`.

1. Open **add a seat → bring an api key instead** in the popover.
2. Choose a provider, paste your key, and pick a model from its catalog.
3. In settings, enable **allow paid key use**. Leave **ask before using a paid key** on to
   review paid use before it starts.
4. Click **use in new terminal** on the key seat, or let a supervised session offer it when
   its subscription seats are resting.

Key seats use your provider’s API billing, separately from your Codex or Claude subscription.

- **Providers** — OpenAI, Anthropic, OpenRouter, Langdock (eu/us/global, both its OpenAI and its
  Anthropic route) and any endpoint speaking the Responses API. A Chat-Completions-only provider is
  refused when you add it: Codex CLI requires Responses. Custom or unverified endpoints need
  explicit opt-in; the seat shows that support is unproven and offers a paid compatibility check.
- **Two harnesses, no new dependency** — a Responses key drives **Codex CLI**, an
  Anthropic-compatible one drives **Claude Code**. A key seat only takes over sessions of its own
  harness, so `codex resume` / `claude --resume` keep working and your work comes with you.
- **Prices where they exist** — the picker shows input/output $/Mtok and sorts cheap to expensive
  for providers that publish machine-readable prices. OpenAI, Anthropic and Langdock don't, so their
  models show **no price** and sort by id. Nothing is filled in from a bundled table that could
  quietly go stale.
- **Consent controls** — paid use starts disabled. With confirmation enabled (the default), each
  hop asks first, naming the seat, model and available price estimate, in the menubar even when
  the session is in a terminal. You can turn confirmation off in settings.
- **One switch stops it** — turning off *allow paid key use* halts new paid requests **and** any running paid
  session within a couple of seconds, leaving the work resumable.

> **This app does not cap your spend.** It shows available price estimates, asks before paid use
> by default, and stops when you tell it to. For a hard limit, use your provider's own budget controls. A turn
> already sent may still bill — the app says so rather than implying otherwise.

Langdock's EU routes keep **model requests** on the endpoint you picked. That is not the same as
"your code never reaches a US company": Langdock documents EU hosting on Microsoft Azure, and
pointing a session at it does not undo what an earlier session already sent elsewhere.

### Pinning a terminal to a key seat

To dedicate one terminal to a saved API-key seat, enable **allow paid key use** in settings,
then run `cx --key <seat-id>` or `cx --key "seat label"` (`cl --key` for Claude keys). Put `--key`
before agent arguments; for example, `cx --key "late-night" resume --last`. Labels match exactly;
an ambiguous label lists the ids to choose from. Each key card also offers **use in new terminal**.

The usual price estimate and paid-key confirmation still apply. Approval happens in the popover
when the app is open, or in the terminal when it is closed. Turning off confirmation records an
automatic approval; turning off paid use refuses new pins and stops running paid children.
Pins never change the selected subscription seat or hop back when a subscription frees up.
A currently pinned key is excluded from automatic fallback; additional explicit pins are allowed.

Each pinned terminal has its own **pinned · paid** row and **end** button. Ending one asks its child
to stop and flush, then copies only its conversation into the shared session history so you can
continue with `codex resume` on a subscription. Private originals are retained. **stop paid use**
ends all paid sessions; a turn already sent may still bill. Subscription children keep running.

## How it works

- `acctsw/` — the engine (Python, stdlib + the `security` CLI): credential swap, usage reading,
  limit signals from Codex's own session log (`acctsw/rollout.py`), seat selection, the supervised
  PTY launcher, install/uninstall.
- `app/` — the menubar app (`pyobjc` `NSStatusItem` + a `WKWebView` popover) — a thin UI over the engine.
- `cx` / `cl` — supervised launchers for `codex` / `claude`. **Stock binaries are never renamed or
  shadowed**; the app is the master switch for ordinary invocations — closed app ⇒ `cx`/`cl` run
  the real tool. An explicit `--key` pin stays supervised, including when the app is closed.

Each Claude account keeps its own login. Sessions on different accounts can run side by side
without logging each other out. Your projects, conversation history, settings and custom tools
stay available across accounts. In supervised terminals plain `claude` starts on the seat you
select in the app.

Signing in another account never signs out the others. Use **＋** or **sign in again** in the app,
or `acctsw signin codex` / `acctsw signin claude`. Each official browser sign-in runs in a
private home, then identifies the account — from the `id_token` JWT for Codex and from
`claude auth status` for Claude (no Anthropic API call) — and saves the seat. To repair one
seat, use `acctsw signin <tool> --seat EMAIL`; signing into a different account leaves that seat
untouched. `acctsw add codex` can still import an existing stock Codex login; `acctsw add claude`
signs in, because a Claude login is never imported or copied.

Through the wrappers, `codex logout` removes only the stock Codex login when it belongs to a
registered seat; use the app's sign-out to really sign a seat out, and `codex logout --revoke` for
the official revoking logout. `claude auth logout` is Claude Code's own and acts on the login of
the folder it runs in — the stock one outside the app; seats are signed out or removed in the app.

A `/logout` inside a running Claude session or logout inside the Codex TUI cannot be intercepted.
It revokes that session's own login; in a private seat home, that is the seat's login.

See [`PLAN.md`](PLAN.md) for the full design and [`RELEASING.md`](RELEASING.md) for
the release flow.

## Development

```sh
source .venv/bin/activate
pip install -e ".[app,dev]"
python -m pytest -q                 # Python suite
node --test app/web/*.test.mjs      # web-UI render tests
bash scripts/smoke.sh               # import check + both test suites
```
Build the app locally with `pip install -e ".[build]" && python scripts/build-web.py && python setup.py py2app`
(output in `dist/`). Regenerate the README images from the real UI with
`python scripts/screenshots.py` and the demo GIF with `python scripts/demo_gif.py` (both need Google
Chrome; the GIF also needs ffmpeg), then inspect the images in `docs/assets/`.
The usage image is indexed from synthetic logs written to a throwaway store, never from your own.

## Safety & security

**Claude logins are Claude Code's alone.** Each seat signs in with `claude auth login` inside its
own folder; Claude Code stores and renews that login in the Keychain item it names after the
folder. The app never reads, copies, stores or forwards a Claude token, calls no Anthropic endpoint
with one and never proxies Claude Code. It learns a seat's account and plan from
`claude auth status` and its usage from Claude Code's own status line and session logs. The only
thing it does to a Claude login item is delete it — when you remove a seat, a sign-in fails, or the
one-time migration from older versions drops the copies those versions kept (including the stock
`Claude Code-credentials` copy of a seat's login; plain `claude` outside the app then needs one
`claude auth login`). A test scans the source and runs sign-in, launch, limit hop, usage poll,
migration and uninstall against a Keychain that fails on any Claude read or write.

API keys and the Codex factory backup are stored in the Keychain. Codex seat snapshots are `0600`
files at `~/.account-switcher/ch/<hash>/auth.json`, written atomically; the switcher reads and
updates Codex's live `auth.json`.

**Usage history.** The usage view reads token counts, model names and timestamps from the local
Claude (`~/.claude/projects`) and Codex (`~/.codex/sessions`) logs into `~/.account-switcher/usage.sqlite`
(`0600`). It never stores message content and never sends any of it over the network.
`seat-ledger.jsonl` (`0600`) records which seat ran which session, so later usage can be attributed.

**API keys.** A pasted key goes to the Keychain and nowhere else; the store keeps the provider, the
model and the last four characters. It reaches the agent through that child's environment — never a
command line, since `ps` is readable by anyone on the machine, and never a file. Key seats also
disable Codex's shell snapshots and scrub Claude's subprocess environment: without both, the harness
writes its own environment to disk and its shell tool can read the credential. That was a real leak,
found by running the thing rather than by a test — the write-up, including what is verified and what
isn't, is in
[`VERIFY-keyhome-secret-containment.md`](VERIFY-keyhome-secret-containment.md).

> **Note.** Earlier versions had an optional "save credit" context-compression proxy (Headroom).
> Measuring it on real workloads showed the savings were negligible (~1–3% cache-adjusted) and not
> worth the proxy's fragility, so it was **removed**. The app cleans up any leftover routing on the
> next launch or `cx`/`cl` run. See [`SECURITY-headroom.md`](SECURITY-headroom.md).

