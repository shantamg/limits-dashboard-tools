import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { createContext, runInContext } from "node:vm";

const app = readFileSync(new URL("../hub/static/app.js", import.meta.url), "utf8");

function providerCard(account, flatten = false) {
  const context = createContext({
    account,
    document: {
      querySelector: () => ({ addEventListener() {}, classList: { add() {} } }),
      addEventListener() {},
      createElement: () => ({
        children: [],
        append(...children) { this.children.push(...children); },
        setAttribute() {},
        classList: { add() {} },
        style: {},
      }),
    },
    fetch: () => new Promise(() => {}),
    setInterval() {},
  });
  const card = runInContext(app + "\nproviderSection(account);", context);
  const texts = node => [node.textContent || "", ...node.children.flatMap(texts)];
  return flatten ? texts(card) : card.children.map(e => e.textContent || "");
}

test("phone Usage card shows count, expiry and hint beside the windows", () => {
  const now = Math.round(Date.now() / 1000);
  const account = { provider: "codex", observed_at: now,
    weekly: { used_percent: 10, resets_at: now + 7200 },
    resets: { count: 2, expiries: [now + 3600, now + 7200], expires_unused_soon: true } };
  const line = providerCard(account).find(text => text.startsWith("2 resets available"));
  for (const expiry of account.resets.expiries) {
    assert.ok(line.includes(new Date(expiry * 1000)
      .toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })));
  }
  assert.match(line, /Expires unused soon/);
  account.resets = { count: 1, expiries: [] };
  assert.ok(providerCard(account).includes("1 reset available · Expiry not reported"));
  assert.ok(providerCard({ provider: "claude", resets: { count: 0, manual: true, expiries: [] } })
    .includes("0 resets available (manual)"));
});

test("phone Usage labels stale model readings independently from the base", () => {
  const now = Math.round(Date.now() / 1000);
  const account = { provider: "claude", observed_at: now,
    weekly: { used_percent: 10 },
    scoped: [{ name: "Fable", observed_at: now - 21600, used_percent: 15 },
      { name: "Spark", observed_at: now, used_percent: 25 }] };
  account.resets = { count: 1, expiries: [now + 3600], expires_unused_soon: true, warning_until: now - 1 };
  const texts = providerCard(account, true);
  assert.equal(texts.filter(text => text === "Stale model reading").length, 1);
  assert.ok(!texts.some(text => text.includes("Expires unused soon")));
});

test("login alerts follow configured machines including missing reports", () => {
  const context = createContext({
    document: {
      querySelector: () => ({ addEventListener() {}, classList: { add() {} } }),
      addEventListener() {},
      createElement: () => ({}),
    },
    fetch: () => new Promise(() => {}),
    setInterval() {},
  });
  const alerts = runInContext(app + "\nloginAlerts", context);
  const machines = ["node-a", "node-b"].map(name => ({
    name, last_seen: Date.now() / 1000, login_health: { claude: "signed-out", codex: "healthy" },
  }));
  assert.equal(alerts({ machines }).length, 0);
  const messages = alerts({ machines, health_machines: ["node-b", "node-c"] });
  assert.equal(messages.length, 2);
  assert.match(messages[0].textContent, /node-b.*Signed out/);
  assert.match(messages[1].textContent, /node-c.*unavailable/);
});
