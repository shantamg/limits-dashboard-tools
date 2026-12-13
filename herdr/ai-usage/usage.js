// Times are Unix seconds. Use the hub's clock for reset and age decisions.
function duration(seconds) {
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return Math.max(1, minutes) + "m";
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return hours + "h " + minutes % 60 + "m";
  return Math.floor(hours / 24) + "d " + hours % 24 + "h";
}

function clock(ts) {
  const d = new Date(ts * 1000);
  const pad = n => String(n).padStart(2, "0");
  return (d.getMonth() + 1) + "/" + d.getDate() + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
}

function usageWindow(name, reading, now) {
  if (!Number.isFinite(reading?.used_percent)) return { name, percent: null, note: "Not reported" };
  const reset = reading.resets_at;
  if (!reset) return { name, percent: Math.round(reading.used_percent), note: "Reset time unknown" };
  const passed = reset <= now;
  return {
    name, percent: passed ? 0 : Math.round(reading.used_percent),
    note: passed ? "Reset at " + clock(reset) + " · no newer reading yet"
                 : "Resets in " + duration(reset - now) + " · " + clock(reset),
  };
}

export function organizations(accounts) {
  const groups = new Map();
  for (const account of accounts) {
    if (!groups.has(account.account)) groups.set(account.account, []);
    groups.get(account.account).push(account);
  }
  return Array.from(groups);
}

function resetLines(resets, now) {
  if (!resets) return [];
  const { count, expiries } = resets;
  let label = count + (count === 1 ? " reset available" : " resets available");
  if (resets.manual) label += " (manual)";
  if (resets.stale) label += " · stale";
  const lines = [label, ...expiries.map(expiry => "Expires " + clock(expiry))];
  const undated = count - expiries.length;
  if (undated) {
    lines.push(resets.manual ? `${undated} without expiry`
      : expiries.length ? `${undated} expiry date${undated === 1 ? "" : "s"} not reported` : "Expiry not reported");
  }
  if (resets.expires_unused_soon && expiries[0] > now &&
      (resets.warning_until ?? expiries[0]) >= now) lines.push("Expires unused soon");
  return lines;
}

export function accountRow(a, now) {
  const row = {
    plan: a.plan, windows: [], credits: null, resets: resetLines(a.resets, now), meta: "No reading yet", stale: false,
  };
  if (!a.observed_at) return row;
  const scoped = a.scoped ?? [];
  const hasFiveHour = Number.isFinite(a.five_hour?.used_percent);
  if (hasFiveHour) row.windows.push(usageWindow("5-hour", a.five_hour, now));
  if (!scoped.length || hasFiveHour || a.weekly) {
    row.windows.push(usageWindow("Weekly", a.weekly, now));
  }
  for (const m of scoped) {
    const window = usageWindow(m.name + " weekly", m, now);
    if (!Number.isFinite(m.observed_at) || now - m.observed_at > 1800) {
      window.note += " · Stale model reading";
    }
    row.windows.push(window);
  }
  row.credits = Number.isFinite(a.credits) ? Math.round(a.credits) : null;
  const age = now - a.observed_at;
  row.stale = age > 6 * 3600;
  const source = a.source === "usage-api" ? " (server)" : a.source === "usage-cache" ? " (cached /usage)" : "";
  row.meta = "As of " + (age < 60 ? "just now" : duration(age) + " ago") + (a.machine ? " · " + a.machine : "") + source;
  if (row.stale) row.meta += " · stale";
  return row;
}
