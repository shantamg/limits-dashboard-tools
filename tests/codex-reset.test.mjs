import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { codexHome, freshPrompt, hasBankedReset, mayType, openHint, openNonce, pasteUsage, profileKey, sessionArgv,
  taggedSessions }
  from "../herdr/ai-usage/codex-reset.js";

const profile = fields => JSON.stringify({ label: "Lab", claude: null, codex: "/demo/.config/ai-accounts/accounts/lab/codex", ...fields });

test("only a Codex row with a banked reset gets the button", () => {
  assert.equal(hasBankedReset({ provider: "codex", resets: { count: 1 } }), true);
  assert.equal(hasBankedReset({ provider: "codex", resets: { count: 0 } }), false);
  // A stale count may already be spent elsewhere.
  assert.equal(hasBankedReset({ provider: "codex", resets: { count: 1, stale: true } }), false);
  assert.equal(hasBankedReset({ provider: "codex", resets: null }), false);
  assert.equal(hasBankedReset({ provider: "claude", resets: { count: 2, manual: true } }), false);
});

test("a label opens a session only through an explicit ai-accounts Codex home", () => {
  assert.equal(profileKey("Team-Personal-Claude"), "team-personal-claude");
  assert.equal(profileKey("Two Words"), null);
  assert.equal(profileKey("../lab"), null);
  assert.equal(codexHome(profile({}), "Lab"), "/demo/.config/ai-accounts/accounts/lab/codex");
  // Personal: codex null means the CLI default ~/.codex, which is not verified as any account.
  assert.equal(codexHome(JSON.stringify({ label: "Personal", claude: null, codex: null }), "Personal"), null);
  assert.equal(codexHome(profile({ label: "Team" }), "Lab"), null);
  for (const codex of ["relative/codex", "/a/../b", "/a//b", "/a/./b", "/a/b/", "/", "default", 7]) {
    assert.equal(codexHome(profile({ codex }), "Lab"), null, String(codex));
  }
  assert.equal(codexHome("{not json", "Lab"), null);
  assert.equal(openHint("Personal"), "Open a Codex session for Personal and type /usage.");
});

// The real tab command, run by /bin/sh in a throwaway HOME with a stub hc and a
// stub Codex that record what they were given. No account is touched.
test("the tab tags itself and starts Codex on exactly that account's home", () => {
  const root = mkdtempSync(join(tmpdir(), "codex-reset-"));
  const home = join(root, "home");
  const record = join(root, "record");
  mkdirSync(join(home, ".local/bin"), { recursive: true });
  mkdirSync(join(home, ".local/share/herdr-tools/bin"), { recursive: true });
  const stub = (path, body) => { writeFileSync(path, "#!/bin/sh\n" + body); chmodSync(path, 0o755); };
  stub(join(home, ".local/bin/hc"), `printf 'hc %s|' "$@" >> "${record}"\n`);
  stub(join(home, ".local/share/herdr-tools/bin/codex"),
    `printf 'CODEX_HOME=%s|KEY=%s|BASE=%s|' "$CODEX_HOME" "\${OPENAI_API_KEY-unset}" "\${OPENAI_BASE_URL-unset}" >> "${record}"\n` +
    `printf 'arg %s|' "$@" >> "${record}"\n`);
  const target = "/demo/.config/ai-accounts/accounts/lab/codex";
  const [shell, ...args] = sessionArgv(home, "lab", target, "0123abcd0123abcd");
  execFileSync(shell, args, { env: { HOME: home, PATH: "/usr/bin:/bin", HC_TERMINAL_ID: "t9",
    CODEX_HOME: "/wrong/home", OPENAI_API_KEY: "sk-wrong", OPENAI_BASE_URL: "http://wrong" } });
  assert.equal(readFileSync(record, "utf8"),
    "hc label|hc t9|hc ai-usage.codex=lab|hc ai-usage.open=0123abcd0123abcd|" +
    `CODEX_HOME=${target}|KEY=unset|BASE=unset|arg -c|arg cli_auth_credentials_store="file"|`);
});

// Minimal synthetic composer states.
const fresh = "Demo\n› Ask Codex to do anything\n  model\n  ← for agents · ? for shortcuts";
const draft = fresh.replace("Ask Codex to do anything", "draft");
const afterUsage = "Sample notice\n" + fresh;

