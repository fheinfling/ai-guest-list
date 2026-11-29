// Shipping popover: now + next on the warm field, other seats on a solid sheet.
// Pure state-to-markup rendering and bridge reducers; clock updates only change existing text.

export const TOOL_META = {
  codex: { label: "Codex", plan: "CHATGPT BUSINESS", accent: "var(--codex)" },   // teal
  claude: { label: "Claude", plan: "CLAUDE CODE", accent: "var(--claude)" },     // coral
};

// Door open/shut — the shared golden fixture keeps this fallback aligned with the engine.
export function doorKey(state) {
  if (state?.door === "open" || state?.door === "shut") return state.door;
  const seats = ["codex", "claude"].flatMap((t) => state?.tools?.[t]?.seats || []);
  const free = seats.some((s) => ["ready", "active"].includes(s.status) && !s.signed_out);
  return free || seats.length === 0 ? "open" : "shut";
}

// Accessible door mark for the settings legend, matching the native menu-bar states.
// Open shows the room and disco ball; shut shows a cream leaf and gold knob.
export function doorMark(state) {
  const key = doorKey(state);
  const label = key === "open" ? "a model's free — come on in" : "every seat's resting";
  const inner = key === "open"
    ? `<span class="door-room"><span class="door-string"></span><span class="door-ball"></span>` +
      `<span class="tw tw1"></span><span class="tw tw2"></span>` +
      `<span class="tw tw3"></span><span class="tw tw4"></span></span>` +
      `<span class="door-leaf"></span>`
    : `<span class="door-room"></span><span class="door-panel"></span><span class="door-knob"></span>`;
  return `<span class="avatar door door--${key}" role="img" aria-label="${label}">${inner}</span>`;
}

export function needsHello(seat) {
  return (seat.status || "") === "needs-login" || (seat.usage || {}).error === "unauthorized";
}

// A signed-out seat has no usable credential: whatever usage it carries is meaningless, and it
// must never read as ready or active. Old engines send only status/needs_login, so accept all.
// When the engine sends signed_out it is authoritative: a revoked or forbidden subscription is
// not signed out and keeps "check your subscription".
export function signedOut(seat) {
  if (typeof seat?.signed_out === "boolean") return seat.signed_out;
  return !entitlementRevoked(seat) && (seat?.needs_login === true || needsHello(seat || {}));
}

function entitlementRevoked(seat) {
  return seat?.entitlement_revoked === true || seat?.usage?.error === "forbidden";
}

function signinNeeded(seat) {
  return seat?.needs_login === true && !entitlementRevoked(seat);
}

// The engine marks the seat in use with `active`, also when its status is "needs-login".
// Signed-in seats and old engines also say so through status "active".
export function isActive(seat) {
  return seat?.active === true || seat?.status === "active";
}

// Sign-in that is still good but runs out within days (the engine decides "soon" via signin_expiring).
export function signinExpiring(seat, now = Date.now()) {
  return seat?.signin_expiring === true && !signedOut(seat)
    && Number.isFinite(Date.parse(seat.signin_expires_at)) && Date.parse(seat.signin_expires_at) > now;
}

// A seat that can actually take work: ready or on now, and signed in.
export function usable(seat) {
  return !seat?.limited && ["ready", "active"].includes(seat?.status) && !signinNeeded(seat) && !entitlementRevoked(seat) && !signedOut(seat);
}

// A window whose reset time already passed is mid-refresh, not "in now": say so neutrally.
export function resetIsPast(iso, now = Date.now()) {
  const t = Date.parse(iso);
  return Number.isFinite(t) && t <= now;
}

export function pct(seat, win) {
  const v = win === "5h" ? seat?.usage5h : seat?.usageWeek;
  const raw = v != null ? v : (seat?.usage?.windows?.[win]?.used_pct);
  return typeof raw === "number" ? Math.max(0, Math.min(100, raw)) : null;
}

export function fmtCountdown(iso, now = Date.now()) {
  if (!iso) return "";
  const ms = new Date(iso).getTime() - now;
  if (isNaN(ms) || ms <= 0) return "now";
  const mins = Math.round(ms / 60000);
  if (mins < 60) return `${mins}m`;
  if (mins >= 24 * 60) {
    const totalHours = Math.floor(mins / 60);
    const days = Math.floor(totalHours / 24);
    const hours = totalHours % 24;
    return `${days}d${hours ? ` ${hours}h` : ""}`;
  }
  const hrs = Math.floor(mins / 60);
  return `${hrs}h${mins % 60 ? ` ${mins % 60}m` : ""}`;
}

export function fmtUsageAge(iso, now = Date.now()) {
  const fetched = iso ? new Date(iso).getTime() : NaN;
  if (!Number.isFinite(fetched)) return "waiting for first reading";
  const seconds = Math.max(0, Math.floor((now - fetched) / 1000));
  if (seconds < 60) return `updated ${seconds}s ago`;
  if (seconds < 3600) return `updated ${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `updated ${Math.floor(seconds / 3600)}h ago`;
  return `updated ${Math.floor(seconds / 86400)}d ago`;
}

export function fmtSessionAge(iso, now = Date.now()) {
  const started = iso ? new Date(iso).getTime() : NaN;
  if (!Number.isFinite(started)) return "";
  const minutes = Math.max(0, Math.floor((now - started) / 60000));
  if (minutes < 60) return ` · ${minutes}m`;
  if (minutes < 1440) return ` · ${Math.floor(minutes / 60)}h`;
  return ` · ${Math.floor(minutes / 1440)}d`;
}

// Clock ticks change text only: leave focus, native disclosures, and scroll position intact.
export function updateClockText(root, now = Date.now()) {
  for (const node of root.querySelectorAll("[data-expire-at]")) {
    node.textContent = `${Math.max(0, Math.ceil((Date.parse(node.dataset.expireAt) - now) / 1000))}s`;
  }
  for (const node of root.querySelectorAll("[data-usage-at]")) {
    node.textContent = fmtUsageAge(node.dataset.usageAt, now);
  }
  for (const node of root.querySelectorAll("[data-reset-at]")) {
    node.textContent = node.dataset.pastText && resetIsPast(node.dataset.resetAt, now) ? node.dataset.pastText
      : `${node.dataset.clockPrefix ?? "resets in"}${node.dataset.clockPrefix === "" ? "" : " "}${node.dataset.clockApprox === "true" ? "~" : ""}${fmtCountdown(node.dataset.resetAt, now)}`;
  }
  for (const node of root.querySelectorAll("[data-session-at]")) {
    node.textContent = fmtSessionAge(node.dataset.sessionAt, now);
  }
}

function fmtClock(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  let h = d.getHours(); const m = String(d.getMinutes()).padStart(2, "0");
  const ap = h >= 12 ? "PM" : "AM"; h = h % 12 || 12;
  return `${h}:${m} ${ap}`;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

const PLAN_CHIPS = {
  business: "Business", team: "Team", enterprise: "Enterprise", pro: "Pro",
  plus: "Plus", max: "Max", free: "Free",
};

// The engine can switch to any saved subscription, including a capped one. Say what that
// means at the action instead of silently withholding it; sign-in always takes precedence.
// "switch anyway" rather than "switch limited": the latter reads as a noun phrase, or as
// "switching is limited", and a real user asked what it meant. The row already shows resting,
// 0% and the reset countdown, so the label only has to carry "despite that".
function seatAction(tool, seat, placement) {
  const add = (label) => placement === "switch" ? "" : `<button class="row-action" data-action="add" data-tool="${tool}" data-email="${esc(seat.email)}">${label}</button>`;
  if (entitlementRevoked(seat)) return "";
  if (signinNeeded(seat)) return add("sign in");
  if (signedOut(seat)) return add("sign in");
  const again = signinExpiring(seat) ? add("sign in again") : "";
  if (isActive(seat)) return again;
  if (placement === "signin") return again;
  const limited = seat.limited || ["resting", "queued"].includes(seat.status);
  const label = `switch to ${seat.name || seat.email}${limited ? "; this seat's limit applies immediately" : ""}`;
  return `<button class="row-action" data-action="switch" data-tool="${tool}" data-email="${esc(seat.email)}" aria-label="${esc(label)}" title="${esc(label)}">${limited ? "switch anyway" : "switch"}</button>`;
}

function signinExpiryLine(seat, tag, compact = false) {
  const at = seat.signin_expires_at;
  const prefix = compact ? "ends in" : "sign-in ends in";
  return `<${tag} class="signin-expiry" data-reset-at="${esc(at)}" data-clock-prefix="${prefix}" title="${esc(new Date(at).toLocaleString())}">${prefix} ${fmtCountdown(at)}</${tag}>`;
}

export function switchNeedsConfirmation(state, tool, email) {
  if (state?.settings?.crossing_auto === true) return false;
  const group = state?.tools?.[tool];
  const seats = group?.seats || [];
  const target = seats.find((seat) => seat.email === email);
  const active = group?.active || seats.find(isActive)?.email;
  if (!target || !active || active === email) return false;
  const current = seats.find((seat) => seat.email === active);
  const known = (kind) => kind === "business" || kind === "personal";
  return !known(current?.kind) || !known(target.kind) || current.kind !== target.kind;
}

function switchConfirmation(tool, seat, pending) {
  if (pending?.tool !== tool || pending.email !== seat.email) return "";
  const kind = seat.kind === "business" ? "work seat" : seat.kind === "personal" ? "personal seat" : "unknown seat kind";
  const data = `data-tool="${esc(tool)}" data-email="${esc(seat.email)}"`;
  return `<div class="issue issue--soft switch-confirm" role="group" aria-label="confirm seat switch"><span class="issue-text">switch ${esc(tool)} to ${esc(seat.name || seat.email)} (${kind})? running sessions move too</span><button class="row-action" data-action="switch-confirm" ${data}>switch</button><button class="row-action" data-action="switch-cancel" ${data}>cancel</button></div>`;
}

// Infrastructure problems share the main view's problem lines and header count.
function supervisionProblem(state) {
  if (state?.settings?.supervise_shell === false || !state?.supervision) return null;
  if (state.supervision.error) return "error";
  if (!state.supervision.active) return "off";
  return !state.supervision.on_path ? "path" : null;
}
function engineWarnings(state) {
  return (Array.isArray(state?.engine_warnings) ? state.engine_warnings : []).filter((w) => w && w.text);
}
export function supervisionBanner(state) {
  const problem = supervisionProblem(state);
  if (!problem) return "";
  const text = problem === "error" ? esc(state.supervision.error)
    : problem === "off" ? `terminal supervision is off — <span class="mono">codex/claude</span> won't auto-switch`
    : "open a new terminal to finish setup";
  return `<div class="issue issue--${problem === "path" ? "soft" : "hard"} app-problem supervision-problem" role="${problem === "path" ? "status" : "alert"}">${ICON.alert}<div>${text}</div>${problem === "off" ? '<button class="row-action" data-action="supervision-on">turn it on</button>' : ""}</div>`;
}

