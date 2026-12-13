#!/usr/bin/env python3
"""Review weekly window headroom and produce a digest from local usage history."""
import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import usage_history as uh  # noqa: E402

HOUR, WEEK = 3600, uh.WEEK
DESK = os.environ.get("LIMITS_DESK")
DASHBOARD = os.environ.get("LIMITS_URL", "https://dashboard.example.invalid/")
LEAD_HOURS = 36                  # review this close to a reset
SPARE_MIN = 25.0                 # points that must be left (projected) to review
SPARE_MIN_MODEL = 30.0           # the same, for a model's own weekly window (Fable, or any other than "week")
WITHDRAW_BELOW = 10.0
DAY = (8, 20)                    # Pacific hours a review may go out in
BURN_HOURS = 48                  # readings needed for a burn rate
STALE_AFTER = 3 * HOUR // 2       # the limits timer runs every 10 min
NOTE_EVERY = 6 * 86400            # an account gets one line in 6 days, whatever number of windows come due in it
ACCOUNT_MAX = 40                 # the collector and hub hold an account label to this; so does a title
SAME_RESET = 120                 # seconds: readings of one reset differ by seconds, two resets by more
NOTE_TITLE_MAX, NOTE_SUMMARY_MAX = 120, 400   # `desk digest add` cuts a title and a summary there


# ---------------------------------------------------------------- reading the history

NUM, STR = "number", "string"
LIMIT_FIELDS = {"provider": STR, "account": STR, "window": STR, "machine": STR,
                "observed_at": NUM, "resets_at": NUM, "used_percent": NUM}
WEEK_FIELDS = {"provider": STR, "account": STR, "window": STR, "resets_at": NUM, "readings": NUM,
               "peak_percent": NUM, "percent_at_reset": NUM, "hours_at_100": NUM, "points_lost": NUM}
SPEND_FIELDS = {"day": STR, "provider": STR, "account": STR, "folder": STR, "model": STR}
SPEND_NUMBERS = ("input", "output", "cache_write", "cache_read", "usd")


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def valid(row, fields, optional_numbers=()):
    """Whether a row read from a file has every field, of its type. A bad row is skipped, as
    read_jsonl skips a torn line: the files are appended by other programs."""
    return isinstance(row, dict) \
        and all(is_num(row.get(k)) if kind == NUM else isinstance(row.get(k), str) for k, kind in fields.items()) \
        and all(row.get(k) is None or is_num(row[k]) for k in optional_numbers)


def load_limits(data):
    rows = []
    for name in sorted(os.listdir(data)) if os.path.isdir(data) else []:
        if name.startswith("limits-") and name.endswith(".jsonl"):
            rows += (r for r in uh.read_jsonl(os.path.join(data, name)) if valid(r, LIMIT_FIELDS))
    return rows


def load_weeks(data):
    return [w for w in uh.read_jsonl(os.path.join(data, "weeks.jsonl")) if valid(w, WEEK_FIELDS)]


def load_spend(data):
    """Finished days, plus today so far."""
    rows = []
    for name in sorted(os.listdir(data)) if os.path.isdir(data) else []:
        path = os.path.join(data, name)
        if name.startswith("spend-today-") and name.endswith(".json"):
            try:
                with open(path) as fh:
                    got = json.load(fh)
            except (OSError, ValueError):
                continue
            rows += (got.get("rows") or []) if isinstance(got, dict) and isinstance(got.get("rows"), list) else []
        elif name.startswith("spend-") and name.endswith(".jsonl"):
            rows += uh.read_jsonl(path)
    return [r for r in rows if valid(r, SPEND_FIELDS, SPEND_NUMBERS)]


def day_of(epoch):
    return datetime.fromtimestamp(epoch, uh.TZ).strftime("%Y-%m-%d")


def when(epoch):
    return datetime.fromtimestamp(epoch, uh.TZ).strftime("%a %b %-d %H:%M")


def spare_min(window):
    return SPARE_MIN if window.lower() == "week" else SPARE_MIN_MODEL


