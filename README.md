<p align="center">
  <img src="docs/assets/disco-door.svg" width="220" alt="ai guest list — a door swung open onto a disco with a spinning disco ball and twinkling lights" />
</p>

<h1 align="center">ai guest list 🎟️</h1>

<p align="center">
  <b>One menubar for all your Codex &amp; Claude seats.</b><br>
  See how much of every 5-hour and weekly window is left. When the seat you're on runs out, your
  session carries on on your next one — same conversation, no re-login. A paid API key steps in
  only if you allow it.
</p>

<p align="center">
  <code>brew install --cask fheinfling/tap/ai-guest-list</code><br>
  <sub>macOS 12+ · signed &amp; notarized · MIT · details in <a href="#install">Install</a></sub>
</p>

<p align="center">
  <a href="https://github.com/fheinfling/ai-guest-list/actions/workflows/ci.yml"><img alt="ci" src="https://github.com/fheinfling/ai-guest-list/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://codecov.io/gh/fheinfling/ai-guest-list"><img alt="coverage" src="https://codecov.io/gh/fheinfling/ai-guest-list/branch/main/graph/badge.svg"></a>
  <a href="https://github.com/fheinfling/ai-guest-list/releases/latest"><img alt="release" src="https://img.shields.io/github/v/release/fheinfling/ai-guest-list?sort=semver&display_name=release"></a>
  <img alt="platform" src="https://img.shields.io/badge/macOS-12%2B-black?logo=apple">
  <img alt="python" src="https://img.shields.io/badge/python-3.11%2B-blue?logo=python&logoColor=white">
  <a href="LICENSE"><img alt="license" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

---

<p align="center">
  <img src="docs/assets/demo.gif" width="420" alt="The ai guest list popover in three moments: Codex is on the Work seat with 20% of its 5-hour window left, then 4%, then the session is on the Personal seat and Work shows 'limited, back in 1h 41m'. Claude's Studio seat stays on with 80% left throughout." />
  <br><sub><i>Work runs out, the session moves to Personal, Work rests until its window resets. Real app UI, fictional accounts.</i></sub>
</p>

## What it does

- **Every seat at a glance.** 5-hour and weekly headroom for each Codex and Claude subscription,
  with reset times and which seat is next. Claude's numbers come from Claude Code itself while a
  session runs on the seat; a parked seat shows its last known reading.
- **Your session keeps going.** When a seat hits its limit or its login dies, a supervised
  `codex` / `claude` restarts on the next seat of the same tool and resumes the conversation
  (`claude --resume` plus an automatic "continue", `codex resume`). You can also move a session to
  any seat by hand.
- **Work and personal stay apart.** Moving between a Team/Business seat and a personal one asks
  first, every time, unless you turn that off.
- **API keys as seats.** Add an OpenAI, Anthropic, OpenRouter or Langdock key (or any
  Responses-API endpoint) and it drives Codex or Claude Code at pay-per-token rates: offered as a
  fallback once every subscription seat of that tool is resting, or pinned to one terminal on purpose, e.g. a specific model or
  Langdock's EU route (`cx --key <seat>`). Paid use is off by default, asks before it starts and one
  switch stops it. It does not cap your spend.
- **Claude Code and Codex stay up to date.** Every six hours the app updates each CLI through the
  installer it came from (Homebrew or a global npm install), and idle sessions restart onto the new
  version, resuming the conversation. Turn it off with **update claude & codex** in settings.
- **Token usage history.** Tokens per model and seat by week or month, read only from the Claude
  Code and Codex logs on your Mac. One-click CSV export.
- **Your tools stay stock.** `codex`, `claude` and the desktop apps are never modified. Each Claude
  seat is signed in with `claude auth login` in its own Claude Code folder, and only Claude Code
  reads or renews that login: the app never reads, copies or forwards Claude credentials. Codex
  seat logins stay in private files, API keys in the macOS Keychain.

<p align="center">
  <img src="docs/assets/screenshot-settings.png" width="300" alt="The settings view in four sections: switching (auto-switch, supervise terminals, restart the Codex app, business and personal seats), tools (keep the Claude Code and Codex CLIs up to date), paid keys set apart on gold, and appearance with the theme picker and the menu-bar icon legend." />
  &nbsp;
  <img src="docs/assets/screenshot-usage.png" width="300" alt="The token usage view for the current calendar week: 1.5B tokens with toggles for all tokens, everything except cache reads, cache reads only and output; a bar split by model; stacked weekly bars for the last 13 weeks; and one row per seat with its tokens by model and its weekly limit peak, or 'paid per token' for the API-key seat." />
  <br><sub><i>Settings and token usage, with fictional accounts and usage.</i></sub>