// Older terminal engines share this app's store, regardless of supervision preferences.
// A soft one (an older but safe terminal) is a calm notice; a warning without severity is hard.
const hardWarning = (w) => w.severity !== "soft";
export function engineBanner(state) {
  return engineWarnings(state).map((w) => `<div class="issue issue--${hardWarning(w) ? "hard" : "soft"} app-problem engine-problem" role="${hardWarning(w) ? "alert" : "status"}">${hardWarning(w) ? ICON.alert : ICON.clock}<div>${esc(w.text)}</div>${w.action === "adopt_engine" ? `<button class="row-action" data-action="engine-adopt">use this app's engine</button>` : ""}</div>`).join("");
}

// In-app updater (calm, never counted in the header's "needs you"): the engine checks on its own
// and installs only when the user clicks. `update` is absent when nothing newer is known.
const UPDATE_BUSY = {
  downloading: (v) => `updating to ${v}…`,
  verifying: (v) => `checking ${v}…`,
  installing: (v) => `installing ${v}, the app will reopen`,
};
export function updateCanInstall(update) {
  return Boolean(update?.version) && ["available", "failed"].includes(update.phase);
}
export function updateLine(state) {
  const u = state?.update;
  if (!u?.version) return "";
  const v = esc(u.version);
  const notes = '<button class="pricing-link" data-action="update-notes">what\'s new</button>';
  const line = (tone, icon, text, acts) => `<div class="issue issue--${tone} update-line" role="status" aria-label="app update">${icon}<span class="issue-text">${text}</span><span class="update-acts">${acts}</span></div>`;
  if (u.phase === "available") return line("calm", ICON.update, `${v} is ready`, `${notes}<button class="row-action" data-action="update-install">update</button>`);
  if (u.phase === "failed") return line("soft", ICON.alert, `couldn't update to ${v}${u.error ? `: ${esc(u.error)}` : ""}`, `${notes}<button class="row-action" data-action="update-install">try again</button>`);
  if (UPDATE_BUSY[u.phase]) return line("calm", ICON.update, UPDATE_BUSY[u.phase](v), '<button class="row-action" data-action="update-install" disabled aria-busy="true">update</button>');
  return "";
}

// Reply to a manual "check for updates": always says something, never a raw engine error.
function updateCheckFlash(check) {
  if (!check.ok || check.error) return "couldn't check for updates";
  if (check.up_to_date) return "you're on the latest version";
  return check.version ? `${check.version} is available` : "couldn't check for updates";
}

// --- add-a-seat sub-view (spec §9) — a pushed screen like settings, NOT a modal ----------------
// Four steps: provider → details → connecting → done. The provider accent (teal Codex / coral
// Claude) rides a single `--accent` CSS var on the root, so step markup never branches on tool.
// `add` is the transient flow state owned by app.mjs: {step, provider, name, method, token}.

// Sign-in methods per provider:
//   codex  — browser sign-in, OR paste an auth.json blob (a textarea the engine installs directly).
//   claude — browser sign-in ONLY. A `claude setup-token` is a long-lived token for the
//            CLAUDE_CODE_OAUTH_TOKEN env var; it does NOT write the Keychain login our snapshot
//            pipeline reads, so there is no working paste/Terminal no-browser path for Claude today.
const CODEX_AUTH_PATH = "~/.codex/auth.json";
const ADD_COPY = {
  codex: {
    row: "ChatGPT subscription",
    chip: "Codex CLI with ChatGPT sign-in or auth.json",
    tokenHint: `paste the contents of ${CODEX_AUTH_PATH} — handy for a headless or shared box.`,
    tokenPh: "paste auth.json contents",
  },
  claude: {
    row: "Claude.ai subscription",
    chip: "Claude Code with Claude.ai sign-in",
  },
};
const BROWSER_HINT = "i'll pop open the official sign-in — nothing leaves your Mac, i just save the seat.";

// Which providers offer a no-browser method (a method choice at all). Only codex, via auth.json.
function addHasMethods(provider) { return provider === "codex"; }
// A codex "token" is the only in-app paste; everything else is an official flow launched in a window.
// Exported so app.mjs shares the single definition instead of re-deriving the predicate.
export function addUsesPaste(add) { return add.method === "token" && add.provider === "codex"; }

// PURE reducer for a bridge reply → next UI state + effects. All the async-correlation logic that
// kept regressing (stale replies, poll ordering, save-in-flight, login-launch failure) lives here so
// it can be unit-tested without a DOM. app.mjs owns the effects (render/flash/celebrate/timer).
//   ui  = { screen, add, lastRev, state, usage, usageError, usageExport }
//         (add may be null; add is mutated in place and returned)
//   res = the bridge result object
// returns { screen, add, lastRev, state, usage, usageError, usageExport, render, flash, celebrate, closeFlow }
//   closeFlow: the add object whose "done" screen should auto-close after a delay, or null.
export function reduceReply(ui, res) {
  let { screen, add, lastRev, state } = ui;
  let usage = ui.usage ?? null, usageError = ui.usageError ?? null;
  let usageExport = ui.usageExport ?? null;
  let render = false, flash = null, celebrate = false, closeFlow = null;

  // Native "open settings" — but never interrupt an in-flight save (its reply would land off-screen).
  if (res.settings_panel && !(add && add.pending)) screen = "settings";
  // Drop a stale snapshot: a poll that read older state then arrived after a newer mutation would
  // clobber the fresh view (the new seat would vanish). rev is monotonic across saves.
  if (res.state && (res.state.rev ?? 0) >= lastRev) { state = res.state; lastRev = res.state.rev ?? 0; }

  let addChanged = false;
  const inAdd = screen === "add" && add;
  // An add-op reply applies to the CURRENT flow only if it's for the same tool — a late reply from a
  // login the user abandoned (possibly for the other provider) must not steer the flow they restarted.
  // (res.tool may be absent on a generic failure; then fall back to "current flow".)
  const forThisFlow = inAdd && res.add_op && (res.tool == null || res.tool === add.provider);
  // Official sign-in captures and activates the seat itself, even with the popover closed.
  // Accept only a current snapshot and a newly signed-in active seat of this flow's provider.
  const browserSaved = inAdd && add.step === "connecting" && !addUsesPaste(add) && !add.importing
    && add.loginSeats && res.state === state && (state.tools?.[add.provider]?.seats || []).find((seat) => {
      if (!isActive(seat) || signedOut(seat) || signinNeeded(seat) || (add.email && seat.email !== add.email)) return false;
      const before = add.loginSeats.find((s) => s.email === seat.email);
      // A transient 401 can clear on the current seat while a generic add is still signing in.
      return !before || signedOut(before) || (add.email && signinNeeded(before))
        || (add.email && Date.parse(seat.signin_expires_at) > Date.parse(before.signin_expires_at));
    });
  if ((res.added && forThisFlow && add.pending) || browserSaved) {
    add.savedEmail = browserSaved?.email || res.added;
    add.pending = false; add.importing = false; add.step = "done";
    addChanged = true; closeFlow = add;        // caller schedules the auto-close, scoped to this flow
  }
  if (res.error && forThisFlow) {               // OUR add op failed (not an unrelated / other-tool one)
    if (add.pending) {                          // a save was in flight
      add.pending = false;
      // An IN-APP save (codex paste or one-tap import) → back to the form (auth.json preserved).
      // A browser save (tapped before login finished) → stay on connecting so they can complete
      // sign-in and tap "save my seat" again.
      if (addUsesPaste(add) || add.importing) add.step = "details";
      add.importing = false;
      addChanged = true;
    } else if (add.step === "connecting") {     // the login LAUNCH failed (window never opened)
      add.step = "details"; addChanged = true;  // back to the form to retry
    }
  }

  if (screen === "add") render = addChanged;    // else swallow the poll, keep the DOM (and focus)
  else if (res.state || res.settings_panel) render = true;

  // History replies have no state snapshot. Keep their cache independent of state.rev, including
  // late replies after leaving this screen; they must never navigate or interrupt another flow.
  if (res.usage_history) {
    usage = res.usage_history; usageError = null;
    if (screen === "usage") render = true;
  }
  if (res.usage_history_error != null) {
    usageError = String(res.usage_history_error);
    if (screen === "usage") render = true;
  }
  if (res.usage_export) {
    usageExport = { path: res.usage_export.path };
    if (screen === "usage") render = true;
  }
  if (res.usage_export_error != null) {
    usageExport = { error: String(res.usage_export_error) };
    if (screen === "usage") render = true;
  }

  // Toast a user-action error, but not a background poll blip, nor an add-op error that isn't for the
  // current flow (a stale/other-tool one would pop over main/settings or the wrong add out of nowhere).
  if (res.error && !res.background && (!res.add_op || forThisFlow)) flash = res.error;
  else if (res.message && !res.background) flash = res.message;
  if (res.update_check && !res.background) flash = updateCheckFlash(res.update_check);
  if (res.celebrate) celebrate = true;

  return { screen, add, lastRev, state, usage, usageError, usageExport, render, flash, celebrate, closeFlow };
}

function addProviderStep() {
  const row = (tool) => `<button class="add-prov" data-action="add-provider" data-tool="${tool}"
      style="--accent:${TOOL_META[tool].accent}">
      <span class="add-chip"><span class="add-chip-dot"></span></span>
      <span class="add-prov-tx"><span class="add-prov-name">${TOOL_META[tool].label}</span>
        <span class="add-prov-sub">${ADD_COPY[tool].row}</span></span>
      <span class="add-chev">›</span></button>`;
  return `<section class="set-sec">
    <span class="set-label">who's joining the list?</span>
    <div class="set-card">${row("codex")}${row("claude")}</div>
    <div class="add-foot">nothing leaves your Mac — i just save the seat's credentials so you can hop between them.</div>
    <button class="add-row" data-action="key-start">＋ bring an api key instead</button>
  </section>`;
}

function addDetailsStep(add, state) {
  const c = ADD_COPY[add.provider];
  const paste = addUsesPaste(add);
  const cta = paste ? "save the seat" : "open sign-in";
  // One-tap "use the login you already have": when codex is signed in on this Mac to an account that
  // isn't a seat yet, offer to import it directly — the easiest path, no browser dance, no paste.
  const liveEmail = add.provider === "codex" ? state?.codex_live_unregistered?.email : null;
  const importCard = liveEmail
    ? `<section class="set-sec">
        <span class="set-label">already signed in on this Mac</span>
        <div class="set-card">
          <button class="add-import" data-action="add-import">
            <span class="add-chip add-chip--sm"><span class="add-chip-dot"></span></span>
            <span class="add-prov-tx"><span class="add-provcard-t">use ${esc(liveEmail)}</span>
              <span class="add-provcard-s">one tap — no auth.json needed</span></span>
            <span class="add-chev">＋</span></button>
        </div>
        <div class="add-hint">or add a different account below.</div>
      </section>`
    : "";
  // The method chooser shows only for a provider that has a no-browser option (codex). Claude is
  // browser-only, so it renders name + a single "open sign-in" CTA with no segmented control.
  let methodSection = "";
  if (addHasMethods(add.provider)) {
    const seg = (v, label) =>
      `<button class="sopt ${add.method === v ? "on" : ""}" data-action="add-method" data-value="${v}">${label}</button>`;
    const hint = add.method === "token" ? c.tokenHint : BROWSER_HINT;
    // paste flow: show WHERE the file lives + a Finder shortcut, so the user isn't left guessing.
    const tokenWrap = paste
      ? `<div class="add-tokenwrap"><textarea id="add-token" aria-label="auth.json contents" class="add-token mono"
           placeholder="${esc(c.tokenPh)}">${esc(add.token)}</textarea></div>
         <div class="add-pathrow"><code class="add-path">${esc(CODEX_AUTH_PATH)}</code>
           <button class="add-reveal" data-action="add-reveal">reveal in Finder</button></div>`
      : "";
    methodSection = `<section class="set-sec">
      <span class="set-label">how should i sign you in?</span>
      <div class="set-card">
        <div class="add-method">
          <div class="set-seg">${seg("browser", "open browser")}${seg("token", "paste auth.json")}</div>
          <div class="add-hint">${hint}</div>
        </div>
        ${tokenWrap}
      </div>
    </section>`;
  }
  return `<div class="add-provcard">
      <span class="add-chip add-chip--sm"><span class="add-chip-dot"></span></span>
      <span class="add-prov-tx"><span class="add-provcard-t">new ${TOOL_META[add.provider].label} seat</span>
        <span class="add-provcard-s">${c.chip}</span></span>
      <button class="add-change" data-action="add-change">change</button>
    </div>
    ${importCard}
    <section class="set-sec">
      <span class="set-label">name this seat</span>
      <div class="set-card">
        <input id="add-name" aria-label="seat name" class="add-input" maxlength="32" placeholder="Work, Personal, Late-night" value="${esc(add.name)}">
      </div>
    </section>
    ${methodSection}
    <button class="add-cta" data-action="add-cta">${cta}</button>`;
}

function addConnectingStep(add) {
  // Browser sign-in saves automatically in the engine. Keep the manual snapshot as a fallback;
  // add.pending means that snapshot is in flight. A codex auth.json paste is actively saving too.
  // Show a spinner only for those in-app saves while the browser waits on the user.
  const terminalFlow = !addUsesPaste(add) && !add.importing;  // a browser sign-in waits on the user
  const saving = !terminalFlow || add.pending;
  const title = saving ? "saving your seat…" : "we opened your browser…";
  const sub = saving ? "tucking it away safely 💛" : "say hi over there and you're on the list 💛";
  const spin = saving ? `<div class="add-spin"></div>` : "";
  // The optional snapshot is only for the browser flow; a paste/import is already saving.
  const cta = terminalFlow
    ? `<button class="add-cta" data-action="add-save"${add.pending ? " disabled" : ""}>save my seat 💛</button>`
    : "";
  return `<div class="add-center">${spin}
    <div class="add-h">${title}</div><div class="add-sub">${sub}</div>${cta}</div>`;
}

function addDoneStep(add, state) {
  const saved = state?.tools?.[add.provider]?.seats?.find((seat) => seat.email === (add.savedEmail || add.email));
  const name = normalizeSeatName(saved?.name || add.name || "") || "new seat";
  return `<div class="add-center add-center--done"><div class="add-heart">💛</div>
    <div class="add-welcome">welcome, ${esc(name)}</div>
    <div class="add-sub">your seat's saved — i'll keep it warm</div></div>`;
}

// A pushed sub-view (§9): renders into #root in place of the popover. Reuses the settings chrome
// (.set-app / .set-head / .set-body) so header + scroll metrics match exactly.
export function buildAddSeat(state, add) {
  const theme = state?.settings?.theme === "dark" ? "dark" : "light";
  const step = add?.step || "provider";
  const accent = add?.provider ? ` style="--accent:${TOOL_META[add.provider].accent}"` : "";
  const cancel = step === "provider" || step === "details"
    ? `<button class="add-cancel" data-action="add-cancel">cancel</button>` : "";
  const body = step === "details" ? addDetailsStep(add, state)
    : step === "connecting" ? addConnectingStep(add)
    : step === "done" ? addDoneStep(add, state)
    : addProviderStep();
  return `<div class="app set-app add-app theme-${theme}"${accent}>
    <header class="set-head">
      <button class="set-back" data-action="add-back" title="back">‹</button>
      <span class="set-title">add a seat</span>
      ${cancel}
    </header>
    <div class="set-body">${body}</div>
  </div>`;
}

// Settings sub-view building blocks (spec §9.1): grouped iOS-style cards, every row a subtitle,
// segmented controls full-width on their own line. Friendly labels are display-only — data-value
// carries the real persisted value the bridge validates.
const THEME_OPTS = [{ v: "light", label: "light" }, { v: "dark", label: "dark" }];

// A toggle row: title and subtitle, explicit on/off text, and a 38×24 switch.
function toggleRow(key, title, subtitle, on) {
  return `<label class="set-toggle-row"><span class="set-tx"><span class="set-t">${title}</span><span class="set-s">${subtitle}</span></span>
    <input type="checkbox" data-action="toggle" data-key="${key}" ${on ? "checked" : ""}>
    <span class="toggle-state" aria-hidden="true"><span class="when-on">on</span><span class="when-off">off</span></span><span class="sw" aria-hidden="true"></span></label>`;
}

// A segmented block: label + optional hint stacked, then the full-width control on its own line.
function segBlock(label, hint, action, current, options) {
  const segs = options.map((o) =>
    `<button class="sopt ${current === o.v ? "on" : ""}" data-action="${action}" data-value="${o.v}">${o.label}</button>`).join("");
  return `<div class="set-seg-row">
    <div class="set-tx"><span class="set-t">${label}</span>${hint ? `<span class="set-s">${hint}</span>` : ""}</div>
    <div class="set-seg">${segs}</div></div>`;
}

// Local-log history: the calendar overview and each seat's own windows are deliberately separate.
// The engine owns boundaries/attribution; this view only sums the four normalised token counts.
export function usageCount(tokens, basis = "all") {
  const [input = 0, read = 0, write = 0, output = 0] = tokens || [];
  if (basis === "read") return read;
  return basis === "output" ? output : input + write + output + (basis === "fresh" ? 0 : read);
}

export function fmtUsageTokens(n) {
  for (const [unit, suffix] of [[1e9, "B"], [1e6, "M"], [1e3, "K"]]) {
    if (n >= unit * .9995) {
      return new Intl.NumberFormat("en-US", { maximumFractionDigits: n / unit < 10 ? 1 : 0 }).format(n / unit) + suffix;
    }
  }
  return new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 }).format(n || 0);
}

