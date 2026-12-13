'use strict';
// Limits dashboard client: fetch /api/status every 60 s, render one card per organization.

const REFRESH_MS = 60_000;
const PROVIDERS = { claude: 'Claude', codex: 'Codex', antigravity: 'Antigravity' };
let last = null;
let serverSkew = 0; // server clock minus local clock, seconds

const $ = (sel) => document.querySelector(sel);
const nowS = () => Date.now() / 1000 + serverSkew;

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function ago(ts) {
  if (!ts) return 'never';
  const s = Math.max(0, nowS() - ts);
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min ago`;
  const d = Math.floor(s / 86400);
  return `${d} day${d === 1 ? '' : 's'} ago`;
}

function until(ts) {
  const s = Math.max(0, ts - nowS());
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${Math.max(1, m)}m`;
}

function clock(ts) {
  const date = new Date(ts * 1000);
  const today = new Date();
  const sameDay = date.toDateString() === today.toDateString();
  const time = date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  if (sameDay) return time;
  const days = (date - today) / 86400000;
  const day = days < 6.5
    ? date.toLocaleDateString([], { weekday: 'short' })
    : date.toLocaleDateString([], { month: 'short', day: 'numeric' });
  return `${day} ${time}`;
}

function level(p) { return p >= 90 ? 'lvl-bad' : p >= 70 ? 'lvl-warn' : 'lvl-ok'; }

function windowBlock(name, w, scoped = false) {
  const box = el('div', 'win');
  const top = el('div', 'win-top');
  top.append(el('span', 'win-name', name));
  if (!w) {
    box.classList.add('na');
    top.append(el('span', 'na-text', 'not reported'));
    box.append(top);
    return box;
  }
  let pct = w.used_percent;
  let note = null;
  const passed = w.resets_at && w.resets_at <= nowS();
  if (passed) {
    pct = 0;
    note = `Reset at ${clock(w.resets_at)}; no newer reading yet`;
  }
  box.classList.add(level(pct));
  top.append(el('span', 'pct', `${Math.round(pct)}%`));
  const bar = el('div', 'bar');
  bar.setAttribute('role', 'progressbar');
  bar.setAttribute('aria-label', `${name} used`);
  bar.setAttribute('aria-valuemin', '0');
  bar.setAttribute('aria-valuemax', '100');
  bar.setAttribute('aria-valuenow', String(Math.round(pct)));
  const fill = el('div', 'fill');
  fill.style.width = `${Math.min(100, Math.max(0, pct))}%`;
  bar.append(fill);
  box.append(top, bar);
  if (note) box.append(el('div', 'note', note));
  else if (w.resets_at) box.append(el('div', 'reset', `Resets in ${until(w.resets_at)} · ${clock(w.resets_at)}`));
  else box.append(el('div', 'reset', 'Reset time unknown'));
  if (scoped && (!Number.isFinite(w.observed_at) || nowS() - w.observed_at > 1800)) {
    box.append(el('div', 'note', 'Stale model reading'));
  }
  return box;
}

function resetLine(resets) {
  const { count, expiries } = resets;
  let text = `${count} reset${count === 1 ? '' : 's'} available`;
  if (resets.manual) text += ' (manual)';
  if (resets.stale) text += ' · stale';
  if (expiries.length) text += ' · Expires ' + expiries.map(clock).join(', ');
  const undated = count - expiries.length;
  if (undated) {
    text += resets.manual ? ` · ${undated} without expiry`
      : expiries.length ? ` · ${undated} expiry date${undated === 1 ? "" : "s"} not reported` : ' · Expiry not reported';
  }
  if (resets.expires_unused_soon && expiries[0] > nowS() &&
      (resets.warning_until ?? expiries[0]) >= nowS()) text += ' · Expires unused soon';
  return el('div', 'note', text);
}