</p>

Every behaviour in detail (switching rules, usage readings, key seats, credentials) is in the
**[full guide](docs/GUIDE.md)**.

## Before you use it

ai guest list is for people who already pay for more than one subscription: a work Team seat and a
personal Max plan, say, or two Codex seats. It is unofficial and not affiliated with OpenAI or
Anthropic. It doesn't raise any seat's limits; it moves your session to another seat you pay for.
For Claude it never touches your login tokens and never sits between Claude Code and Anthropic:
Claude Code signs in, talks to the API and reports its own usage; the app only decides which
seat's folder the next session starts in.

Provider terms still apply to you, not to the app. Anthropic's
[Consumer Terms](https://www.anthropic.com/legal/consumer-terms) forbid sharing account credentials
and bypassing its "systems or protective measures", and people have reported account suspensions
over multi-account use. Only add accounts that are yours, or that your employer lets you use this
way, never shared or borrowed ones. Check each provider's current terms; you use this at your own
risk.

## Install

**Homebrew (easiest):**
```sh
brew install --cask fheinfling/tap/ai-guest-list
```
If Homebrew refuses the tap as untrusted, run `brew trust --tap fheinfling/tap` first, then retry.

Then launch **AI Guest List** from Spotlight or `/Applications`, click the menubar door, and **add your
seats**.

**Or download the app directly:**
1. Grab the latest `AI-Guest-List-v*.zip` from [**Releases**](https://github.com/fheinfling/ai-guest-list/releases/latest).
2. Unzip, drag **AI Guest List.app** to `/Applications`, and open it.

> Releases from **1.4.0** on are Developer ID signed and notarized, with the notarization ticket
> stapled to the app. Open them normally; no `xattr` command or “Open Anyway” workaround is needed.
> For older builds, macOS may require **System Settings → Privacy & Security → Open Anyway**.
> Update in-app from the popover (**… → check for updates**, or click **update** on the release
> banner), with `brew upgrade --cask --greedy ai-guest-list`, or by downloading the latest zip.

Releases after 1.5.0 are signed on CI and carry a provenance attestation. To check that a zip was
built and signed by this repo's release workflow:

```sh
gh attestation verify AI-Guest-List-vX.Y.Z.zip --repo fheinfling/ai-guest-list
```

**Upgrading:** The built-in in-app updater checks GitHub Releases in the background (and on demand
via **… → check for updates**); clicking **update** checks the zip's size and SHA-256 against
`latest.json`, verifies the extracted app bundle against the bundled Developer ID requirement and
Gatekeeper, swaps the app in place (rolling back automatically if the new build does not acknowledge
startup), and relaunches the menubar app.
Because the Homebrew cask sets `auto_updates true`, pass `--greedy` when upgrading through Homebrew
(`brew upgrade --cask --greedy ai-guest-list`); if you upgrade on disk outside the app, **quit it
from the menubar and open it again** so the running process picks up the new version. Terminal
sessions are separate: those that can restart themselves move to the new engine once idle, and the
rest keep their engine until you restart them.

**From source (CLI engine):**
```sh
git clone https://github.com/fheinfling/ai-guest-list && cd ai-guest-list
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[app]"      # engine is stdlib-only; [app] adds the menubar deps
acctsw install               # set up the store + register your current seat
acctsw path                  # wire cx/cl into your shell (PATH + codex/claude aliases)
```
Then a plain `codex` / `claude` is supervised whenever the app is running.

To pin one terminal to an API-key seat (`cx --key <seat>`), see the [guide](docs/GUIDE.md#pinning-a-terminal-to-a-key-seat).

## How it works

- **`acctsw/`**: the engine, Python standard library only. It swaps credentials, reads usage,
  takes limit signals from the tools' own session events and the usage API, and runs the
  supervised launchers.
- **`cx` / `cl`**: launchers that wrap stock `codex` / `claude`. When the menubar app is closed,
  plain `codex` / `claude` run the stock tool as if nothing were installed.
- **`app/`**: the menubar app (`pyobjc` + a `WKWebView` popover), a thin UI over the engine.

Design: [`docs/PLAN.md`](docs/PLAN.md) · security: [`SECURITY.md`](SECURITY.md) and the
[guide's safety section](docs/GUIDE.md#safety--security) · releases:
[`docs/RELEASING.md`](docs/RELEASING.md) · development: [guide](docs/GUIDE.md#development).

## License

MIT — see [`LICENSE`](LICENSE).