function usageModels(by, basis, own = false) {
  const totals = {};
  for (const models of own ? [by || {}] : Object.values(by || {})) {
    for (const [id, tokens] of Object.entries(models)) totals[id] = (totals[id] || 0) + usageCount(tokens, basis);
  }
  return totals;
}
const usageSum = (models) => Object.values(models).reduce((a, b) => a + b, 0);
const usageSwatch = (m) => `<i class="u-swatch" style="background:var(--m${m.slot})" aria-hidden="true"></i>`;

function usageBar(models, totals, tall = false, hatch = false) {
  const total = usageSum(totals);
  return `<div class="u-bar${tall ? " u-tall" : ""}${hatch ? " u-hatch" : ""}">${models.filter((m) => totals[m.id] > 0).map((m) => {
    const share = totals[m.id] / total;
    return `<i${m.slot === 4 ? ' class="u-dark-ink"' : ""} style="flex:${totals[m.id]};background:var(--m${m.slot})" title="${esc(m.label)}: ${fmtUsageTokens(totals[m.id])} tokens">${tall && share >= .12 ? `<span>${Math.round(share * 100)}%</span>` : ""}</i>`;
  }).join("")}</div>`;
}

function usageColumns(periods, models, basis, selected, own = false, mode = "week") {
  const values = periods.map((p) => usageModels(p.by, basis, own));
  const totals = values.map(usageSum), max = Math.max(1, ...totals);
  const count = Math.max(1, periods.length);
  const columns = periods.map((p, idx) => {
    const untracked = own && p.approx && !usageSum(usageModels(p.by, "all", true));
    const label = `${p.label}: ${untracked ? "not tracked" : fmtUsageTokens(totals[idx]) + " tokens"}`;
    const parts = models.filter((m) => values[idx][m.id] > 0).map((m) => `<i style="flex:${values[idx][m.id]};background:var(--m${m.slot})"></i>`).join("");
    const inner = untracked ? '<span class="u-untracked u-hatch" aria-hidden="true"></span>'
      : `<span class="u-stack" style="height:${totals[idx] / max * 100}%">${parts}</span>`;
    return own ? `<div class="u-col${untracked ? " u-not-tracked" : ""}" role="img" aria-label="${esc(label)}" title="${esc(label)}${untracked ? ": extrapolated window before seat tracking" : ""}">${inner}</div>`
      : `<button class="u-col${idx === selected ? " u-selected" : ""}" data-action="usage-period" data-idx="${idx}" aria-pressed="${idx === selected}" aria-label="${esc(label)}" title="${esc(label)}">${inner}</button>`;
  }).reverse().join("");
  const ticks = periods.slice().reverse().map((p, i) => {
    const date = new Date(p.from);
    const tick = p.current ? "now" : (mode === "month" || i % 3 === 0)
      ? date.toLocaleDateString("en-US", { month: "short", ...(mode === "week" ? { day: "numeric" } : {}) }) : "";
    return `<span>${esc(tick)}</span>`;
  }).join("");
  return `<div class="u-chart" style="--columns:${count}"><div class="u-cols">${columns}</div><div class="u-ticks" aria-hidden="true">${ticks}</div></div>`;
}

function usageOrdinal(n) {
  return n + ([11, 12, 13].includes(n % 100) ? "th" : ({ 1: "st", 2: "nd", 3: "rd" }[n % 10] || "th"));
}

function usageSeatPanel(seat, usage, totals, view) {
  const own = usage.own?.[seat.key];
  let windows = "";
  if (own) {
    const monthly = view.mode === "month" && own.month;
    const periods = monthly ? own.month.periods : own.week;
    const current = periods?.find((p) => p.current);
    let caption = "own weekly windows";
    if (monthly) caption = own.month.source === "calendar" ? "calendar months"
      : `billing months${own.month.renews_day ? ` (renews on the ${usageOrdinal(own.month.renews_day)})` : ""}`;
    else if (current) {
      const date = new Date(current.to);
      caption += ` (resets ${date.toLocaleDateString("en-US", { weekday: "short" })} ${date.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" })})`;
    }
    windows = `<div class="u-own"><p class="u-window-caption">${esc(caption)}</p>
      ${view.mode === "month" && !monthly ? '<p class="u-fallback">no billing date known: weekly windows</p>' : ""}
      ${usageColumns(periods || [], usage.models, view.basis, null, true, monthly ? "month" : "week")}
      ${periods?.some((p) => p.approx && !usageSum(usageModels(p.by, "all", true))) ? '<p class="u-fallback">striped windows: not tracked</p>' : ""}
      ${current?.limit_pct != null ? `<div class="u-model-row u-current-limit"><span>current window · ${esc(current.label)}</span><b>${Math.round(current.limit_pct)}% of limit</b></div><div class="u-meter" role="meter" aria-label="current window limit used" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.max(0, Math.min(100, current.limit_pct))}"><i style="width:${Math.max(0, Math.min(100, current.limit_pct))}%"></i></div>` : ""}</div>`;
  }
  return `<div class="u-panel" id="usage-seat-${esc(encodeURIComponent(seat.key))}">
    ${usage.models.filter((m) => totals[m.id] > 0).map((m) => `<div class="u-model-row">${usageSwatch(m)}<span>${esc(m.label)}</span><b>${fmtUsageTokens(totals[m.id])}</b></div>`).join("") || '<p class="u-fallback">no tokens in this period</p>'}
    ${windows}</div>`;
}

function usageSeat(seat, period, usage, view) {
  const totals = usageModels(period.by?.[seat.key], view.basis, true), total = usageSum(totals);
  const open = view.open === seat.key;
  if (!total && !open) return "";
  const limits = (usage.own?.[seat.key]?.week || []).filter((w) => w.limit_pct != null
    && Date.parse(w.from) < Date.parse(period.to) && Date.parse(w.to) > Date.parse(period.from)).map((w) => w.limit_pct);
  const peak = limits.length ? Math.max(...limits) : null;
  const sub = seat.kind === "key" ? "paid per token" : seat.kind === "removed" ? "removed seat"
    : seat.kind === "unattributed" ? seat.note : peak == null ? "weekly limit peak unavailable"
      : `weekly limit peak ${Math.round(peak)}%${peak >= 100 ? " · ⚠ hit weekly limit" : ""}`;
  return `<article class="u-seat${seat.kind === "unattributed" ? " u-unattributed" : ""}">
    <button class="u-seat-toggle" data-action="usage-seat" data-key="${esc(seat.key)}" aria-expanded="${open}"${open ? ` aria-controls="usage-seat-${esc(encodeURIComponent(seat.key))}"` : ""}>
      <i class="u-dot u-${esc(seat.tool)}" aria-hidden="true"></i><span class="u-who"><b>${esc(seat.name)}</b><small>${esc([seat.tool, seat.plan].filter(Boolean).join(" · "))}</small></span><span class="u-total">${fmtUsageTokens(total)}</span>
      ${usageBar(usage.models, totals, false, seat.kind === "unattributed")}<span class="u-seat-sub">${esc(sub || "")}</span></button>
    ${open ? usageSeatPanel(seat, usage, totals, view) : ""}</article>`;
}