def windows(limits, now):
    """The current state of each (provider, account, weekly window) whose reset is ahead.

    Lines are written on change, so a line's value holds until the next one. Readings from
    two machines of one account merge; the newest wins. `hours` is how long readings of this
    window cover this week: from the first line of this week's reset, or the week's start. A
    projection needs a line of this week at or before 48 h ago: the value then.
    """
    groups = {}
    for r in limits:
        if r["window"] != "5h" and valid(r, LIMIT_FIELDS):
            groups.setdefault((r["provider"], r["account"], r["window"]), []).append(r)
    out = []
    for (provider, account, window), lines in sorted(groups.items()):
        lines.sort(key=lambda r: r["observed_at"])
        last = lines[-1]
        reset = last["resets_at"]
        if reset <= now:
            continue
        week = [r for r in lines if abs(r["resets_at"] - reset) <= uh.RESET_SLACK]
        since = max(week[0]["observed_at"], reset - WEEK)
        used = min(float(last["used_percent"]), 100.0)
        hours_left = (reset - now) / HOUR
        rate = projected = None
        before = [r for r in week if r["observed_at"] <= now - BURN_HOURS * HOUR]
        if before:
            rate = max(0.0, (used - float(before[-1]["used_percent"])) / BURN_HOURS)
            projected = min(100.0, used + rate * hours_left)
        out.append({"provider": provider, "account": account, "window": window, "resets_at": reset,
                    "used": used, "hours_left": round(hours_left, 1), "hours": round((now - since) / HOUR, 1),
                    "since": since, "rate": rate, "projected": projected,
                    "spare": round(100.0 - (used if projected is None else projected), 1),
                    "observed_at": last["observed_at"],
                    "machines": sorted({r["machine"] for r in week})})
    return out


def label(w):
    return {"claude": "Claude", "codex": "Codex"}.get(w["provider"], w["provider"])


def desk_of(folder):
    return folder[len("projects/"):] if folder.startswith("projects/") else folder


def fresh_tokens(r):
    return r.get("input", 0) + r.get("output", 0) + r.get("cache_write", 0)


def spend_table(rows, by, folder=desk_of):
    """Totals per key (`by` names fields), largest first: [(key, tokens, cache_read, usd or None)]."""
    sums = {}
    for r in rows:
        key = tuple(folder(r[f]) if f == "folder" else r.get(f) for f in by)
        s = sums.setdefault(key, [0, 0, None])
        s[0] += fresh_tokens(r)
        s[1] += r.get("cache_read", 0)
        if r.get("usd") is not None:
            s[2] = (s[2] or 0.0) + r["usd"]
    return sorted(((k, t, c, u) for k, (t, c, u) in sums.items()), key=lambda x: (-(x[3] or 0), -x[1], -x[2]))


def tokens(n):
    for unit, size in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if n >= size:
            return "%.1f%s" % (n / size, unit)
    return str(n)


def spend_lines(table, limit=None):
    out = []
    for key, fresh, cached, usd in table[:limit]:
        out.append("- %s: %s tokens + %s cache reads%s" % (
            " / ".join(str(k) for k in key), tokens(fresh), tokens(cached), "" if usd is None else ", $%.2f list price" % usd))
    return out


# ---------------------------------------------------------------- candidates and the model

def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:24] or "x"


def ask_key(w):
    """One key per account and reset. resets_at moves by seconds between readings, so it is
    rounded to the hour first: a midnight reset read as 23:59:59 keeps its day."""
    reset = round(w["resets_at"] / HOUR) * HOUR
    return "usage-review-%s-%s-%s" % (slug(w["provider"]), slug(w["account"]), day_of(reset).replace("-", ""))


def daytime(now):
    return DAY[0] <= datetime.fromtimestamp(now, uh.TZ).hour < DAY[1]


def due_windows(states, now, force=False):
    """The windows to review now, grouped by ask key."""
    groups = {}
    for w in states:
        # the reset's own seconds, not hours_left: that is rounded, and 36 h and 1 s is not yet due
        if force or (daytime(now) and 0 < w["resets_at"] - now <= LEAD_HOURS * HOUR
                     and w["spare"] >= spare_min(w["window"])):
            groups.setdefault(ask_key(w), []).append(w)
    return groups