test("/usage is pasted only into an empty composer with no dialog over it", () => {
  assert.equal(freshPrompt(fresh), true);
  assert.equal(freshPrompt("\x1b[2m" + fresh + "\x1b[0m"), true);
  assert.equal(freshPrompt(draft), false);
  // A local /usage leaves no trace on screen; sending once is the click's job (see main.js).
  assert.equal(freshPrompt(afterUsage), true);
  assert.equal(freshPrompt(fresh.replace("Ask Codex to do anything", "Ask Codex to do anything please")), false);
  assert.equal(freshPrompt(fresh.replace("Ask Codex to do anything", "Ask a follow-up question")), false);
  // A dialog or menu below the composer: the footer is not Codex's own.
  assert.equal(freshPrompt(fresh.replace(/  ← for agents.*$/, "  Usage\n  › Redeem reset\n  Close\n" +
    "  Press enter to confirm or esc to go back")), false);
  assert.equal(freshPrompt(fresh + "\n  Press enter to confirm or esc to go back"), false);
  // A second prompt line anywhere, such as a sent message in the history.
  assert.equal(freshPrompt("› hello\n" + fresh), false);
  assert.equal(freshPrompt(""), false);
  assert.equal(freshPrompt(null), false);
});

test("the mod pastes only into the tab this click opened, unused and in the background", () => {
  const session = { address: "t5", state: "live", status: "idle", turn: 0, labels: { "ai-usage.open": "n1" } };
  assert.equal(mayType(session, "n1", "t2"), true);
  assert.equal(mayType(session, "n1", null), true);
  assert.equal(mayType(session, "n2", "t2"), false, "another click's tab");
  assert.equal(mayType({ ...session, labels: { "ai-usage.codex": "lab" } }, "n1", "t2"), false, "account tag only");
  assert.equal(mayType(session, "n1", "t5"), false, "the owner is in it");
  assert.equal(mayType({ ...session, turn: 1 }, "n1", "t2"), false, "it has worked");
  assert.equal(mayType({ ...session, status: "working" }, "n1", "t2"), false);
  assert.equal(mayType({ ...session, status: "blocked" }, "n1", "t2"), false);
  assert.equal(mayType({ ...session, state: "finished" }, "n1", "t2"), false);
  assert.equal(mayType(undefined, "n1", "t2"), false);
});

test("each click gets its own tag", () => {
  let n = 0;
  assert.equal(openNonce(() => (n++ % 4) / 4), "000040008000c000");
  assert.match(openNonce(), /^[0-9a-f]{16}$/);
  assert.notEqual(openNonce(), openNonce());
});

test("a session counts as the mod's only when it carries the account's tag", () => {
  const terminals = [
    { address: "t1", state: "live", labels: { "ai-usage.codex": "team" } },
    { address: "t2", state: "finished", labels: { "ai-usage.codex": "lab" } },
    { address: "t3", state: "live", labels: {} },
    { address: "t4", state: "live", labels: { "ai-usage.codex": "lab" } },
  ];
  assert.deepEqual(taggedSessions(terminals, "lab").map(t => t.address), ["t4"]);
  assert.deepEqual(taggedSessions(terminals, "personal"), []);
});

// A stand-in for Herdr: one tab this click opened, and where focus lands.
function fakeHerdr({ tab = {}, focusTakes = true, focusedAt = "t2" } = {}) {
  const calls = [];
  let focusedNow = focusedAt, clipboard = "his text";
  const terminal = { address: "t5", state: "live", status: "idle", turn: 0, labels: { "ai-usage.open": "n1" }, ...tab };
  return {
    calls, clipboard: () => clipboard,
    terminals: () => [terminal],
    focused: () => ({ agent: focusedNow }),
    run: (command, args) => {
      calls.push(command);
      if (command === "pane.focus" && focusTakes) focusedNow = args.terminal;
    },
    readClipboard: () => clipboard,
    writeClipboard: text => { calls.push("write " + text); clipboard = text; },
    restoreClipboard: old => { calls.push("restore " + old); clipboard = old; },
  };
}

test("the paste goes in only after focus is on this click's tab", () => {
  const herdr = fakeHerdr();
  assert.equal(pasteUsage(herdr, "t5", "n1"), true);
  assert.deepEqual(herdr.calls, ["pane.focus", "write /usage", "terminal.paste", "restore his text"]);
  assert.equal(herdr.clipboard(), "his text");
});

test("a focus that does not take pastes nothing", () => {
  const herdr = fakeHerdr({ focusTakes: false });
  assert.equal(pasteUsage(herdr, "t5", "n1"), false);
  assert.deepEqual(herdr.calls, ["pane.focus"]);
  assert.equal(herdr.clipboard(), "his text");
});

test("nothing is focused or pasted unless the tab is still this click's, idle and unused", () => {
  for (const [why, options] of [
    ["he is already in it", { focusedAt: "t5" }],
    ["another click's tab", { tab: { labels: { "ai-usage.open": "n2" } } }],
    ["it has worked", { tab: { turn: 1 } }],
    ["it is busy", { tab: { status: "working" } }],
    ["it is blocked", { tab: { status: "blocked" } }],
    ["it ended", { tab: { state: "finished" } }],
  ]) {
    const herdr = fakeHerdr(options);
    assert.equal(pasteUsage(herdr, "t5", "n1"), false, why);
    assert.deepEqual(herdr.calls, [], why);
  }
});