export function buildUsage(state, usage, view = {}) {
  view = { mode: "week", idx: 0, basis: "all", open: null, error: null, ...view };
  const mode = view.mode === "month" ? "month" : "week";
  const periods = usage?.calendar?.[mode] || [];
  const idx = Math.max(0, Math.min(view.idx, periods.length - 1));
  const period = periods[idx];
  let content;
  if (view.error) content = `<div class="u-state" role="alert"><p>couldn't read token usage</p><p>${esc(view.error)}</p><button data-action="usage-retry">try again</button></div>`;
  else if (!usage) content = '<div class="u-state" role="status"><div class="u-skeleton" aria-hidden="true"><i></i><i></i><i></i></div><p>reading your local logs…</p></div>';
  else if (!period || !Object.values(usage.calendar).some((ps) => ps.some((p) => usageSum(usageModels(p.by, "all")) > 0))) {
    content = '<div class="u-state"><p>No token usage found yet.</p><p>This view reads Claude Code and Codex logs on this Mac.</p></div>';
  } else {
    const totals = usageModels(period.by, view.basis), total = usageSum(totals);
    const previous = period.current ? period.prev_same_point : periods[idx + 1]?.by;
    const prevTotal = previous == null ? null : usageSum(usageModels(previous, view.basis));
    let delta = "no earlier period to compare";
    if (prevTotal > 0) {
      const change = (total - prevTotal) / prevTotal * 100;
      // Round first: a -0.4% change must not show a down arrow next to "0%".
      const pct = Math.round(Math.abs(change));
      delta = pct === 0 ? `about the same as ${period.current ? "the same point " : ""}last ${mode}`
        : `${change > 0 ? "▲ " : "▼ "}${pct}% vs ${period.current ? "same point " : ""}last ${mode}`;
    } else if (prevTotal === 0) delta = `no tokens ${period.current ? "at the same point " : ""}last ${mode}`;
    content = `<section class="u-hero" aria-label="selected period">
      <div class="u-stepper"><button data-action="usage-period" data-idx="${idx + 1}" aria-label="earlier ${mode}"${idx >= periods.length - 1 ? " disabled" : ""}>‹</button><span class="u-period">${esc(period.label)}${period.current ? " · so far" : ""}<small>${mode === "month" ? "calendar month" : "calendar week, Mon–Sun"} · all seats</small></span><button data-action="usage-period" data-idx="${idx - 1}" aria-label="later ${mode}"${idx === 0 ? " disabled" : ""}>›</button></div>
      <div class="u-figure"><b>${fmtUsageTokens(total)}</b><span>tokens</span></div>
      <div class="u-basis" role="group" aria-label="token count">${Object.entries({ all: ["all", "all tokens"], fresh: ["no cache reads", "everything except cache reads"], read: ["cache reads", "cache reads only"], output: ["output", "output tokens only"] }).map(([basis, [label, title]]) => `<button data-action="usage-basis" data-value="${basis}" aria-pressed="${basis === view.basis}" title="${title}">${label}</button>`).join("")}</div>
      <p class="u-delta">${delta}</p>${usageBar(usage.models, totals, true)}
      <div class="u-legend">${usage.models.filter((m) => totals[m.id] > 0).map((m) => `<span>${usageSwatch(m)}${esc(m.label)}</span>`).join("")}</div></section>
      <section class="u-history" aria-label="calendar history"><h2>last ${periods.length} ${mode}s · all seats</h2>${usageColumns(periods, usage.models, view.basis, idx, false, mode)}</section>
      <section class="u-seats" aria-label="usage by seat"><h2><span>by seat</span><span>tap for history</span></h2>${usage.seats.map((s) => usageSeat(s, period, usage, view)).join("") || '<p class="u-no-seats">no seat tokens for this count</p>'}</section>`;
  }
  const exported = view.export;
  const exportMessage = exported?.error || (exported?.path ? `saved to Downloads · ${exported.path.split("/").pop()}` : "");
  return `<div class="app set-app usage theme-${state?.settings?.theme === "dark" ? "dark" : "light"}"><header class="set-head"><button class="set-back" data-action="usage-back" aria-label="back">‹</button><h1 class="set-title">usage</h1><div class="u-mode" role="group" aria-label="period">${["week", "month"].map((m) => `<button data-action="usage-mode" data-value="${m}" aria-pressed="${mode === m}">${m}</button>`).join("")}</div></header>
    <div class="set-body" aria-label="token usage history" tabindex="0">${usage?.index?.done === false && !view.error ? `<p class="u-index" role="status">reading history… ${Math.max(0, Math.min(100, Math.round(usage.index.pct || 0)))}%</p>` : ""}${content}<footer class="u-note"><p>Read from Claude Code and Codex logs on this Mac. Nothing is sent anywhere.</p><button class="u-export" data-action="usage-export"${!usage || exported?.pending ? " disabled" : ""}>${exported?.pending ? "exporting…" : "export CSV"}</button>${exportMessage ? `<p class="u-export-message" role="status">${esc(exportMessage)}</p>` : ""}</footer></div></div>`;
}

// Settings sub-view (spec §9.1) — a full-panel pushed screen, NOT a modal. Renders into #root in
// place of the popover; back chevron / done / Esc pop back to main. Every change persists live.
export function buildSettings(state) {
  const s = state?.settings || {};
  const theme = s.theme === "dark" ? "dark" : "light";
  const app = state?.app;
  const version = app ? `v${app.version}${app.build && app.build !== "dev" ? ` · build ${app.build}` : ""}` : "";
  const newer = state?.update?.version ? ` · ${state.update.version} available` : "";
  return `<div class="app set-app theme-${theme}"><header class="set-head"><button class="set-back" data-action="settings-back" aria-label="back">‹</button><span class="set-title">settings</span><button class="set-done" data-action="settings-back">done</button></header>
    <div class="set-body"><section class="set-sec"><h1 class="set-label">switching</h1>
      ${toggleRow("auto_switch", "auto-switch", "move when a seat runs out", s.auto_switch)}
      ${toggleRow("supervise_shell", "supervise terminals", "include codex and claude commands", s.supervise_shell !== false)}
      ${toggleRow("restart_app", "restart the Codex app", "refresh its account after a switch", s.restart_app)}
      ${toggleRow("crossing_auto", "switch automatically between business and personal seats", "skip the question when moving between work and personal", s.crossing_auto === true)}
      <p class="support">with supervision off, only cx/cl auto-switch. terminals switch without restarting the desktop app.</p>
    </section><section class="set-sec"><h2 class="set-label">tools</h2>
      ${toggleRow("update_tools", "update claude &amp; codex", "install new versions, then restart idle sessions", s.update_tools !== false)}
    </section><section class="set-sec paid-settings"><h2 class="set-label">paid keys</h2>
      ${toggleRow("key_fallback", "allow paid use", "off stops sessions and new requests", s.key_fallback === true)}
      ${toggleRow("confirm_key_switch", "ask before using", "approve each move to a paid key", s.confirm_key_switch !== false)}
      <p class="support">paid use allows fallback and pinned terminals to spend real money. sent turns may still bill after stopping. this app does not cap spend.</p>
      <p class="support">turning “ask before using” off allows eligible keys to spend without asking again.</p>
    </section><section class="set-sec"><h2 class="set-label">appearance</h2>
      ${segBlock("theme", "", "set_theme", theme, THEME_OPTS)}
      <div class="set-legend"><p>in your menu bar</p><div>${doorMark({door:"open"})}<span>a model is free</span></div><div>${doorMark({door:"shut"})}<span>every seat is resting</span></div>
      </div>
    </section><p class="set-ver">ai guest list ${esc(version + newer)}</p></div></div>`;
}