function providerSection(a) {
  const c = el('section', 'provider-section');
  const head = el('div', 'card-head');
  const prov = PROVIDERS[a.provider] || a.provider;
  head.append(el('h3', `prov ${PROVIDERS[a.provider] ? a.provider : 'other'}`, prov));
  if (a.plan) head.append(el('span', 'plan', a.plan.charAt(0).toUpperCase() + a.plan.slice(1)));
  c.append(head);
  if (!a.observed_at) {
    c.append(el('p', 'empty', 'No reading yet. Numbers appear after this account is used on a machine with a collector.'));
    if (a.resets) c.append(resetLine(a.resets));
    return c;
  }
  const hasFiveHour = Number.isFinite(a.five_hour?.used_percent);
  if (hasFiveHour) c.append(windowBlock('5-hour', a.five_hour));
  if (!a.scoped?.length || hasFiveHour || a.weekly) c.append(windowBlock('Weekly', a.weekly));
  for (const m of a.scoped || []) c.append(windowBlock(`${m.name} weekly`, m, true));
  if (a.resets) c.append(resetLine(a.resets));
  if (a.credits != null) {
    const cr = el('div', 'credits');
    cr.append(el('span', null, 'Credits'));
    cr.append(el('b', null, Math.round(a.credits).toLocaleString()));
    c.append(cr);
  }
  const stale = nowS() - a.observed_at > 6 * 3600;
  const via = a.source === 'usage-cache' ? ' (cached /usage)' : a.source === 'usage-api' ? ' (server)' : '';
  c.append(el('div', stale ? 'meta stale' : 'meta', `As of ${ago(a.observed_at)} · ${a.machine}${via}`));
  return c;
}

function organizationCards(accounts) {
  const cards = new Map();
  for (const account of accounts) {
    if (!cards.has(account.account)) {
      const card = el('article', 'card');
      card.append(el('h2', 'acct', account.account));
      cards.set(account.account, card);
    }
    cards.get(account.account).append(providerSection(account));
  }
  return cards.values();
}

function loginAlerts(last) {
  const alerts = [];
  for (const machine of last.health_machines || []) {
    const bot = last.machines.find(m => m.name === machine);
    if (!bot?.login_health || nowS() - bot.last_seen > 300) {
      alerts.push(el('p', 'error', machine + ' · Login health unavailable.'));
      continue;
    }
    for (const [provider, state] of Object.entries(bot.login_health)) {
      if (state === 'healthy') continue;
      const detail = state === 'worker-stale' ? 'Worker login copy is stale.'
        : state === 'signed-out' ? 'Signed out.' : 'Usage check unavailable.';
      alerts.push(el('p', 'error', [machine, PROVIDERS[provider], detail].join(' · ')));
    }
  }
  return alerts;
}

function render() {
  if (!last) return;
  $('#login-health').replaceChildren(...loginAlerts(last));
  const cards = $('#cards');
  cards.replaceChildren(...(last.accounts.length
    ? organizationCards(last.accounts)
    : [el('p', 'empty', 'No accounts reported yet.')]));
  const list = $('#machines');
  list.replaceChildren(...last.machines.map((m) => {
    const li = el('li');
    const age = nowS() - (m.last_seen || 0);
    li.append(el('span', `dot ${age > 900 ? 'dead' : age > 180 ? 'late' : ''}`));
    li.append(el('span', 'mname', m.name));
    li.append(el('span', 'mtime', ago(m.last_seen)));
    return li;
  }));
  $('#updated').textContent = `Updated ${new Date(last.fetched).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}`;
}

async function load() {
  const btn = $('#refresh');
  btn.classList.add('spin');
  try {
    const res = await fetch('api/status', { cache: 'no-store', credentials: 'same-origin' });
    if (!res.ok) throw new Error(res.status === 403 ? 'Not allowed from this device.' : `Hub error ${res.status}`);
    const data = await res.json();
    serverSkew = data.now - Date.now() / 1000;
    last = { ...data, fetched: Date.now() };
    render();
  } catch (err) {
    if (!last) $('#cards').replaceChildren(el('div', 'error', `Could not load: ${err.message}`));
    $('#updated').textContent = `Offline · ${err.message}`;
  } finally {
    btn.classList.remove('spin');
  }
}

$('#refresh').addEventListener('click', load);
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
setInterval(load, REFRESH_MS);
setInterval(render, 20_000); // keep countdowns and "ago" fresh between fetches
load();
