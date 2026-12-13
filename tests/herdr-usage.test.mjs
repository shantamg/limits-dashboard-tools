import assert from "node:assert/strict";
import test from "node:test";
import { accountRow, organizations } from "../herdr/ai-usage/usage.js";

const now = 100000;
const account = { account: "Example", provider: "example", observed_at: now, machine: "example-mac" };

test("unobserved accounts have no usage or credits", () => {
  const row = accountRow({ ...account, observed_at: null, credits: 15 }, now);
  assert.deepEqual(row.windows, []);
  assert.equal(row.credits, null);
  assert.equal(row.meta, "No reading yet");
});

test("missing windows, reported zero, and expired readings stay distinct", () => {
  const row = accountRow({ ...account, credits: 0, weekly: { used_percent: 0 },
    scoped: [{ name: "Custom", used_percent: 92, resets_at: now }] }, now);
  assert.deepEqual(row.windows.map(w => w.name), ["Weekly", "Custom weekly"]);
  assert.deepEqual(row.windows[0], { name: "Weekly", percent: 0, note: "Reset time unknown" });
  assert.equal(row.windows[1].percent, 0);
  assert.match(row.windows[1].note, /no newer reading yet/);
  assert.equal(row.credits, 0);
});

test("model-only accounts keep the hub's bucket order and reset countdown", () => {
  const scoped = ["Z", "A"].map(name => ({ name, used_percent: 41.7, resets_at: now + 7200 }));
  const row = accountRow({ ...account, scoped }, now);
  assert.deepEqual(row.windows.map(w => w.name), ["Z weekly", "A weekly"]);
  assert.equal(row.windows[0].percent, 42);
  assert.match(row.windows[0].note, /Resets in 2h 0m/);
});

test("reading age is measured from observation time", () => {
  const a = { ...account, received_at: now, observed_at: now - 21600, source: "usage-cache" };
  assert.equal(accountRow(a, now).stale, false);
  const row = accountRow(a, now + 1);
  assert.equal(row.stale, true);
  assert.match(row.meta, /cached \/usage/);
});

test("organization and provider order follow first appearance", () => {
  const a = { account: "Z", provider: "one" };
  const b = { account: "A", provider: "two" };
  const c = { account: "Z", provider: "three" };
  assert.deepEqual(organizations([a, b, c]), [["Z", [a, c]], ["A", [b]]]);
});

test("a reported zero keeps the five-hour window visible", () => {
  const row = accountRow({ ...account, five_hour: { used_percent: 0 } }, now);
  assert.deepEqual(row.windows[0], { name: "5-hour", percent: 0, note: "Reset time unknown" });
});

test("shows reset availability even without usage and labels partial details", () => {
  const a = { ...account, observed_at: null,
    resets: { count: 2, manual: true, expiries: [now + 3600] } };
  assert.deepEqual(accountRow(a, now).resets.map(line => line.replace(/^Expires .+$/, "Expires")),
    ["2 resets available (manual)", "Expires", "1 without expiry"]);
  a.resets = { count: 1, expiries: [now + 60], expires_unused_soon: true };
  assert.ok(accountRow(a, now).resets.includes("Expires unused soon"));
  assert.ok(!accountRow(a, now + 61).resets.includes("Expires unused soon"));
  a.resets = { count: 3, expiries: [now + 3600, now + 7200] };
  const clock = ts => new Date(ts * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  const label = accountRow(a, now).resets.join(" · ");
  assert.ok(label.includes(clock(now + 3600)));
  assert.ok(label.includes(clock(now + 7200)));
  assert.match(label, /1 expiry date not reported/);
  assert.deepEqual(accountRow(account, now).resets, []);
});

test("Herdr marks a six-hour-old Fable scope stale alongside a fresh base meter", () => {
  const a = { ...account, weekly: { used_percent: 20 },
    scoped: [{ name: "Fable", observed_at: now - 21600, used_percent: 15 },
      { name: "Spark", observed_at: now - 1800, used_percent: 25 }] };
  a.resets = { count: 1, expiries: [now + 3600], expires_unused_soon: true, warning_until: now - 1 };
  const row = accountRow(a, now);
  assert.ok(!row.resets.includes("Expires unused soon"));
  assert.match(row.windows[1].note, /Stale model reading/);
  assert.doesNotMatch(row.windows[0].note, /Stale model reading/);
  assert.doesNotMatch(row.windows[2].note, /Stale model reading/);
});