def stale_note(data, now):
    """A sentence when the limits timer has not run for a while, else None."""
    try:
        age = now - os.path.getmtime(os.path.join(data, ".state", "limits-last.json"))
    except OSError:
        return "These numbers could not be checked for freshness."
    if age > STALE_AFTER:
        return "These numbers were last read about %.0f hours ago." % (age / HOUR)
    return None


def spare_line(due):
    """For the log: the points spare per window."""
    return "%s %s, points spare before %s: %s." % (
        label(due[0]), due[0]["account"], when(due[0]["resets_at"]),
        ", ".join("%s %s%.0f" % (w["window"], "" if w["projected"] is None else "~", w["spare"]) for w in due))


def plain_when(epoch, day="%A %b %-d"):
    """"Saturday Dec 12 at 1:00 pm Pacific", to the nearest minute: a reset read as 12:59:59 is 1:00."""
    t = datetime.fromtimestamp(round(epoch / 60) * 60, uh.TZ)
    return "%s at %d:%02d %s Pacific" % (t.strftime(day), t.hour % 12 or 12, t.minute, "am" if t.hour < 12 else "pm")


def note_of(due, stale=None):
    """(title, summary) of the digest line for one account's windows due, in plain words: what
    is likely to be unused at each reset, or, for a window with too little history for a
    forecast, what is unused now. It names no item, model or count of ours, and there is nothing
    to decide in it. Windows that reset at different times each get their own time."""
    first = due[0]
    groups = []                                            # windows whose resets are one reset: 2 min apart at most
    for w in sorted(due, key=lambda w: w["resets_at"]):
        if groups and w["resets_at"] - groups[-1][0]["resets_at"] <= SAME_RESET:
            groups[-1].append(w)
        else:
            groups.append([w])
    sentences = []
    for group in groups:
        group.sort(key=lambda w: (w["window"] != "week", w["window"]))
        for forecast in (True, False):
            parts = ["about %.0f%% of %s" % (w["spare"], "its weekly allowance" if w["window"] == "week"
                                             else "the separate weekly allowance for one of its models")
                     for w in group if (w["projected"] is not None) == forecast]
            if parts:
                sentences.append("%s %s %s." % (
                    " and ".join(parts).capitalize(),
                    "is likely to be unused when it resets" if forecast
                    else "is unused now, with too little history for a forecast, and it resets",
                    plain_when(min(w["resets_at"] for w in group))))
    forecast = all(w["projected"] is not None for w in due)
    what = "allowance" if any(w["window"] == "week" for w in due) else "a model's allowance"   # not the whole plan's
    title = "%s (%s) %s" % (label(first), first["account"][:ACCOUNT_MAX], "is likely to end its week with %s unused" % what
                            if forecast else "has %s unused ahead of its weekly reset" % what)
    tail = ["What is unused at a reset is lost.", "Nothing to decide: if you want it used, tell a desk what to start."]
    end = [stale] if stale else []
    for summary in (" ".join(sentences + tail + end), " ".join(sentences + tail[:1] + end)):   # the advice goes first
        if len(summary) <= NOTE_SUMMARY_MAX:
            return title[:NOTE_TITLE_MAX], summary
    # Too many windows for sentences: a list, never cut inside a figure or a time. Each figure
    # still says whether it is a forecast ("likely unused") or today's value ("unused now").
    items = ["about %.0f%% of %s %s (resets %s)" % (
        w["spare"], "its weekly allowance" if w["window"] == "week" else "a model's own weekly allowance",
        "unused now" if w["projected"] is None else "likely unused",
        plain_when(min(x["resets_at"] for x in group), "%a %b %-d")) for group in groups for w in group]
    close = " ".join(tail[:1] + end)
    kept = len(items)
    while kept > 1 and len("; ".join(items[:kept]) + ". More on the limits page. " + close) > NOTE_SUMMARY_MAX:
        kept -= 1
    summary = "A" + "; ".join(items[:kept])[1:] + (". " if kept == len(items) else ". More on the limits page. ") + close
    return title[:NOTE_TITLE_MAX], summary[:NOTE_SUMMARY_MAX]