// Inline app/icon.svg: the header keeps the complete app mark at native icon size.
function appIcon() { return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" class="app-icon" width="20" height="20" role="img" aria-label="ai guest list" focusable="false">
  <defs>
    <linearGradient id="tile" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#ffe6ad"/>
      <stop offset="55%" stop-color="#f7c668"/>
      <stop offset="100%" stop-color="#e7a23f"/>
    </linearGradient>
    <radialGradient id="glow" cx="50%" cy="40%" r="62%">
      <stop offset="0%" stop-color="#fff6df" stop-opacity=".95"/>
      <stop offset="100%" stop-color="#fff6df" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="ball" cx="38%" cy="30%" r="78%">
      <stop offset="0%" stop-color="#ffffff"/>
      <stop offset="40%" stop-color="#bfe9df"/>
      <stop offset="100%" stop-color="#2f8a78"/>
    </radialGradient>
    <linearGradient id="leaf" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0%" stop-color="#f5eedd"/>
      <stop offset="100%" stop-color="#d8c8a8"/>
    </linearGradient>
    <clipPath id="ballClip"><circle cx="512" cy="470" r="172"/></clipPath>
    <clipPath id="tileClip"><rect x="92" y="92" width="840" height="840" rx="200"/></clipPath>
  </defs>

  <!-- squircle tile (macOS-style) -->
  <rect x="92" y="92" width="840" height="840" rx="200" fill="url(#tile)"/>
  <g clip-path="url(#tileClip)">
    <rect x="92" y="92" width="840" height="840" fill="url(#glow)"/>

    <!-- door swung open on the left -->
    <g transform="rotate(-7 250 520)">
      <rect x="150" y="150" width="120" height="740" rx="26" fill="url(#leaf)"/>
      <circle cx="244" cy="540" r="13" fill="#cf9b2e"/>
    </g>

    <!-- disco ball: string, glow, body, facets, highlight -->
    <line x1="512" y1="120" x2="512" y2="300" stroke="#b5905a" stroke-width="9"/>
    <circle cx="512" cy="470" r="200" fill="#fff2cf" opacity=".5"/>
    <circle cx="512" cy="470" r="172" fill="url(#ball)"/>
    <g clip-path="url(#ballClip)" stroke="#2c7e6d" stroke-width="7" opacity=".5" fill="none">
      <line x1="392" y1="470" x2="632" y2="470"/>
      <path d="M360 388 q152 70 304 0"/>
      <path d="M360 552 q152 -70 304 0"/>
      <line x1="452" y1="306" x2="452" y2="634"/>
      <line x1="512" y1="298" x2="512" y2="642"/>
      <line x1="572" y1="306" x2="572" y2="634"/>
    </g>
    <ellipse cx="455" cy="408" rx="46" ry="30" fill="#ffffff" opacity=".92"/>

    <!-- twinkles -->
    <circle cx="300" cy="300" r="17" fill="#46c2a8"/>
    <circle cx="745" cy="300" r="14" fill="#e0795a"/>
    <circle cx="735" cy="690" r="18" fill="#f3c969"/>
    <circle cx="690" cy="780" r="12" fill="#7c6cf0"/>
    <circle cx="360" cy="760" r="13" fill="#e0795a"/>
  </g>
</svg>`; }

function subscriptionSeats(state) {
  return ["codex", "claude"].flatMap((tool) => (state?.tools?.[tool]?.seats || []).map((seat) => ({ ...seat, tool })));
}
function paidCount(state) {
  const pinned = state?.pinned_sessions || [];
  return pinned.length + (state?.running_key_seats || []).filter((id) => !pinned.some((s) => (s.key_seat?.id || s.email) === id)).length;
}
// Distinct shapes and written states keep approvals readable without colour.
function stateGlyph(kind) {
  const paths = {
    active: '<circle cx="6" cy="6" r="5.2" stroke-width="1.2"/><circle cx="6" cy="6" r="2.8" fill="currentColor" stroke="none"/>',
    ready: '<circle cx="6" cy="6" r="4.6" stroke-width="1.4"/>',
    limited: '<circle cx="6" cy="6" r="4.6" stroke-width="1.4"/><path d="M3.4 6h5.2" stroke-width="1.6"/>',
    out: '<circle cx="6" cy="6" r="4.6" stroke-width="1.4"/><path d="M2.8 9.2l6.4-6.4" stroke-width="1.6"/>',
    key: '<rect x="2" y="2" width="8" height="8" rx="1.5" stroke-width="1.4"/>',
    warn: '<path d="M6 1.4L11 10.4H1z"/><path d="M6 4.6v2.7M6 8.6v.1" stroke-width="1.4"/>',
  };
  return `<svg class="state-glyph" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[kind] || paths.ready}</svg>`;
}

function limitedSeat(seat) {
  return !signedOut(seat) && (seat.limited || ["resting", "queued"].includes(seat.status));
}

function usageIssue(seat) {
  const error = seat.usage?.error;
  return entitlementRevoked(seat) ? "check your subscription to refresh usage" : ({
    unauthorized: "sign in to refresh usage", forbidden: "check your subscription to refresh usage",
    no_token: "sign in to refresh usage" })[error] || "";
}

// Identity stays legible in the block, sheet and inline details. Only known plan
// labels are public copy; provider-internal enums must not leak into the interface.
export function seatIdentity(seat, peers = [], includeMetadata = true) {
  const name = String(seat.name || seat.email || "seat");
  const duplicate = peers.filter((s) => String(s.name || s.email || "seat").toLowerCase() === name.toLowerCase());
  const short = (email) => {
    const [local, domain = ""] = String(email || "").split("@");
    return local.includes("+") ? local.slice(local.lastIndexOf("+") + 1) : domain.replace(/\.[^.]+$/, "") || local;
  };
  let suffix = duplicate.length > 1 ? short(seat.email) : "";
  if (suffix && duplicate.some((s) => s.email !== seat.email && short(s.email) === suffix)) suffix = String(seat.email).split("@")[0];
  if (suffix && duplicate.some((s) => s.email !== seat.email && String(s.email).split("@")[0] === suffix)) suffix = seat.email;
  const parts = [name, ...seatTraits(seat)].filter((part, i, all) => !all.slice(0, i).some((prior) => prior.toLowerCase() === part.toLowerCase()));
  return (includeMetadata ? parts.join(" · ") : name) + (suffix ? ` · ${suffix}` : "");
}

// Kind and plan when known. A plan the app doesn't recognise (providers add new ones, e.g.
// "Self_Serve_Business_Prolite") is left out rather than shown as "plan unknown".
function seatTraits(seat) {
  const kind = ["business", "personal"].includes(seat.kind) ? seat.kind : "";
  const raw = typeof seat.plan === "string" ? seat.plan.trim().toLowerCase() : "";
  const plan = Object.prototype.hasOwnProperty.call(PLAN_CHIPS, raw) ? raw : "";
  return [...new Set([kind, plan].filter(Boolean))];
}
function seatMetadata(seat) {
  return seatTraits(seat).join(" · ");
}

const ICON = {
  usage: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><path d="M3 12V8m5 4V3m5 9V6"/></svg>',
  alert: '<svg viewBox="0 0 14 14" aria-hidden="true"><circle cx="7" cy="7" r="6.2" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M7 3.6v4.1" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><circle cx="7" cy="10.2" r=".95" fill="currentColor"/></svg>',
  clock: '<svg viewBox="0 0 14 14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4"><circle cx="7" cy="7" r="6.2"/><path d="M7 3.8V7l2.2 1.4" stroke-linecap="round"/></svg>',
  check: '<svg viewBox="0 0 12 12" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M2.5 6.2l2.3 2.3 4.7-5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  rest: '<svg viewBox="0 0 12 12" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M9.5 7.6A4.2 4.2 0 0 1 4.4 2.5a4.2 4.2 0 1 0 5.1 5.1z"/></svg>',
  plus: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><path d="M8 3v10M3 8h10"/></svg>',
  more: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="currentColor"><circle cx="3.2" cy="8" r="1.4"/><circle cx="8" cy="8" r="1.4"/><circle cx="12.8" cy="8" r="1.4"/></svg>',
  chev: '<svg class="chev" viewBox="0 0 10 10" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M2 3.6l3 3 3-3"/></svg>',
  update: '<svg viewBox="0 0 14 14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4"><circle cx="7" cy="7" r="6.2"/><path d="M7 10.2V4.2M4.6 6.4L7 4l2.4 2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  switch: '<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><path d="M2 4h7l-2-2M10 8H3l2 2"/></svg>',
};
const mark = (tool) => `<span class="mark${tool === "claude" ? " mark--claude" : ""}" aria-hidden="true"></span>`;
const detailId = (tool, email) => `seat-detail-${encodeURIComponent(tool)}-${encodeURIComponent(email)}`;
function nameButton(tool, seat, peers, openDetails, showMetadata = false) {
  const label = tool === "key" ? seat.label : seatIdentity(seat, peers);
  const name = tool === "key" ? seat.label : seatIdentity(seat, peers, false);
  const traits = showMetadata && tool !== "key" ? seatMetadata(seat) : "";
  const metadata = traits ? `<span class="seat-metadata" title="${esc(traits)}">${esc(traits)}</span>` : "";
  const email = tool === "key" ? seat.id : seat.email;
  return `<button class="seatname" data-action="seat-details" data-tool="${esc(tool)}" data-email="${esc(email)}" aria-expanded="${openDetails.has(JSON.stringify([tool, email]))}" aria-controls="${detailId(tool, email)}" aria-label="${esc(label)}, details"><span class="seat-identity" title="${esc(label)}">${esc(name)}</span>${metadata}${ICON.chev}</button>`;
}

export function seatWindows(seat) {
  const out = signedOut(seat);
  return ["5h", "weekly"].filter((win) => !Array.isArray(seat.usage?.reported_windows) || seat.usage.reported_windows.includes(win)).map((win) => {
    const used = out || seat.usage_unknown ? null : pct(seat, win);
    const reset = out ? null : seat.usage?.windows?.[win]?.resets_at;
    return { key: win, label: win === "5h" ? "5h" : "week", left: used === null ? null : Math.round(100 - used),
      reset: Number.isFinite(Date.parse(reset)) ? reset : null };
  });
}
function tighter(seat) {
  return seatWindows(seat).sort((a, b) => (a.left ?? 101) - (b.left ?? 101))[0];
}
const leftText = (seat) => {
  const left = tighter(seat)?.left;
  // No reading is not news: say nothing rather than "usage unknown" (callers drop the empty part).
  return left == null ? "" : `${seat.usage_stale ? "~" : ""}${left === 100 ? "full" : `${left}% left`}`;
};
function timed(at, prefix = "", past = "resetting…", approximate = false) {
  if (!Number.isFinite(Date.parse(at))) return "";
  return `<span data-reset-at="${esc(at)}" data-clock-prefix="${esc(prefix)}" data-past-text="${esc(past)}"${approximate ? ' data-clock-approx="true"' : ""} title="${esc(new Date(at).toLocaleString())}">${resetIsPast(at) ? past : `${prefix}${prefix ? " " : ""}${approximate ? "~" : ""}${fmtCountdown(at)}`}</span>`;
}
function refillClock(iso, now = Date.now()) {
  const date = new Date(iso), today = new Date(now);
  if (!Number.isFinite(date.getTime())) return "";
  const hm = `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
  const days = Math.round((new Date(date).setHours(0, 0, 0, 0) - new Date(today).setHours(0, 0, 0, 0)) / 864e5);
  return days === 0 ? hm : days === 1 ? `tomorrow ${hm}`
    : `${["sun", "mon", "tue", "wed", "thu", "fri", "sat"][date.getDay()]} ${date.getDate()} ${["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"][date.getMonth()]}, ${hm}`;
}
function backAt(seat) {
  if (Number.isFinite(Date.parse(seat.limited_until))) return seat.limited_until;
  // Both exhausted windows must refill before this seat is usable again.
  return seatWindows(seat).filter((w) => w.left === 0 && w.reset).sort((a, b) => Date.parse(b.reset) - Date.parse(a.reset))[0]?.reset;
}
function backText(seat, prefix = "back in") {
  const at = backAt(seat);
  if (!at) return "";
  return `${seat.usage_stale ? '<span class="sr-only">approximate, last known reading: </span>' : ""}${timed(at, prefix, "resetting…", seat.usage_stale)}`;
}
// Match local calendar days, including across DST boundaries.
function detailClock(iso, now = Date.now()) {
  const date = new Date(iso);
  if (!Number.isFinite(date.getTime())) return "";
  const today = date.toDateString() === new Date(now).toDateString();
  const day = today ? "" : `${date.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" }).replace(/,/g, "")} · `;
  return `${day}${fmtClock(iso)}`;
}
function detailGroup(label, rows) {
  return rows ? `<section class="detail-group" aria-label="${label}"><h3>${label}</h3><dl>${rows}</dl></section>` : "";
}
export const seatNameId = (tool, email) => `${detailId(tool, email)}-name`;
// Match Python str.split whitespace (including NEL and the ASCII record separators).
export const normalizeSeatName = (value) => value.replace(/[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/gu, " ").replace(/^ | $/g, "");
const effectiveSeatName = (seat) => seat.name || seat.email.split("@")[0];
const storedSeatName = (seat) => seat.custom_name ?? seat.name ?? "";
// Expanding upper/lower pairs compare like Python casefold; keep dotless ı distinct from i.
// Matches Python casefold for Latin, Greek and Cyrillic; rare scripts may differ, covered by the engine's inline refusal.
const foldedName = (value) => [...value].map((c) => c === "ı" ? c : c.toUpperCase().toLowerCase()).join("").replace(/ß/g, "ss");
function seatNameClash(state, tool, email, name) {
  return name && subscriptionSeats(state).find((other) =>
    (other.tool !== tool || other.email !== email) && foldedName(effectiveSeatName(other)) === foldedName(name));
}
export function seatNameError(state, tool, email, value) {
  const name = normalizeSeatName(value);
  if ([...name].length > 32) return "Keep it to 32 characters.";
  const current = state.tools?.[tool]?.seats?.find((s) => s.email === email);
  if (current && foldedName(name) === foldedName(effectiveSeatName(current))) return "";
  const clash = seatNameClash(state, tool, email, name);
  return clash ? `"${effectiveSeatName(clash)}" is already the ${clash.tool === "codex" ? "Codex" : "Claude"} seat ${clash.email}. Pick another name.` : "";
}
function seatNameGroup(state, tool, seat, edits) {
  const edit = edits.get(JSON.stringify([tool, seat.email]));
  const value = edit?.value ?? storedSeatName(seat);
  const error = edit?.error || seatNameError(state, tool, seat.email, value);
  const id = seatNameId(tool, seat.email), fallback = seat.email.split("@")[0];
  const data = `data-tool="${esc(tool)}" data-email="${esc(seat.email)}"`;
  const disabled = edit?.pending || error || normalizeSeatName(value) === storedSeatName(seat);
  const clash = seatNameClash(state, tool, seat.email, effectiveSeatName(seat));
  return `<section class="detail-group seat-name" aria-label="Name"><h3><label for="${esc(id)}">Name</label></h3>
    <div class="seat-name-row"><input type="text" id="${esc(id)}" data-action="seat-name-input" ${data} value="${esc(value)}" placeholder="${esc(fallback)}" aria-invalid="${Boolean(error)}" aria-describedby="${esc(id)}-message"${edit?.pending ? ' readonly aria-busy="true"' : ""}>
    <button class="row-action" data-action="seat-name-save" ${data}${disabled ? " disabled" : ""}>Save</button></div>
    <p class="seat-name-message${error ? " seat-name-error" : ""}" id="${esc(id)}-message" role="status">${esc(error || (edit?.saved ? "Saved." : `Leave blank to show ${fallback}.`))}</p>
    ${clash ? `<p class="seat-name-note">Another seat is also called ${esc(effectiveSeatName(seat))}. Rename one to tell them apart.</p>` : ""}</section>`;
}
function rowDetails(tool, seat, peers, openDetails, state, nameEdits) {
  const key = tool === "key", email = key ? seat.id : seat.email;
  const open = openDetails.has(JSON.stringify([tool, email]));
  let rows;
  if (key) rows = keySeatDetails(seat);
  else {
    const fetched = seat.usage_fetched_at || seat.usage?.fetched_at || "";
    rows = "";
    const noReadingMsg = tool === "claude" ? "reads usage while a session runs" : "no reading yet";
    if (signedOut(seat)) rows += '<dt>status</dt><dd>signed out; sign in to see usage</dd>';
    else rows += seatWindows(seat).map((w) => `<dt>${w.label}</dt><dd>${w.left == null ? noReadingMsg : `${seat.usage_stale ? "~" : ""}${w.left}% left`}${w.reset ? ` · resets <time datetime="${esc(w.reset)}">${esc(detailClock(w.reset))}</time> (${timed(w.reset, "in")})` : ""}</dd>`).join("");
    const action = limitedSeat(seat) || (!isActive(seat) && !signedOut(seat) && !usable(seat)) ? seatAction(tool, seat, "switch") : "";
    if (action) rows += `<dt>action</dt><dd>${action}</dd>`;
    rows = seatNameGroup(state, tool, seat, nameEdits) + detailGroup("usage", rows + `<dt class="sr-only">updated</dt><dd class="detail-note">${seat.usage_stale ? "last known reading; " : ""}<span data-usage-at="${esc(fetched)}">${fmtUsageAge(fetched)}</span></dd>`);
    let session = "";
    if (seat.in_session) session += `<dt class="sr-only">terminal</dt><dd class="detail-note">terminal attached<span data-session-at="${esc(seat.session_started_at)}">${fmtSessionAge(seat.session_started_at)}</span></dd>`;
    if (seat.last_on_floor) session += `<dt class="sr-only">last used</dt><dd class="detail-note">last used <time datetime="${esc(seat.last_on_floor)}">${esc(detailClock(seat.last_on_floor))}</time></dd>`;
    rows += detailGroup("session", session);
    rows += detailGroup("account", `<dt>email</dt><dd>${esc(seat.email)}</dd><dt>plan</dt><dd>${esc(seatIdentity(seat, peers))}</dd>`);
    rows += `<div class="detail-actions"><button class="row-action destructive" data-action="remove" data-tool="${esc(tool)}" data-email="${esc(seat.email)}">remove seat</button></div>`;
  }
  return `<div class="details" id="${detailId(tool, email)}"${open ? "" : " hidden"}>${rows}</div>`;
}
function toolPlan(tool, state) {
  const seats = state?.tools?.[tool]?.seats || [];
  const keys = (state?.keys || []).filter((s) => (s.harness || "codex") === tool);
  const ready = seats.filter((s) => usable(s) && !isActive(s));
  const selection = state?.tools?.[tool]?.selection;
  const next = ready.find((s) => selection?.available && selection.email === s.email) || ready[0];
  const limited = seats.filter(limitedSeat).sort((a, b) => (Date.parse(backAt(a)) || Infinity) - (Date.parse(backAt(b)) || Infinity));
  const lead = seats.find(isActive) || limited[0] || null;
  return { tool, seats, keys, ready, limited, next, lead };
}

export function headerVerdict(state) {
  const seats = subscriptionSeats(state);
  const ready = seats.filter(usable);
  const hard = seats.filter((s) => signedOut(s) || signinNeeded(s) || entitlementRevoked(s)).length
    + (state?.pending_crossings || []).length
    + (state?.pending_key_switches || []).filter((r) => r.status === "pending" && Date.parse(r.expires_at) > Date.now()).length
    + engineWarnings(state).filter(hardWarning).length + Number(Boolean(supervisionProblem(state)));
  if (hard) return `<button class="chip chip--hard" data-action="attention">${ICON.alert}${hard} needs you</button>`;
  if (seats.length && !ready.length && seats.every(limitedSeat)) return `<span class="chip chip--soft">${ICON.rest}all limited</span>`;
  if (seats.some((s) => signinExpiring(s))) return `<span class="chip chip--soft">${ICON.clock}renew soon</span>`;
  return seats.length || state?.keys?.length ? `<span class="chip chip--calm">${ICON.check}all good</span>` : "";
}
function thenLine(p, state) {
  const label = (s) => esc(seatIdentity(s, p.seats));
  const next = p.next;
  let text;
  if (next) {
    const approval = switchNeedsConfirmation(state, p.tool, next.email)
      || (state.pending_crossings || []).some((r) => r.tool === p.tool && r.to === next.email);
    text = `${[label(next), leftText(next)].filter(Boolean).join(", ")}${approval ? ' <span class="muted">(needs approval)</span>' : ""}`;
  } else {
    const back = p.limited.find((s) => s !== p.lead);
    const key = p.keys[0];
    text = back ? `${usable(p.lead) ? "nothing ready. " : ""}${label(back)} ${backText(back, usable(p.lead) ? "back in" : "in") || "limited"}` : '<span class="muted">nothing ready</span>';
    if (key) text = `${back ? `${text}, or ` : ""}${esc(key.label)} now, paid${key.responses_verified === false || key.last_proof?.outcome === "incompatible" ? "; endpoint unproven" : ""}`;
  }
  return `<p class="then"><b>then</b> ${text}</p>`;
}
function seatIssues(p, openDetails, state, nameEdits) {
  return p.seats.map((seat) => {
    const out = signedOut(seat), revoked = entitlementRevoked(seat);
    const hard = out || signinNeeded(seat) || revoked;
    const issues = [];
    if (revoked) issues.push("check your subscription to refresh usage");
    else if (out) issues.push(isActive(seat) ? "on now · signed out" : "signed out");
    else if (signinNeeded(seat)) issues.push("sign-in needed");
    if (!out && signinExpiring(seat)) issues.push(signinExpiryLine(seat, "span"));
    const error = usageIssue(seat);
    if (!out && !hard && error) issues.push(esc(error));
    if (!issues.length) return "";
    const representedHere = seat !== p.lead && hard;
    return `<div class="issue issue--${hard ? "hard" : "soft"}" data-tool="${esc(p.tool)}" data-email="${esc(seat.email)}" role="group" aria-label="${esc(p.tool)} ${esc(seat.name || seat.email)} attention">${hard ? ICON.alert : ICON.clock}<div>${representedHere ? nameButton(p.tool, seat, p.seats, openDetails) : `<b>${esc(seatIdentity(seat, p.seats))}</b>`} ${issues.join("; ")}</div>${seatAction(p.tool, seat, "signin")}</div>${representedHere ? rowDetails(p.tool, seat, p.seats, openDetails, state, nameEdits) : ""}`;
  }).join("");
}
function toolBlock(p, state, pending, openDetails, nameEdits) {
  const s = p.lead;
  let head = '<div class="now"><span class="tag">nothing on</span></div>';
  if (s) {
    const out = signedOut(s), attention = out || signinNeeded(s) || entitlementRevoked(s);
    const limited = limitedSeat(s), t = tighter(s), other = seatWindows(s).find((w) => w.key !== t?.key);
    const back = limited ? backAt(s) : null;
    const metadata = [esc(seatMetadata(s)), t?.reset ? timed(t.reset, `${t.label} resets in`) : ""].filter(Boolean).join(" · ");
    const secondary = other && other.left != null ? `<span aria-label="${s.usage_stale ? "last known: " : ""}${other.label} ${other.left}% left">${other.label} ${s.usage_stale ? "~" : ""}${other.left}%</span>` : "";
    const active = isActive(s) && !out && !signinNeeded(s) && !entitlementRevoked(s) && !limited;
    const name = `<div class="now-seat">${nameButton(p.tool, s, p.seats, openDetails)}${active ? '<span class="tag">on now</span>' : ""}</div>`;
    if (attention) head = `<div class="now">${name}</div>`;
    else if (limited) head = `<div class="now">${name}<span class="fig fig--time">${back ? backText(s, "") : "—"}</span><span class="fig-l">${back ? "until back" : "limited"}</span></div><div class="meta limited-meta"><span>${[esc(seatMetadata(s)), `limited${t && back && !resetIsPast(back) ? `, ${t.label} refills ${refillClock(back)}` : ""}`].filter(Boolean).join(" · ")}</span>${secondary}</div>`;
    else head = `<div class="now">${name}<span class="fig">${t?.left == null ? "—" : `${s.usage_stale ? "~" : ""}${t.left}<small>%</small>`}</span><span class="fig-l">${t?.left == null ? (p.tool === "claude" ? "reads usage while a session runs" : "no reading yet") : `of ${t.label} left`}</span></div>
      ${t?.left != null ? `<div class="bar" role="img" aria-label="${s.usage_stale ? "last known: " : ""}${t.left}% of the ${t.label} window left"><i style="width:${t.left}%"></i></div>` : ""}
      ${metadata || secondary ? `<div class="meta">${metadata ? `<span>${metadata}</span>` : ""}${secondary}</div>` : ""}`;
    head += rowDetails(p.tool, s, p.seats, openDetails, state, nameEdits);
  }
  const crossings = crossingRequests({ pending_crossings: (state.pending_crossings || []).filter((r) => r.tool === p.tool) });
  const target = p.seats.find((s) => pending?.tool === p.tool && pending.email === s.email);
  return `<section class="tool" data-tool="${esc(p.tool)}" aria-label="${esc(p.tool)}"><div class="toolname">${mark(p.tool)}${esc(p.tool)}</div><div class="answer">${head}${thenLine(p, state)}</div>${seatIssues(p, openDetails, state, nameEdits)}${crossings}${target ? switchConfirmation(p.tool, target, pending) : ""}</section>`;
}
function listRows(p, state, openDetails, nameEdits) {
  const rest = [...p.ready, ...p.keys, ...p.seats.filter((s) => !p.ready.includes(s))]
    .filter((s) => s !== p.lead && (s.id || (!signedOut(s) && !signinNeeded(s) && !entitlementRevoked(s))));
  const spending = new Set([...(state.running_key_seats || []), ...(state.pinned_sessions || []).map((s) => s.key_seat?.id || s.email)]);
  return rest.map((s, i) => {
    const key = p.keys.includes(s), limited = !key && limitedSeat(s);
    const text = key ? `${spending.has(s.id) ? "spending now, " : ""}paid per token<span class="sr-only">; no app spend cap</span>` : limited ? ["limited", backText(s)].filter(Boolean).join(", ") : [p.next === s ? '<span class="state--strong">next</span>' : "", leftText(s)].filter(Boolean).join(", ");
    const action = key ? `<button class="row-action" data-action="key-terminal" data-id="${esc(s.id)}" aria-label="${esc(`use ${s.label} in a new paid terminal`)}">new terminal</button>` : limited ? "" : seatAction(p.tool, s, "switch");
    return `<div class="seat${i === 0 ? " first-of-tool" : ""}${key ? " key-seat" : ""}" data-seat-email="${esc(key ? s.id : s.email)}"><div class="row"><span class="toolname">${i === 0 ? `${mark(p.tool)}${esc(p.tool)}` : `<span class="sr-only">${esc(p.tool)}</span>`}</span>${nameButton(key ? "key" : p.tool, s, p.seats, openDetails, true)}${text ? `<span class="state">${text}</span>` : ""}${action}</div>${rowDetails(key ? "key" : p.tool, s, p.seats, openDetails, state, nameEdits)}</div>`;
  }).join("");
}

// --- popover ----------------------------------------------------------------------------------
export function buildHTML(state, pendingSwitch = null, openDetails = new Set(), nameEdits = new Map()) {
  const theme = state?.settings?.theme === "dark" ? "dark" : "light";
  const seats = subscriptionSeats(state), paid = paidCount(state);
  const mood = paid ? "spending" : seats.some(usable) ? "ready" : seats.length ? "resting" : "empty";
  const problems = engineBanner(state) + supervisionBanner(state), update = updateLine(state);
  const prompts = keyConfirmations(state), asking = prompts.includes('class="key-confirm"');
  const tools = [...new Set(["codex", "claude", ...(state.keys || []).map((k) => k.harness || "codex"), ...(state.pending_crossings || []).map((r) => r.tool)])];
  const plans = tools.map((tool) => toolPlan(tool, state)).filter((p) => p.seats.length || p.keys.length || (state.pending_crossings || []).some((r) => r.tool === p.tool));
  const emptyWithoutWelcome = !seats.length && !state?.keys?.length && (plans.length || asking);
  return `<div class="app ambient-app now-next theme-${theme} mood-${mood}">
    <header class="top"><span class="brand">${appIcon()}</span>${headerVerdict(state)}<div class="top-actions">
      <button class="ibtn" data-action="usage" aria-label="token usage">${ICON.usage}</button>
      <div class="header-menu"><button class="ibtn" data-action="menu" data-menu="add" aria-label="add a subscription seat or API key" aria-haspopup="menu" aria-expanded="false">${ICON.plus}</button><nav class="menu" role="menu" aria-label="add" hidden><button role="menuitem" data-action="add" data-tool="codex">codex seat <span class="sub">sign in</span></button><button role="menuitem" data-action="add" data-tool="claude">claude seat <span class="sub">sign in</span></button><hr><button role="menuitem" data-action="key-start">api key <span class="sub">paid</span></button><button role="menuitem" data-action="add">a subscription seat</button></nav></div>
      <div class="header-menu"><button class="ibtn" data-action="menu" data-menu="more" aria-label="app menu" aria-haspopup="menu" aria-expanded="false">${ICON.more}</button><nav class="menu" role="menu" aria-label="more" hidden><button role="menuitemcheckbox" aria-checked="${!!state?.settings?.auto_switch}" data-action="toggle" data-key="auto_switch">auto-switch <span class="sub">${state?.settings?.auto_switch ? "on" : "off"}</span></button><hr><button role="menuitem" data-action="update-check">check for updates</button><button role="menuitem" data-action="settings">settings…</button><button role="menuitem" data-action="quit">quit</button></nav></div></div></header>
    <div class="body" aria-label="seat availability" tabindex="0"><div class="content">${problems ? `<div class="app-problems">${problems}</div>` : ""}${update ? `<div class="app-notes">${update}</div>` : ""}${prompts}${paid ? paidUseControl(state) : ""}${plans.length ? `<div class="field">${plans.map((p) => toolBlock(p, state, pendingSwitch, openDetails, nameEdits)).join("")}</div><div class="sheet">${plans.map((p) => listRows(p, state, openDetails, nameEdits)).join("")}</div>` : !asking ? `<div class="field welcome"><p class="welcome-title">no seats yet</p><p>use ＋ above to add a subscription or API key.</p><button class="act act--strong" data-action="add">add a seat</button></div>` : ""}${emptyWithoutWelcome ? `<p class="empty">use ＋ above to add a subscription or API key.</p>` : ""}</div></div>
    <footer class="foot">${ICON.switch}<span class="footer-status" role="status" aria-live="polite">${state?.settings?.auto_switch ? "auto-switch on, moves when a seat runs out" : "auto-switch off, you switch by hand"}</span></footer></div>`;
}

function paidUseControl(state) {
  const count = paidCount(state);
  if (!count) return "";
  const pinned = state?.pinned_sessions || [];
  const stopping = state?.settings?.key_fallback === false;
  const running = (state?.running_key_seats || []).filter((id) => !pinned.some((s) => (s.key_seat?.id || s.email) === id)).map((id) => {
    const seat = state?.keys?.find((key) => key.id === id);
    return `<article class="paid-session"><div><h2>${esc(seat?.label || id)}</h2><p>${esc(seat?.harness || "")} fallback</p><p class="key-model">${esc(seat?.model || "")}</p></div><button data-action="key-stop"${stopping ? " disabled" : ""}>${stopping ? "stopping…" : "stop all"}</button></article>`;
  }).join("");
  return `<section class="paid-use-control" aria-label="paid sessions"><h1 role="status">${stopping ? "paid use is stopping…" : "your keys are spending."}</h1><div class="reading" role="status"><span class="reading-value">${count}</span><span class="reading-unit">paid ${count === 1 ? "session" : "sessions"}</span></div>
    <div class="paid-session-list">${pinnedSessions(state)}${running}</div><button class="primary stop-all" data-action="key-stop"${stopping ? " disabled" : ""}>${stopping ? "stopping paid use…" : "stop all paid use"}</button>
    <p class="support billing-note">stops sessions and new paid requests.<br>sent turns may still bill.</p></section>`;
}

export function pinnedSessions(state) {
  return (state?.pinned_sessions || []).map((session) => {
    const key = session.key_seat || {};
    return `<article class="paid-session"><div><h2>${esc(key.label || session.email)}</h2><p>${esc(session.tool)} terminal ${esc(session.pid)}</p><p class="key-model">${esc(key.model)}</p></div>
      <button class="session-end" data-action="end-pinned-session" data-tool="${esc(session.tool)}" data-pin="${esc(session.pin)}"${session.end_requested ? " disabled" : ""}>${session.end_requested ? "ending…" : "end"}</button></article>`;
  }).join("");
}

// Key providers mirror providers.py's harness gate: chat-only catalogs are not usable seats.
// No price table lives here. Every amount comes from a bridge price envelope.
export const KEY_PROVIDERS = {
  openai: { name: "openai", harness: "codex", pricing: true },
  anthropic: { name: "anthropic", harness: "claude", pricing: true },
  openrouter: { name: "openrouter", harness: "codex", priced: true, pricing: true },
  langdock: { name: "langdock (openai models)", harness: "codex", regional: true, pricing: true },
  langdock_anthropic: { name: "langdock (claude models)", harness: "claude", regional: true, pricing: true },
  deepseek: { name: "deepseek", harness: "codex", pricing: true },
  xai: { name: "xai", harness: "codex", priced: true, pricing: true },
  groq: { name: "groq", harness: "codex", unverified: true, pricing: true },
  openai_compatible: { name: "openai-compatible", harness: "codex", unverified: true },
};

function providerName(seat) {
  return `${KEY_PROVIDERS[seat.provider]?.name || seat.provider || "key"}${seat.region ? `, ${seat.region}` : ""}`;
}

// Reject missing/blank/boolean values before numeric coercion: Number(null) is NOT a free model.
// Preserve decimal strings until formatting, including tiny nonzero rates.
function amount(value) {
  if (!["string", "number"].includes(typeof value) || String(value).trim() === "") return null;
  return Number.isFinite(Number(value)) && Number(value) >= 0 ? String(value) : null;
}
export function formatPrice(value) {
  if (amount(value) === null) return "price unavailable";
  const number = Number(value);
  return `$${number.toLocaleString("en-US", { useGrouping: false,
    ...(number >= 1 ? { maximumFractionDigits: 2 } : { maximumSignificantDigits: 3 }) })}`;
}
function priceRate(price, name, seen = []) {
  if (price?.source !== "live" || price.currency !== "USD" || price.token_unit !== "per_million_tokens") return null;
  const rate = price.rates?.[name];
  if (seen.includes(name)) return null;
  if (rate?.status === "same_as") return priceRate(price, rate.same_as, [...seen, name]);
  return rate?.status === "known" ? amount(rate.value) : null;
}
function priceAge(price, now = Date.now()) {
  const fetched = price?.verified_at;
  const age = fetched && Number.isFinite(Date.parse(fetched))
    ? fmtUsageAge(fetched, now) : amount(price?.age_seconds) !== null
      ? `fetched ${Math.floor(Number(price.age_seconds) / 60)}m ago` : "fetch age unavailable";
  return `live price estimate; ${age}${price?.potentially_stale ? "; over 24h old" : ""}`;
}
function priceText(price) {
  const input = priceRate(price, "input"), output = priceRate(price, "output");
  if (input === null && output === null) return "price unavailable";
  return `input ${formatPrice(input)}${input === null ? "" : "/Mtok"}; output ${formatPrice(output)}${output === null ? "" : "/Mtok"}`;
}
function priceHTML(price) {
  const text = priceText(price);
  return `<div class="key-price mono">${esc(text)}</div>${text === "price unavailable" ? "" : `<div class="add-hint">${esc(priceAge(price))}</div>`}`;
}

export function keyProofStatus(seat) {
  if (seat.harness === "claude") return "";
  const proof = seat.last_proof;
  let text = "";
  if (proof?.outcome === "proven") text = "proven — a Responses turn completed";
  else if (proof?.outcome === "incompatible") text = "incompatible — this endpoint does not support Responses; this seat will not work";
  else if (proof?.outcome === "refused") {
    const reason = { invalid_key: "authentication", insufficient_quota: "quota", rate_limited: "rate limit" }[proof.error] || "access or billing";
    text = `refused — provider rejected the request (${reason}); Responses support is undetermined`;
  } else if (proof?.outcome === "inconclusive") {
    text = `inconclusive — ${proof.error === "timeout" ? "check timed out" : "no completed turn or definitive provider reply"}; Responses support is undetermined`;
  }
  return `${text ? `<div class="key-proof" role="status">${text}</div><div class="add-hint">checked ${esc(proof.checked_at)}; ${esc(proof.model)}</div>` : ""}
    ${seat.responses_verified === false && proof?.outcome !== "incompatible" && proof?.outcome !== "proven" ? `<div class="key-unproven">responses support unproven — this endpoint may not work</div>` : ""}`;
}

export function keySeatDetails(seat) {
  const unproven = (seat.responses_verified === false || seat.last_proof?.outcome === "incompatible") && seat.harness !== "claude";
  const checked = seat.last_validation;
  return `${detailGroup("key details", `<dt>provider</dt><dd>${esc(providerName(seat))}</dd><dt>model</dt><dd>${esc(seat.model)}</dd><dt>billing</dt><dd>paid per token; no app spend cap</dd><dt>use</dt><dd>opens a new terminal, never switches one</dd>
    ${keyProofStatus(seat) ? `<dt>endpoint</dt><dd>${keyProofStatus(seat)}</dd>` : ""}
    `)}<div class="detail-actions key-management"><h3>manage</h3>
    ${checked ? `<p class="key-check-status" role="status">${checked.operation_permitted ? "key check passed; account access confirmed" : "key check was not permitted; check access with your provider"}</p>` : ""}
    ${unproven ? `<div class="proof-gate"><input class="local-check" type="checkbox" id="proof-${esc(seat.id)}"><label class="proof-open" for="proof-${esc(seat.id)}">check this endpoint</label><div class="proof-choice"><p>this sends a paid request. price unavailable here; check provider pricing. this app does not cap spend.</p><div class="equal-choices"><label class="choice" for="proof-${esc(seat.id)}">not now</label><button class="choice" data-action="key-prove" data-id="${esc(seat.id)}">send paid check</button></div></div></div>` : ""}
    <div class="seat-actions"><button class="row-action" data-action="key-validate" data-id="${esc(seat.id)}">check key</button><button class="row-action destructive" data-action="key-remove" data-id="${esc(seat.id)}">remove key</button></div></div>`;
}

// A session waits on a move between a business and a personal seat (or one whose kind is
// unknown): never taken automatically, so the user answers here. "no" closes the question.
const KIND_WORD = { business: "work seat", personal: "personal seat", unknown: "plan unknown" };
export function crossingRequests(state) {
  const requests = state?.pending_crossings || [];
  if (!requests.length) return "";
  return requests.map((r) => {
    const data = `data-tool="${esc(r.tool)}" data-from="${esc(r.from)}" data-to="${esc(r.to)}"`;
    const from = esc(r.from_name || r.from), to = esc(r.to_name || r.to);
    const fromKind = KIND_WORD[r.from_kind] || KIND_WORD.unknown;
    const toKind = KIND_WORD[r.to_kind] || KIND_WORD.unknown;
    const namedKind = ["business", "personal"].includes(r.to_kind)
      && new RegExp(`\\b${r.to_kind}\\b`, "i").test(r.to_name || r.to);
    const prompt = r.reason === "switch"
      ? `you switched ${esc(r.tool || "claude")} to ${to}. move the other running session too? (${esc(fromKind)} → ${esc(toKind)})`
      : `${from} is out. continue this session on ${to}${namedKind ? "" : ` (${esc(toKind)})`}?`;
    return `<div class="issue issue--soft crossing-confirm" role="group" aria-label="seat crossing approval">${stateGlyph("warn")}<span class="issue-text">${prompt}</span><span class="crossing-acts"><button class="row-action" data-action="crossing-answer" data-scope="once" ${data}>switch now</button><button class="row-action" data-action="crossing-answer" data-scope="deny" ${data}>not now</button></span>
      <button class="pricing-link" data-action="crossing-auto" data-scope="once" ${data}>always switch automatically</button>
    </div>`;
  }).join("");
}

export function keyConfirmations(state, answering = new Set(), now = Date.now()) {
  const requests = (state?.pending_key_switches || []).filter((r) => r.status === "pending" && Date.parse(r.expires_at) > now);
  return `<div class="key-prompts" aria-live="polite">${requests.map((r) => {
    const disabled = answering.has(r.id) ? " disabled" : "";
    const provider = r.key_seat?.provider;
    const input = priceRate(r.price, "input"), output = priceRate(r.price, "output");
    const unknown = input === null && output === null;
    const seconds = Math.max(0, Math.ceil((Date.parse(r.expires_at) - now) / 1000));
    return `<section class="key-confirm" aria-label="paid key confirmation"><h1>${r.pinned ? "use a paid key in this terminal?" : "use a paid key to keep going?"}</h1>
      <div class="decision-facts"><p class="decision-seat">${esc(r.key_seat?.label)}</p><p class="k-model">${esc(r.key_seat?.model)}</p>
      ${unknown ? `<p class="key-price">${esc(KEY_PROVIDERS[provider]?.name || provider || "this provider")} doesn't publish a price here. ${KEY_PROVIDERS[provider]?.pricing ? `<button class="pricing-link" data-action="key-pricing" data-provider="${esc(provider)}">check pricing</button>` : "check with your endpoint operator."}</p>` : `<p class="key-price">input ${esc(formatPrice(input))} / output ${esc(formatPrice(output))}<br>USD per million tokens</p>`}
      <p class="k-fine">paid per token. this app does not cap spend.</p>
      ${(state?.keys || []).some((key) => key.id === r.key_seat?.id && key.harness !== "claude" && (key.responses_verified === false || key.last_proof?.outcome === "incompatible")) ? `<p class="key-unproven">endpoint unproven; requests may still bill.</p>` : ""}</div>
      <p class="expiry"><span data-expire-at="${esc(r.expires_at)}">${seconds}s</span> to decide; Esc declines</p>
      <div class="k-acts"><button class="choice" data-action="key-answer" data-id="${esc(r.id)}" data-approved="false"${disabled}>${disabled ? "answering…" : "not now"}</button><button class="choice" data-action="key-answer" data-id="${esc(r.id)}" data-approved="true"${disabled}>${disabled ? "answering…" : "use the key"}</button></div>
    </section>`;
  }).join("")}</div>`;
}

export function buildPaidKeyGate(state, flow) {
  const seat = state.keys?.find((key) => key.id === flow.id);
  const theme = state.settings?.theme === "dark" ? "dark" : "light";
  const disabled = flow.pending ? " disabled" : "";
  return `<div class="app set-app theme-${theme}"><header class="set-head"><button class="set-back" data-action="paid-key-back" aria-label="back"${disabled}>‹</button><span class="set-title">paid use is off</span></header><div class="set-body"><section class="set-sec"><h1>allow paid use for ${esc(seat?.label || flow.label)}?</h1>
    <p>this opens a paid terminal and enables automatic key fallback. real money can be spent; this app does not cap spend.</p><p class="key-price">price unavailable here. ${KEY_PROVIDERS[seat?.provider]?.pricing ? `<button class="pricing-link" data-action="key-pricing" data-provider="${esc(seat.provider)}">check provider pricing</button>` : "check with your endpoint operator."}</p><p>turning paid use off stops sessions and new requests. sent turns may still bill.</p>
    ${flow.error ? `<p role="alert">${esc(flow.error)}</p>` : ""}<div class="equal-choices"><button class="choice" data-action="paid-key-back"${disabled}>not now</button><button class="choice" data-action="paid-key-enable"${disabled}>${flow.pending ? "opening…" : "allow and open"}</button></div></section></div></div>`;
}

function isFreeModel(model) {
  return ["input", "output"].every((name) => priceRate(model.price, name) !== null && Number(priceRate(model.price, name)) === 0);
}

// Render only these results on input: the filter field itself keeps focus and its caret.
export function buildModelResults(flow) {
  const catalog = flow.catalog || {};
  const priced = catalog.sort_key === "input_usd_per_million_tokens";
  const query = (flow.modelFilter || "").toLowerCase();
  const models = [...(catalog.models || [])].sort((a,b) => {
    if (!priced) return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    const av = priceRate(a.price, "input"), bv = priceRate(b.price, "input");
    return (av === null ? Infinity : Number(av)) - (bv === null ? Infinity : Number(bv));
  });
  const visible = models.filter((model) => model.id.toLowerCase().includes(query) || (model.display_name || "").toLowerCase().includes(query));
  const context = (n) => n >= 1000000 ? `${Number((n / 1000000).toFixed(2))}M` : n >= 1000 ? `${Number((n / 1000).toFixed(1))}k` : String(n);
  const decimal = (value) => {
    const price = formatPrice(value);
    if (!price.startsWith("$") || !price.includes(".")) return `<span>${price}</span>`;
    const [whole, fraction] = price.split(".");
    return `<span class="decimal"><span>${whole}</span><span>.${fraction}</span></span>`;
  };
  return `<p class="model-count" role="status"><span class="without-free">${visible.filter((m) => !isFreeModel(m)).length}</span><span class="with-free">${visible.length}</span> matching models</p>
    <div class="model-columns"><span>model / context</span>${priced ? `<span>input / output<br>USD per million tokens</span>` : ""}</div>
    <div class="model-list${priced ? "" : " model-list--unpriced"}">${visible.map((model) => `<button class="key-model-option${isFreeModel(model) ? " is-free" : ""}" data-action="key-model" data-model="${esc(model.id)}"><span class="model-identity"><span class="model-id">${esc(model.id)}</span>${model.context_window != null ? `<span class="model-context">${esc(context(model.context_window))} context</span>` : ""}</span>${priced ? `<span class="model-rates">${isFreeModel(model) ? "free" : `${decimal(priceRate(model.price, "input"))}${decimal(priceRate(model.price, "output"))}`}</span>` : ""}</button>`).join("") || `<p class="empty">${query ? `no models match “${esc(flow.modelFilter)}”.` : "no models returned; go back to check your key and endpoint."}</p>`}
    ${visible.length && visible.every(isFreeModel) ? `<p class="only-free">only free models match; use “show” above to include them.</p>` : ""}</div>`;
}

export function buildModelPicker(flow) {
  const catalog = flow.catalog || {};
  const provider = KEY_PROVIDERS[flow.provider];
  const priced = catalog.sort_key === "input_usd_per_million_tokens";
  return `<section class="model-picker"><div class="search-region"><label class="set-label" for="key-model-filter">find your model</label><input class="add-input" id="key-model-filter" type="search" autofocus aria-label="search models" placeholder="model id or name" autocomplete="off" spellcheck="false" value="${esc(flow.modelFilter || "")}">
    ${(catalog.models || []).some(isFreeModel) ? `<label class="free-control"><input id="show-free-models" type="checkbox"><span class="without-free">free models hidden <b>show</b></span><span class="with-free">free models shown <b>hide</b></span></label>` : ""}
    <p class="support">${priced ? "sorted by input price; unknown prices last" : "this provider publishes no machine-readable prices."}</p></div><div id="key-model-results">${buildModelResults(flow)}</div>
    <footer class="model-footer"><p class="support">${catalog.source === "cache" ? "cached" : "live"} ${priced ? "price estimates" : "catalog"}; ${esc(fmtUsageAge(catalog.fetched_at))}${catalog.potentially_stale ? "; over 24h old" : ""}</p>${catalog.error ? `<p class="usage-error">refresh failed; showing the last catalog.</p>` : ""}
    ${provider?.pricing ? `<button class="pricing-link" data-action="key-pricing" data-provider="${esc(flow.provider)}">provider pricing and budget controls</button>` : `<p class="support">ask your endpoint operator about pricing.</p>`}<p class="support">this app does not cap spend.</p></footer></section>`;
}

export function keyRequest(flow) {
  return { provider: flow.provider, secret: flow.secret.trim(), allow_unverified: flow.allow_unverified === true,
    ...(KEY_PROVIDERS[flow.provider]?.regional ? { region: flow.region } : {}),
    ...(flow.provider === "openai_compatible" ? { base_url: flow.base_url.trim() } : {}) };
}

// Native echoes only our request id/action, never the secret. Polls and abandoned-flow replies
// cannot advance a later flow, even when both use the same provider.
export function reduceKeyReply(flow, res) {
  if (!flow?.pending || flow.pending !== res.key_request_id) return false;
  flow.pending = null;
  if (res.key_action === "models_list") {
    if (res.ok && Array.isArray(res.models)) { flow.catalog = res; flow.step = "models"; delete flow.modelFilter; }
    else { flow.step = "details"; flow.error = res.error || "couldn't load models — try again"; }
  } else if (res.key_action === "key_add") {
    if (res.added) { flow.step = "done"; flow.secret = ""; flow.savedSeat = res.seat; }
    else { flow.step = "review"; flow.error = res.error || "couldn't save this key — try again"; }
  }
  return true;
}

export function buildAddKey(state, flow) {
  const theme = state?.settings?.theme === "dark" ? "dark" : "light";
  const provider = KEY_PROVIDERS[flow.provider];
  const accent = TOOL_META[provider?.harness || "codex"].accent;
  let body;
  if (flow.step === "provider") {
    body = `<section class="set-sec"><span class="set-label">who's bringing a key?</span><div class="set-card">${Object.entries(KEY_PROVIDERS).map(([id, p]) =>
      `<button class="add-prov" data-action="key-provider" data-provider="${id}"><span class="add-chip"><span class="add-chip-dot"></span></span>
      <span class="add-prov-tx"><span class="add-prov-name">${p.name}</span><span class="add-prov-sub">${p.harness === "claude" ? "claude code (messages)" : "codex cli (responses)"}${p.unverified ? "; unproven" : ""}</span></span><span class="add-chev">›</span></button>`).join("")}</div>
      <div class="add-foot">the same langdock key works for both routes: openai models through codex, claude models through claude code.</div>
      <div class="add-foot">openrouter offers live model prices across providers. direct openai, anthropic and langdock catalogs don't publish prices.</div></section>`;
  } else if (flow.step === "details") {
    body = `<div class="add-provcard"><span class="add-prov-tx"><span class="add-provcard-t">new ${esc(provider.name)} key seat</span><span class="add-provcard-s">${provider.harness === "claude" ? "claude code" : "codex cli"} sessions</span></span><button class="add-change" data-action="key-back">change</button></div>
      ${provider.regional ? `<section class="set-sec"><label class="set-label" for="key-region">region</label><div class="set-card"><select class="add-input" id="key-region">${["eu", "us", "global"].map((r) => `<option value="${r}"${flow.region === r ? " selected" : ""}>${r}</option>`).join("")}</select></div></section>` : ""}
      ${flow.provider === "openai_compatible" ? `<section class="set-sec"><label class="set-label" for="key-base-url">your endpoint's base url</label><div class="set-card"><input class="add-input" id="key-base-url" type="url" placeholder="https://your-host/v1" value="${esc(flow.base_url)}"></div><div class="add-hint">must support responses; chat completions alone won't work.</div></section>` : ""}
      <section class="set-sec"><label class="set-label" for="key-label">name this seat</label><div class="set-card"><input class="add-input" id="key-label" placeholder="work, late-night" value="${esc(flow.label)}"></div></section>
      <section class="set-sec"><label class="set-label" for="key-secret">paste your api key</label><div class="set-card"><input class="add-input mono" id="key-secret" type="password" autocomplete="off" spellcheck="false" value="${esc(flow.secret)}"></div><div class="add-hint">sent only to the provider you chose; saved in your Mac's keychain.</div></section>
      ${provider.unverified ? `<section class="set-sec"><span class="set-t">this endpoint is unproven</span><div class="add-hint">we cannot promise its responses endpoint works with codex, even if it lists models. requests may still cost money.</div><label class="key-ack"><input id="key-ack" type="checkbox"${flow.allow_unverified ? " checked" : ""}> i understand it may not work, and want to try this endpoint</label></section>` : ""}
      <button class="add-cta" data-action="key-discover">pick a model</button>`;
  } else if (flow.step === "connecting") {
    body = `<div class="add-center"><div class="add-spin"></div><div class="add-h">${flow.operation === "key_add" ? "saving your key seat…" : "looking up models…"}</div><div class="add-sub">${flow.operation === "key_add" ? "tucking the key away safely 💛" : "asking only the provider you chose"}</div></div>`;
  } else if (flow.step === "models") {
    body = buildModelPicker(flow);
  } else if (flow.step === "review") {
    const model = flow.catalog?.models?.find((m) => m.id === flow.model);
    body = `<section class="set-sec"><span class="set-label">a seat for ${esc(flow.label)}</span><div class="set-card add-method"><span class="set-t">${esc(providerName(flow))}</span><div class="key-model mono">${esc(flow.model)}</div>${priceHTML(model?.price)}</div>
      <div class="add-foot">saving a key does not start a paid session. choose “use in new terminal” when you're ready.</div>
      <div class="add-foot">use your provider's budget controls for limits — this app does not cap spend.</div></section><button class="add-cta" data-action="key-save">save the key seat</button>`;
  } else {
    body = `<div class="add-center add-center--done"><div class="add-heart">💛</div><div class="add-welcome">welcome, ${esc(flow.label)}</div><div class="add-sub">your key seat's saved</div>
      ${flow.savedSeat?.last_validation?.operation_permitted === false ? `<div class="usage-error">the key check wasn't permitted. check access with your provider before using it.</div>` : ""}
      <button class="add-cta" data-action="key-cancel">back to the guest list</button></div>`;
  }
  return `<div class="app set-app add-app theme-${theme}" style="--accent:${accent}"><header class="set-head">
    <button class="set-back" data-action="key-back" title="back"${flow.pending ? " disabled" : ""}>‹</button><span class="set-title">add a key</span>
    ${flow.pending ? "" : `<button class="add-cancel" data-action="key-cancel">cancel</button>`}</header>
    ${keyConfirmations(state)}<div class="set-body${flow.step === "models" ? " picker-body" : ""}">${flow.error ? `<div class="usage-error" role="alert">${esc(flow.error)}</div>` : ""}${body}</div></div>`;
}
