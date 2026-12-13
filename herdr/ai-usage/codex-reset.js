// "Open reset menu": a Codex session signed in to one account, showing /usage.
// Nothing here redeems or buys. The mod pastes "/usage", once, into the session
// this click opened, while it is new, idle and at an empty prompt, and leaves
// Enter to the owner. Every choice after that is his.

export const SESSION_LABEL = "ai-usage.codex";
export const OPEN_LABEL = "ai-usage.open";
export const SETTINGS_HINT = "No Redeem reset in /usage? Use Settings > Usage & billing in the ChatGPT desktop app, " +
  "or Usage settings on the web.";

// As ai-accounts: profiles/<label lowercased>.json, and the variables it clears for Codex.
const PROFILE_LABEL = /^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$/;
const AUTH_OVERRIDES = ["OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"];
// Codex 0.176's composer in a new session. Any other text may be the owner's draft.
const FRESH_PROMPT = "› Ask Codex to do anything";

// A stale count may already be spent elsewhere, so it gets no button.
export function hasBankedReset(account) {
  return account.provider === "codex" && Number.isInteger(account.resets?.count) && account.resets.count > 0 &&
    !account.resets.stale;
}

export function profileKey(label) {
  return typeof label === "string" && PROFILE_LABEL.test(label) ? label.toLowerCase() : null;
}

export function openHint(label) {
  return `Open a Codex session for ${label} and type /usage.`;
}

// The account's own Codex home, named explicitly by its ai-accounts profile.
// A profile without one means the CLI default ~/.codex, which nothing here can
// tie to an account, so it gets no session.
export function codexHome(profileText, label) {
  let profile;
  try { profile = JSON.parse(profileText); } catch { return null; }
  const key = profileKey(label);
  if (!key || typeof profile?.label !== "string" || profileKey(profile.label) !== key) return null;
  const home = profile.codex;
  if (typeof home !== "string" || !home.startsWith("/") || home.length < 2 || home.endsWith("/")) return null;
  if (home.split("/").slice(1).some(part => part === "" || part === "." || part === "..")) return null;
  return home;
}

// A tag for one click, so the mod types only into the tab that click opened.
export function openNonce(random = Math.random) {
  return Array.from({ length: 4 }, () => Math.floor(random() * 0x10000).toString(16).padStart(4, "0")).join("");
}

// The tab's command. It tags its own terminal, so the mod can find it, then runs
// the real Codex CLI on that home as `ai-accounts run` would. The PATH wrapper is
// skipped on purpose: in a Herdr terminal it rebinds the account by folder.
export function sessionArgv(userHome, key, home, nonce) {
  const script = [
    `h="$1"; [ -x "$h" ] || h=$(command -v hc)`,
    `"$h" label "$HC_TERMINAL_ID" "${SESSION_LABEL}=$2" "${OPEN_LABEL}=$4" >/dev/null 2>&1 ||`,
    `  echo "Herdr could not tag this session. Type /usage yourself." >&2`,
    `for c in "$HOME/.local/share/herdr-tools/bin/codex" /opt/homebrew/bin/codex /usr/local/bin/codex /usr/bin/codex; do`,
    `  [ -x "$c" ] && break`,
    `done`,
    `[ -x "$c" ] || { echo "Codex CLI is missing." >&2; exit 127; }`,
    `exec /usr/bin/env ${AUTH_OVERRIDES.map(name => "-u " + name).join(" ")} CODEX_HOME="$3" "$c" ` +
      `-c 'cli_auth_credentials_store="file"'`,
  ].join("\n");
  return ["/bin/sh", "-c", script, "sh", userHome + "/.local/bin/hc", key, home, nonce];
}

// True only for an empty composer with nothing over it: the screen's one prompt
// line is the new-session placeholder, right above Codex's own two footer lines.
// A typed draft, a sent message, a dialog or a menu all fail it. A local /usage
// leaves no trace here, so typing it once per click is main.js's job.
export function freshPrompt(screen) {
  const lines = String(screen ?? "").replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "").replace(/\r/g, "")
    .split("\n").map(line => line.trim()).filter(Boolean);
  if (lines.length < 3 || lines.filter(line => line.startsWith("›")).length !== 1) return false;
  return lines[lines.length - 3] === FRESH_PROMPT &&
    lines[lines.length - 1].startsWith("← for agents · ? for shortcuts");
}

// The mod may paste into a session only when this click opened it (the nonce),
// it has never worked (turn 0), it is idle, and the owner is not in it.
export function mayType(terminal, nonce, focusedTerminal) {
  return terminal?.labels?.[OPEN_LABEL] === nonce && terminal.state !== "finished" &&
    terminal.status === "idle" && terminal.turn === 0 && terminal.address !== focusedTerminal;
}

// The paste, in one step: still this click's unused tab and in the background,
// then focused, then focused exactly on that tab, and only then "/usage" (no
// Enter). Herdr pastes into whatever pane has focus, so a focus that did not
// take pastes nothing. `herdr` carries Herdr's terminals, focused and run, and
// the popup's clipboard: read, write, and restore after a moment.
export function pasteUsage(herdr, address, nonce) {
  const tab = () => herdr.terminals().find(t => t.address === address);
  if (!mayType(tab(), nonce, herdr.focused()?.agent)) return false;
  herdr.run("pane.focus", { terminal: address });
  if (herdr.focused()?.agent !== address || tab()?.labels?.[OPEN_LABEL] !== nonce) return false;
  const old = herdr.readClipboard();
  herdr.writeClipboard("/usage");
  herdr.run("terminal.paste", {});
  if (old !== undefined) herdr.restoreClipboard(old);
  return true;
}

// Live terminals the mod tagged for this account.
export function taggedSessions(terminals, key) {
  return terminals.filter(t => t.labels?.[SESSION_LABEL] === key && t.state !== "finished");
}