# `desk ask --withdraw K` refuses on stderr, "desk: <message>", exit 2 (desk's ask_withdraw), with
#   no ask `K` in this desk (desk ask --list shows the open ones)
#   ask `K` is already <state> (<closed_at>)        state: closed (the owner answered) or withdrawn
# test_review pins both against the installed desk.
DESK_NO_ASK = "no ask `%s` in this desk"
DESK_ALREADY = "ask `%s` is already "

class Desk:
    """`desk ask --withdraw` and `desk digest add`, run from the desk folder. dry_run prints instead."""

    def __init__(self, folder, binary="desk", dry_run=False, out=print):
        self.folder, self.binary, self.dry_run, self.out = folder, binary, dry_run, out

    def call(self, args, stdin=None):
        """(ok, output). A desk that cannot run is a failure like any other, never a crash."""
        if self.dry_run:
            self.out("[dry run] desk %s" % " ".join(json.dumps(a) if " " in a else a for a in args))
            if stdin:
                self.out("[dry run] stdin:\n" + stdin)
            return True, ""
        try:
            proc = subprocess.run([self.binary] + args, input=stdin or "", capture_output=True, text=True,
                                  cwd=self.folder, timeout=300)
            code, text = proc.returncode, (proc.stderr or "") + (proc.stdout or "")
        except (OSError, subprocess.SubprocessError) as exc:
            code, text = -1, str(exc)
        if code:
            print("review: desk %s exited %d: %s" % (args[0], code, text[-400:]), file=sys.stderr)
        return code == 0, text

    def run(self, args, stdin=None):
        return self.call(args, stdin)[0]

    def withdraw(self, key, reason):
        """What became of the ask: "withdrawn", "already withdrawn" (desk had it withdrawn before),
        "answered" (desk closed it with the owner's answer), "gone" (no such ask), or None when desk
        failed otherwise: try again next hour."""
        ok, text = self.call(["ask", "--withdraw", key, "--reason", reason])
        if ok:
            return "withdrawn"
        m = re.search(r"desk: (?:(?P<gone>%s)|%s(?P<state>[a-z]+) \()" % (
            re.escape(DESK_NO_ASK % key), re.escape(DESK_ALREADY % key)), text)
        if not m:
            return None
        return "gone" if m.group("gone") else {"closed": "answered", "withdrawn": "already withdrawn"}.get(
            m.group("state"), m.group("state"))

    def digest(self, title, summary, link, period):
        return self.run(["digest", "add", "--desk", self.folder, "--title", title, "--summary", summary,
                         "--link", link, "--period", period])


