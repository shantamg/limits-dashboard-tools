import { View, div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import * as fs from "fs/promises";
import { checking, closeOverlay, exec, focused, hc, home as userHome, props, run, terminals, theme, window } from "herdr";
import { accountRow, organizations } from "./usage.js";
import { OPEN_LABEL, SETTINGS_HINT, codexHome, freshPrompt, hasBankedReset, mayType, openHint, openNonce, pasteUsage,
  profileKey, sessionArgv, taggedSessions } from "./codex-reset.js";

import { STATUS } from "./settings.js";


function meter(w, t) {
  const label = h_flex().items_center().gap(8)
    .child(div().flex_1().font_medium().child(w.name));
  if (w.percent === null) return label.child(div().text_color(t.muted).child(w.note));

  const color = w.percent >= 90 ? t.ansi1 : w.percent >= 70 ? t.ansi3 : t.ansi2;
  const fill = Math.max(0, Math.min(100, w.percent));
  return v_flex().gap(3)
    .child(label.child(div().font_semibold().text_size(18).child(w.percent + "%")))
    .child(h_flex().h(7).rounded(4).overflow_hidden().bg(t.border)
      .child(div().w(0).h_full().flex_grow(fill).rounded(4).bg(color))
      .child(div().w(0).flex_grow(100 - fill)))
    .child(div().text_size(11).text_color(t.muted).child(w.note));
}

function resetButton(view, account, t) {
  const notice = view.notice?.label === account.account ? view.notice.text : null;
  const box = v_flex().gap(4).child(h_flex().child(
    div().id("reset-" + account.account).cursor_pointer().rounded(5).px(8).py(3).bg(t.raised)
      .on_click((_event, cx) => view.openReset(account, cx)).child("Open reset menu")));
  return notice ? box.child(div().text_size(11).text_color(t.muted).child(notice)) : box;
}

function providerSection(view, account, now, t) {
  const row = accountRow(account, now);
  const head = h_flex().items_center().gap(8);
  head.child(div().flex_1().font_semibold().child(account.provider.charAt(0).toUpperCase() + account.provider.slice(1)));
  if (row.plan) head.child(div().rounded(8).px(7).py(2).bg(t.popover).text_color(t.muted).child(row.plan));
  const box = v_flex().flex_none().border_t_1().border_color(t.border).pt(8).gap(6).child(head)
    .children(row.windows.map(w => meter(w, t)));
  for (const line of row.resets) box.child(div().text_color(t.muted).child(line));
  if (hasBankedReset(account)) box.child(resetButton(view, account, t));
  if (row.credits !== null) box.child(h_flex().pt(5).border_t_1().border_color(t.border)
    .child(div().flex_1().text_color(t.muted).child("Credits"))
    .child(div().font_semibold().child(String(row.credits).replace(/\B(?=(\d{3})+(?!\d))/g, ","))));
  return box.child(div().text_size(11).text_color(row.stale ? t.ansi3 : t.muted).child(row.meta));
}

export default class Usage extends View {
  init(_props, cx) {
    this.columns = 2;
    this.data = null;
    this.loading = false;
    this.error = "";
    if (checking()) return;
    this.refresh(cx);
    cx.timer.every(60000, cx => { if (window()?.visible) this.refresh(cx); });
  }

  refresh(cx) {
    if (this.loading) return;
    this.loading = true;
    this.error = "";
    cx.notify();
    cx.spawn(async cx => {
      try {
        if (!STATUS.startsWith("https://")) throw new Error("Dashboard unavailable · configure settings.js");
        const r = await exec("/usr/bin/curl", ["-q", "--noproxy", "*", "--fail", "--silent",
          "--max-time", "15", STATUS], { on: null });
        if (r.code !== 0) throw new Error("Dashboard unavailable · check Tailscale access");
        const data = JSON.parse(r.stdout);
        if (!Number.isFinite(data.now) || !Array.isArray(data.accounts)) throw new Error("Unexpected dashboard response");
        this.data = data;
        this.fetched = Date.now();
      } catch (e) {
        this.error = e.message?.startsWith("Dashboard unavailable") ? e.message : "Could not read dashboard response";
      } finally {
        this.loading = false;
        cx.notify();
      }
    });
  }

  // Opens a Codex session on this account's own home and pastes /usage once.
  // Redeeming stays with the owner: the only text pasted is "/usage", and he presses Enter.
  openReset(account, cx) {
    if (this.opening) return;
    const label = account.account;
    const say = text => { this.notice = { label, text }; cx.notify(); };
    const key = profileKey(label);
    this.opening = true;
    cx.spawn(async cx => {
      try {
        const sleep = ms => new Promise(go => cx.timer.after(ms, go));
        const text = key && await fs.readFile(`${userHome()}/.config/ai-accounts/profiles/${key}.json`, "utf8")
          .catch(() => null);
        const home = text ? codexHome(text, label) : null;
        if (!home) return say(openHint(label));
        const open = taggedSessions(terminals(), key)[0];
        if (open) {
          run("agent.focus", { terminal: open.address });
          return say(`Codex for ${label} is already open. Type /usage there. ${SETTINGS_HINT}`);
        }
        // In the background, so nobody types into it before /usage goes in.
        const nonce = openNonce();
        const space = focused()?.space;
        run("tab.new", { name: "Codex reset · " + label, ...(space ? { space } : {}), folder: home,
          argv: sessionArgv(userHome(), key, home, nonce), focus: false });
        say(`Opening Codex for ${label}…`);
        let session = null;
        for (let i = 0; i < 30; i++) {
          await sleep(1000);
          session = terminals().find(t => t.labels?.[OPEN_LABEL] === nonce) ?? null;
          if (!session) continue;
          if (session.state === "finished") break;
          if (!mayType(session, nonce, focused()?.agent)) {
            if (session.address === focused()?.agent || session.turn !== 0) break;
            continue;
          }
          const screen = await hc(["read", session.address]).catch(() => null);
          if (screen?.code !== 0 || !freshPrompt(screen.stdout)) continue;
          // Pasted in one step, with no quiet wait, and no Enter: if anything
          // changed since the read, at worst /usage joins his text unsent.
          const pasted = await new Promise(done => cx.timer.after(0, cx => done(pasteUsage({
            terminals, focused, run,
            readClipboard: () => cx.read_from_clipboard(),
            writeClipboard: text => cx.write_to_clipboard(text),
            restoreClipboard: old => cx.timer.after(500, cx => cx.write_to_clipboard(old)),
          }, session.address, nonce))));
          if (!pasted) break;
          say(`/usage is typed in Codex for ${label}. Press Enter, choose Redeem reset and confirm it yourself. ` +
            SETTINGS_HINT);
          // His clipboard is back by then; the popup gets out of the way for his Enter.
          await sleep(600);
          return closeOverlay(props()?.overlay);
        }
        if (!session) return say(`Herdr did not open Codex for ${label}. ${openHint(label)}`);
        run("agent.focus", { terminal: session.address });
        say(`Codex for ${label} is open. Type /usage there. ${SETTINGS_HINT}`);
      } finally {
        this.opening = false;
        cx.notify();
      }
    });
  }

  render() {
    const t = theme();
    const data = this.data;
    const now = data ? data.now + (Date.now() - this.fetched) / 1000 : 0;
    const status = this.error || (this.loading ? "Loading…" : data ? data.accounts.length + " accounts" : "");
    const list = v_flex().id("usage-list").h(data?.accounts.length ? 760 : 36).flex_shrink(1).min_h(0).overflow_y_scrollbar().p(10).gap(8);
    if (data) {
      const orgs = organizations(data.accounts);
      for (let i = 0; i < orgs.length; i += this.columns) {
        const group = orgs.slice(i, i + this.columns);
        const line = h_flex().flex_none().items_start().gap(8).children(group.map(([name, accounts]) =>
          v_flex().flex_1().min_w(0).rounded(12).border_1().border_color(t.border).bg(t.raised).p(11).gap(8)
            .child(div().font_semibold().text_size(18).child(name))
            .children(accounts.map(a => providerSection(this, a, now, t)))));
        if (group.length < this.columns) line.child(div().flex_1());
        list.child(line);
      }
    }
    if (data && !data.accounts.length) list.child(div().p(12).child("No accounts reported yet"));
    return v_flex().id("usage-root").w_full().min_h(0)
      .on_size_change((size, cx) => {
        const columns = size.width >= 640 ? 2 : 1;
        if (columns !== this.columns) { this.columns = columns; cx.notify(); }
      }).bg(t.popover).text_color(t.foreground).text_size(12)
      .child(h_flex().flex_none().px(12).py(8).gap(12).items_center().border_b_1().border_color(t.border)
        .child(div().font_semibold().text_size(16).child("AI usage"))
        .child(div().flex_1().text_color(this.error ? t.ansi3 : t.muted).child(status))
        .child(div().id("refresh").cursor_pointer().rounded(5).px(8).py(3).bg(t.raised)
          .on_click((_event, cx) => this.refresh(cx)).child("Refresh")))
      .child(list);
  }
}