@contextlib.contextmanager
def locked(data, desk, out):
    """Hold .state/review.lock for one run; yield False when another run holds it. A dry run
    writes nothing, the lock file included: it only reads, so it takes no lock."""
    if desk.dry_run:
        yield True
        return
    os.makedirs(os.path.join(data, ".state"), exist_ok=True)
    with open(os.path.join(data, ".state", "review.lock"), "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            out("review: another run holds %s; skipping" % fh.name)
            yield False
            return
        yield True


def prune(asks, now):
    """Drop the asks that are closed and done with: never asked and their reset passed, or
    closed and their reset a week gone (the look-back counts asks of the last 7 days). True if any."""
    old = [k for k, a in asks.items() if not a.get("open") and (
        a["resets_at"] <= now - WEEK or (a.get("pending") and a["resets_at"] <= now))]
    for k in old:
        del asks[k]
    return bool(old)


def load_review_state(data, now, read_only=False):
    """The state of .state/review.json, its fields checked. A file that cannot be read or is not
    of this shape is renamed to review.json.bad-<time> and kept, and a new state starts (at worst
    one digest line goes out twice). When it cannot even be renamed, state["unsaved"] keeps every
    save from overwriting it. read_only (a dry run) leaves the file as it is."""
    path = os.path.join(data, ".state", "review.json")
    try:
        with open(path) as fh:
            state = json.load(fh)
        if not (isinstance(state, dict) and isinstance(state.get("runs", []), list)
                and isinstance(state.get("asks", {}), dict)):
            raise ValueError("not a review state")
    except FileNotFoundError:
        state = {}
    except (OSError, ValueError) as exc:
        if read_only:
            print("review: %s is unreadable (%s); a dry run leaves it" % (path, exc), file=sys.stderr)
            return load_review_state_fields({"unsaved": True})
        aside = "%s.bad-%d" % (path, now)
        state, kept = {"bad": {"at": now, "aside": aside}}, "set aside as %s" % aside
        try:
            os.replace(path, aside)
            try:
                uh.save_state(data, "review.json", state)  # the next run sees the block, not an empty state
            except OSError:
                os.replace(aside, path)
                raise
        except OSError as err:
            state, kept = {"bad": {"at": now, "aside": None}, "unsaved": True}, "not set aside (%s)" % err
        print("review: %s is unreadable (%s), %s" % (path, exc, kept), file=sys.stderr)
    return load_review_state_fields(state)


def load_review_state_fields(state):
    asks = state.get("asks") if isinstance(state.get("asks"), dict) else {}
    runs = state.get("runs") if isinstance(state.get("runs"), list) else []
    state["asks"] = {k: a for k, a in asks.items() if isinstance(a, dict) and is_num(a.get("resets_at"))}
    state["runs"] = [r for r in runs if isinstance(r, dict) and is_num(r.get("at")) and is_num(r.get("usd"))]
    if not isinstance(state.get("lookbacks"), list):
        state["lookbacks"] = []
    failed = state.get("failed") if isinstance(state.get("failed"), dict) else {}
    state["failed"] = {k: f for k, f in failed.items() if isinstance(f, dict) and is_num(f.get("until"))}
    noted = state.get("noted") if isinstance(state.get("noted"), dict) else {}
    state["noted"] = {k: d for k, d in noted.items() if isinstance(d, str)}
    if not (isinstance(state.get("bad"), dict) and is_num(state["bad"].get("at"))):
        state.pop("bad", None)
    return state


def check(data, now, desk, force=False, out=print, link=DASHBOARD):
    """One hourly pass: withdraw the asks of an earlier version that went moot, and send one digest
    line per account whose window is due, once per account in 6 days. Returns what it did. No model
    runs and no desk's STATUS file is read. A dry run prints and saves nothing."""
    if force and not desk.dry_run:
        raise ValueError("force is for dry runs only: a live run keeps the 6-day and open-ask guards")
    with locked(data, desk, out) as ok:
        return _check(data, now, desk, force, link) if ok else []


def _check(data, now, desk, force, link):
    state = load_review_state(data, now, desk.dry_run)

    def save():
        if not desk.dry_run and not state.get("unsaved"):
            uh.save_state(data, "review.json", state)

    states = windows(load_limits(data), now)
    by_key = {}
    for w in states:
        by_key.setdefault(ask_key(w), []).append(w)
    done = []
    for key, ask in sorted(state["asks"].items()):
        if not ask.get("open"):
            continue
        windows_ = ask.get("windows") if isinstance(ask.get("windows"), list) else []
        current = [w for w in by_key.get(key, []) if w["window"] in windows_]
        if ask["resets_at"] <= now:
            reason = "its reset passed"
        elif not current:
            reason = "the window reset early"
        elif max(w["spare"] for w in current) < WITHDRAW_BELOW:
            reason = "the spare dropped to %.0f points" % max(w["spare"] for w in current)
        else:
            continue
        closed = desk.withdraw(key, reason)
        if closed:
            ask["open"] = False
            done.append((closed, key, {"withdrawn": reason, "already withdrawn": "it was already withdrawn",
                                       "answered": "the owner answered it",
                                       "gone": "desk has no such ask"}.get(closed, closed)))
            save()
    if prune(state["asks"], now):
        save()
    by_account = {}                                        # by the account itself: two long names can share a key
    for due in due_windows(states, now, force).values():
        for w in due:
            by_account.setdefault((w["provider"], w["account"]), []).append(w)
    for (provider, account), due in sorted(by_account.items()):
        due.sort(key=lambda w: (w["resets_at"], w["window"]))
        key = ask_key(due[0])
        # What every key of an earlier version's asks of this account starts with, whatever its
        # reset date and whether or not its window is still in the readings. Two long account
        # names can share it: then one's open ask holds the other's line back, which sends less.
        legacy = key.rsplit("-", 1)[0] + "-"

        def same(k, a):
            """Whether a state entry is this account's: a note says whose it is; an earlier ask has only its key."""
            return (a.get("provider"), a.get("account")) == (provider, account) if a.get("note") else k.startswith(legacy)

        for k in [k for k, a in state["asks"].items() if same(k, a) and a.get("pending") and not a.get("open")]:
            del state["asks"][k]                           # an ask an earlier version never sent: nothing went out
        if not force and any(same(k, a) and (a.get("open") or (
                is_num(a.get("asked_at")) and a["asked_at"] > now - NOTE_EVERY)) for k, a in state["asks"].items()):
            continue                                       # one line (or, by an earlier version, ask) per account in 6 days
        title, summary = note_of(due, stale_note(data, now))
        if not desk.digest(title, summary, link, "daily"):
            done.append(("not noted", key, "desk digest add failed; tried again next run"))
            continue
        state["asks"]["note %s %s %s" % (provider, account, day_of(due[0]["resets_at"]))] = {
            "provider": provider, "account": account, "open": False, "pending": False, "asked_at": now,
            "resets_at": max(w["resets_at"] for w in due), "windows": [w["window"] for w in due], "usd": 0.0, "note": True}
        done.append(("noted", key, " ".join(spare_line([w]) for w in due)))
        save()
    return done


# ---------------------------------------------------------------- the weekly look-back

def week_label(now):
    return datetime.fromtimestamp(now - 86400, uh.TZ).strftime("%G-W%V")


def recommendation(resets):
    maxed = sorted((w for w in resets if w["hours_at_100"] >= 1), key=lambda w: -w["hours_at_100"])
    spare = sorted((w for w in resets if w["points_lost"] >= SPARE_MIN), key=lambda w: -w["points_lost"])
    name = lambda w: "%s %s (%s)" % (label(w), w["account"], w["window"])  # noqa: E731
    if maxed:
        other = [w for w in spare if (w["provider"], w["account"]) != (maxed[0]["provider"], maxed[0]["account"])]
        if other:
            return "%s was at 100%% for %.0f h while %s lost %.0f points: move work from the first to the second." % (
                name(maxed[0]), maxed[0]["hours_at_100"], name(other[0]), other[0]["points_lost"])
        return "%s was at 100%% for %.0f h: spread its work over the week, or raise its plan." % (
            name(maxed[0]), maxed[0]["hours_at_100"])
    if spare:
        return "%s lost %.0f points at its reset: start its backlog earlier in the week." % (
            name(spare[0]), spare[0]["points_lost"])
    return None


def lookback(data, now, desk, link=DASHBOARD, out=print):
    """Write reports/<YYYY-Www>.md for the 7 days before now and add it to the weekly digest, once."""
    with locked(data, desk, out) as ok:
        return _lookback(data, now, desk, link, out) if ok else None


def _lookback(data, now, desk, link, out):
    name = week_label(now)
    state = load_review_state(data, now, desk.dry_run)
    if name in state["lookbacks"]:
        out("lookback %s: already sent" % name)
        return None
    start = now - WEEK
    limits = load_limits(data)
    first = min((r["observed_at"] for r in limits), default=None)
    resets = {}
    for w in load_weeks(data):
        if start < w["resets_at"] <= now:
            key = (w["provider"], w["account"], w["window"])
            if key not in resets or w["readings"] > resets[key]["readings"]:
                resets[key] = w
    resets = sorted(resets.values(), key=lambda w: (w["provider"], w["account"], w["window"]))
    lo, hi = day_of(start), day_of(now)
    spend = [r for r in load_spend(data) if lo <= r["day"] < hi]
    days = sorted({r["day"] for r in spend})
    lines = ["# Usage look-back %s (%s to %s, Pacific)" % (name, lo, day_of(now - 86400)), ""]
    if first is None:
        lines.append("There are no limit readings yet.")
    elif first > start:
        lines.append("Readings cover only %.1f of these 7 days (since %s): limits before that are not known." % (
            (now - first) / 86400, when(first)))
    if len(days) < 7:
        lines.append("Spend covers %d of the 7 days%s." % (len(days), " (%s to %s)" % (days[0], days[-1]) if days else ""))
    lines += ["", "## Limits at reset", ""]
    if resets:
        lines += ["| Account | Window | Reset | Peak | At reset | Hours at 100 % | Points lost |",
                  "|---|---|---|---|---|---|---|"]
        for w in resets:
            lines.append("| %s %s | %s | %s | %.0f%% | %.0f%% | %.1f | %.0f%s |" % (
                label(w), w["account"], w["window"], when(w["resets_at"]), w["peak_percent"], w["percent_at_reset"],
                w["hours_at_100"], w["points_lost"], " (readings began mid-week)" if w.get("partial") else ""))
    else:
        lines.append("No weekly reset was recorded in these 7 days.")
    lines += ["", "## Where the usage went", ""]
    if spend:
        lines += ["By account:"] + spend_lines(spend_table(spend, ("provider", "account")))
        lines += ["", "By desk (top 10):"] + spend_lines(spend_table(spend, ("folder",)), 10)
        lines += ["", "By model:"] + spend_lines(spend_table(spend, ("model",)))
    else:
        lines.append("No spend recorded in these days.")
    runs = [r for r in state["runs"] if start < r["at"] <= now]
    asks = [k for k, a in state["asks"].items() if is_num(a.get("asked_at")) and start < a["asked_at"] <= now]
    lines += ["", "## Pre-reset reviews", "",
              "%d pre-reset notes or asks, %d model runs, $%.2f." % (len(asks), len(runs), sum(r["usd"] for r in runs))]
    rec = recommendation(resets)
    lines += ["", "## Recommendation", "", rec or "None this week."]
    text = "\n".join(lines) + "\n"
    path = os.path.join(data, "reports", name + ".md")
    if desk.dry_run:
        out("[dry run] %s:\n%s" % (path, text))
    else:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as fh:
            fh.write(text)
        os.replace(path + ".tmp", path)
    lost = sum(w["points_lost"] for w in resets)
    top = spend_table(spend, ("folder",))[:1]
    summary = "%d resets, %.0f points lost in all%s. %s" % (
        len(resets), lost, "; most usage: %s" % top[0][0][0] if top else "", rec or "")
    summary = summary.strip() + " Report %s.md; limits on the dashboard." % name
    if first is None or first > start:
        summary = "Readings cover only part of the week. " + summary
    if desk.digest("Usage look-back %s" % name, summary, link, "weekly"):
        state["lookbacks"] = (state["lookbacks"] + [name])[-12:]
        if not desk.dry_run and not state.get("unsaved"):
            uh.save_state(data, "review.json", state)
    out("lookback %s: %s" % (name, path))
    return path


# ---------------------------------------------------------------- command line

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", default=uh.DATA)
    parser.add_argument("--desk", default=DESK, help="the desk folder the asks and digest lines go to")
    parser.add_argument("--desk-bin", default="desk")
    parser.add_argument("--link", default=DASHBOARD, help="the digest lines' link")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the digest lines and withdrawals; write nothing")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check", help="hourly: withdraw moot asks, one digest line per account due")
    p.add_argument("--force", action="store_true", help="with --dry-run only: show the line of every window, whatever its timing, spare and guards")
    p = sub.add_parser("lookback", help="weekly: the look-back report and its digest line")
    args = parser.parse_args(argv)
    if args.cmd == "check" and args.force and not args.dry_run:
        parser.error("--force is for --dry-run only: a live run keeps the 6-day and open-ask guards")
    if not args.dry_run and (not args.desk or not args.link or ".invalid" in args.link):
        parser.error("Supply a desk and dashboard URL for delivery")
    desk = Desk(args.desk or ".", args.desk_bin, args.dry_run)
    now = int(time.time())
    if args.cmd == "check":
        for what in check(args.data, now, desk, args.force, link=args.link):
            print("review: %s %s: %s" % what)
        return 0
    lookback(args.data, now, desk, args.link)
    return 0


if __name__ == "__main__":
    sys.exit(main())
