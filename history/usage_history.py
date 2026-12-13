#!/usr/bin/env python3
"""Track changes to limits, summarize weeks and collect daily token estimates."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.expanduser("~/.local/state/limits/history")
LOCAL = os.environ.get("LIMITS_LOCAL", "local")
MACHINES = tuple(os.environ.get("LIMITS_MACHINES", LOCAL).split(","))
if not all(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", m) for m in (LOCAL, *MACHINES)):
    raise ValueError("Use comma-separated machine names")
TZ = ZoneInfo("America/Los_Angeles")  # calendar boundaries for reports
HC_TIMEOUT = 600                     # hc exec's own ceiling
READER_MEMORY = 512 << 20            # address-space cap for the spend reader (prlimit --as)
GATE_MAX_WAIT = 120                  # seconds the reader may wait for a bot's background slot


# ---------------------------------------------------------------- files

def month_of(epoch):
    return datetime.fromtimestamp(epoch, TZ).strftime("%Y-%m")


def read_jsonl(path):
    try:
        with open(path) as fh:
            for line in fh:
                if line.strip():
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue          # a torn last line from a crash: skip it
    except FileNotFoundError:
        return


def append_jsonl(path, rows):
    """Append rows, one JSON object per line. A torn last line (a crash mid-write) is first
    ended with a newline, so it stays a line of its own that read_jsonl skips."""
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+b") as fh:
        if fh.seek(0, os.SEEK_END):
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")
        for row in rows:
            fh.write((json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n").encode())
        fh.flush()
        os.fsync(fh.fileno())


def load_state(data, name, default):
    try:
        with open(os.path.join(data, ".state", name)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_state(data, name, value):
    folder = os.path.join(data, ".state")
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, name + ".tmp")
    with open(tmp, "w") as fh:
        json.dump(value, fh, separators=(",", ":"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, os.path.join(folder, name))


# ---------------------------------------------------------------- running on a machine

def reader_command(machine):
    """The spend reader's command: 512 MB of address space, nice 10. On another machine it
    also waits (up to GATE_MAX_WAIT) for that machine's gate background slot, when it has a
    gate; locally the spend timer already holds this machine's slot."""
    capped = ["prlimit", "--as=%d" % READER_MEMORY, "nice", "-n", "10", "python3", "-"]
    if machine == LOCAL:
        return capped
    gated = ("PATH=\"$HOME/.local/bin:$PATH\"; if command -v gate >/dev/null; then exec gate run --wait "
             "--max-wait %d --pool job --name usage-spend -- \"$@\"; else exec \"$@\"; fi" % GATE_MAX_WAIT)
    return ["sh", "-c", gated, "sh"] + capped


def run_script(machine, script, args, timeout=HC_TIMEOUT, command=None):
    """Pipe history/<script> with its arguments to machine's python3 (by default at nice 10);
    return its JSON."""
    with open(os.path.join(HERE, script)) as fh:
        source = "_ARGS = %r\n" % json.dumps(args) + fh.read()
    cmd = command or ["nice", "-n", "10", "python3", "-"]
    if machine != LOCAL:
        cmd = ["hc", "exec", "--on", machine, "--timeout", str(timeout), "-i", "--"] + cmd
    proc = subprocess.run(cmd, input=source.encode(), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout + 30)
    if proc.returncode != 0:
        raise RuntimeError("%s on %s exited %d" % (script, machine, proc.returncode))
    return json.loads(proc.stdout)


# ---------------------------------------------------------------- limits

def limit_rows(machine, gathered):
    """Flatten one machine's cached readings into one row per window."""
    rows = []
    for entry in gathered.get("readings") or []:
        r = entry["reading"]
        base = {"machine": machine, "provider": entry["provider"], "account": entry["account"],
                "home": entry["home"], "observed_at": r.get("observed_at"), "source": r.get("source"),
                "plan": r.get("plan"), "credits": r.get("credits")}
        windows = [("5h", r.get("five_hour")), ("week", r.get("weekly"))]
        windows += [(s.get("name"), s) for s in r.get("scoped") or [] if isinstance(s, dict)]
        for name, w in windows:
            if isinstance(w, dict) and name and w.get("used_percent") is not None:
                rows.append(dict(base, window=name, used_percent=w["used_percent"],
                                 resets_at=w.get("resets_at")))
    return rows


def _limit_key(row):
    return "|".join(str(row.get(k)) for k in ("machine", "provider", "account", "home", "window"))


def _limit_value(row):
    return [row.get(k) for k in ("used_percent", "resets_at", "plan", "credits")]


def record_limits(data, rows, seen_at):
    """Append the rows whose values changed since the last line written for that window."""
    last = load_state(data, "limits-last.json", {})
    fresh = []
    for row in rows:
        key, value = _limit_key(row), _limit_value(row)
        if last.get(key) != value and row.get("observed_at"):
            fresh.append(dict(row, seen_at=seen_at))
            last[key] = value
    by_file = {}
    for row in fresh:
        by_file.setdefault("limits-%s-%s.jsonl" % (row["machine"], month_of(row["observed_at"])), []).append(row)
    for name, part in by_file.items():
        append_jsonl(os.path.join(data, name), part)
    save_state(data, "limits-last.json", last)
    return fresh


def cmd_limits(args):
    now = int(time.time())
    rows, failed = [], []
    for machine in args.machine or MACHINES:
        try:
            rows += limit_rows(machine, run_script(machine, "limits_gather.py", {}, timeout=60))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            failed.append(machine)
            print("limits: %s: %s" % (machine, exc), file=sys.stderr)
    fresh = record_limits(args.data, rows, now)
    weeks = record_weeks(args.data, now)
    print("limits: %d readings, %d changed lines, %d weeks closed%s" % (
        len(rows), len(fresh), len(weeks), (", failed: " + ", ".join(failed)) if failed else ""))
    return 1 if failed else 0


# ---------------------------------------------------------------- weeks

WEEK = 7 * 86400
RESET_SLACK = 3600       # resets_at may move by seconds between readings: same week within this


def week_lines(rows, now):
    """One summary per (machine, provider, account, weekly window) whose reset has passed.

    rows are limit lines. A line holds its value until the next line (they are written on
    change), so hours at 100 % run from a line at 100 % to the next line or the reset.
    """
    groups = {}
    for r in rows:
        if r.get("window") != "5h" and r.get("resets_at") and r.get("observed_at"):
            key = (r["machine"], r["provider"], r["account"], r["window"])
            groups.setdefault(key, []).append(r)
    out = []
    for (machine, provider, account, window), lines in groups.items():
        lines.sort(key=lambda r: r["observed_at"])
        weeks = []
        for r in lines:
            if weeks and abs(r["resets_at"] - weeks[-1][-1]["resets_at"]) <= RESET_SLACK:
                weeks[-1].append(r)
            else:
                weeks.append([r])
        for week in weeks:
            reset = week[-1]["resets_at"]
            before = [r for r in week if r["observed_at"] < reset]
            if reset > now or not before:
                continue
            hours = 0.0
            for i, r in enumerate(before):
                if r["used_percent"] >= 100:
                    end = before[i + 1]["observed_at"] if i + 1 < len(before) else reset
                    hours += (min(end, reset) - r["observed_at"]) / 3600
            at_reset = before[-1]["used_percent"]
            out.append({"machine": machine, "provider": provider, "account": account, "window": window,
                        "resets_at": reset, "peak_percent": max(r["used_percent"] for r in before),
                        "percent_at_reset": at_reset, "hours_at_100": round(hours, 2),
                        "points_lost": round(max(0.0, 100 - at_reset), 1), "readings": len(before),
                        "first_seen": before[0]["observed_at"],
                        "partial": before[0]["observed_at"] > reset - WEEK + 6 * 3600})
    return sorted(out, key=lambda w: (w["resets_at"], w["machine"], w["provider"], w["account"], w["window"]))


def _week_key(w):
    return (w["machine"], w["provider"], w["account"], w["window"], round(w["resets_at"] / RESET_SLACK))


def record_weeks(data, now):
    """Append the weeks not yet in weeks.jsonl. A week is written once, after its reset."""
    rows = []
    for name in sorted(os.listdir(data)) if os.path.isdir(data) else []:
        if name.startswith("limits-") and name.endswith(".jsonl"):
            rows += read_jsonl(os.path.join(data, name))
    path = os.path.join(data, "weeks.jsonl")
    have = {_week_key(w) for w in read_jsonl(path)}
    fresh = [w for w in week_lines(rows, now) if _week_key(w) not in have]
    append_jsonl(path, fresh)
    return fresh


def cmd_weeks(args):
    print("weeks: %d closed" % len(record_weeks(args.data, int(time.time()))))
    return 0


# ---------------------------------------------------------------- hub import (one time)

HUB_WINDOWS = (("5h", "five_used", "five_reset"), ("week", "week_used", "week_reset"))


def hub_rows(hub_lines):
    """The hub's history rows (see README, Usage history) as limit lines."""
    out = []
    for h in hub_lines:
        if not h.get("observed_at"):
            continue
        for window, used, reset in HUB_WINDOWS:
            if h.get(used) is not None:
                out.append({"machine": h["machine"], "provider": h["provider"], "account": h["account"],
                            "home": None, "observed_at": h["observed_at"], "seen_at": h["observed_at"],
                            "source": "hub", "hub_id": h["id"], "plan": None, "credits": h.get("credits"),
                            "window": window, "used_percent": h[used], "resets_at": h.get(reset)})
    return out


def import_hub(data, path):
    """Append the hub rows not imported before to the monthly limits files.

    last_id skips what an earlier run finished; the (hub id, window) lines already in the files
    cover a run that appended part of its rows and then stopped before saving last_id.
    """
    done = load_state(data, "hub-import.json", {"last_id": 0})
    lines = [h for h in read_jsonl(path) if isinstance(h.get("id"), int) and h["id"] > done["last_id"]]
    have = set()
    for name in sorted(os.listdir(data)) if lines and os.path.isdir(data) else []:
        if name.startswith("limits-") and name.endswith(".jsonl"):
            have.update((r["hub_id"], r.get("window")) for r in read_jsonl(os.path.join(data, name))
                        if r.get("hub_id") is not None)
    rows = [r for r in hub_rows(lines) if (r["hub_id"], r["window"]) not in have]
    by_file = {}
    for row in rows:
        by_file.setdefault("limits-%s-%s.jsonl" % (row["machine"], month_of(row["observed_at"])), []).append(row)
    for name, part in by_file.items():
        append_jsonl(os.path.join(data, name), part)
    if lines:
        save_state(data, "hub-import.json", {"last_id": max(h["id"] for h in lines)})
    return rows


def cmd_import_hub(args):
    rows = import_hub(args.data, args.file)
    weeks = record_weeks(args.data, int(time.time()))
    months = sorted({month_of(r["observed_at"]) for r in rows})
    print("import-hub: %d limit lines (%s), %d weeks closed" % (len(rows), ", ".join(months) or "nothing new", len(weeks)))
    return 0


# ---------------------------------------------------------------- spend

# Notional USD per million tokens: input, output, cache read, cache write. Fixed (no network),
# Example rates, independent of billing. Models not matched here (Fable, GPT) get no usd field.
PRICES = (("opus", (5.0, 25.0, 0.5, 6.25)), ("sonnet", (3.0, 15.0, 0.3, 3.75)),
          ("haiku", (1.0, 5.0, 0.1, 1.25)))
SPEND_CHUNK_BYTES = 1_500_000_000   # per hc exec call; a chunk must finish inside HC_TIMEOUT
SPEND_CHUNK_SECONDS = 420           # plus GATE_MAX_WAIT, inside HC_TIMEOUT


def notional_usd(row):
    model = row["model"].lower()
    for name, price in PRICES:
        if name in model:
            tokens = (row["input"], row["output"], row["cache_read"], row["cache_write"])
            return round(sum(t * p for t, p in zip(tokens, price)) / 1e6, 4)
    return None


def spend_row(machine, accounts, row):
    out = dict(row, machine=machine, account=accounts.get(row["provider"]))
    usd = notional_usd(row)
    if usd is not None:
        out["usd"] = usd
    return out


def _spend_key(row):
    return (row["day"], row["provider"], row["folder"], row["model"])


def record_spend(data, machine, rows):
    """Append finished days; a (day, provider, folder, model) already in the file is skipped."""
    by_file = {}
    for row in rows:
        by_file.setdefault("spend-%s-%s.jsonl" % (machine, row["day"][:7]), []).append(row)
    written = []
    for name, part in by_file.items():
        path = os.path.join(data, name)
        have = {_spend_key(r) for r in read_jsonl(path)}
        part = [r for r in part if _spend_key(r) not in have]
        append_jsonl(path, part)
        written += part
    return written


def spend_machine(data, machine, until_done, chunk_bytes=SPEND_CHUNK_BYTES, log=print):
    """Run the reader on machine, chunk by chunk when until_done; return a summary."""
    os.makedirs(data, mode=0o700, exist_ok=True)
    state_name = "spend-%s.json" % machine
    total = {"chunks": 0, "rows": 0, "bytes": 0, "seconds": 0.0, "max_rss_mb": 0}
    while True:
        state = load_state(data, state_name, None)
        result = run_script(machine, "spend_reader.py",
                            {"state": state, "max_bytes": chunk_bytes, "seconds": SPEND_CHUNK_SECONDS},
                            command=reader_command(machine))
        rows = [spend_row(machine, result.get("accounts") or {}, r) for r in result["closed"]]
        written = record_spend(data, machine, rows)
        stats = result["stats"]
        if result["done"]:
            today = {"machine": machine, "updated_at": int(time.time()),
                     "rows": [spend_row(machine, result.get("accounts") or {}, r) for r in result["today"]]}
            tmp = os.path.join(data, "spend-today-%s.json.tmp" % machine)
            with open(tmp, "w") as fh:
                json.dump(today, fh, separators=(",", ":"))
            os.replace(tmp, os.path.join(data, "spend-today-%s.json" % machine))
        save_state(data, state_name, result["state"])     # after the rows: a crash re-reads, never loses
        total["chunks"] += 1
        total["rows"] += len(written)
        total["bytes"] += stats["bytes"]
        total["seconds"] += stats["seconds"]
        total["max_rss_mb"] = max(total["max_rss_mb"], stats.get("max_rss_mb") or 0)
        log("spend %s: chunk %d read %.0f MB in %.0f s (rss %s MB), %d rows, done=%s, dupes=%d, copies=%d, late=%d"
            % (machine, total["chunks"], stats["bytes"] / 1e6, stats["seconds"], stats.get("max_rss_mb"),
               len(written), result["done"], stats["claude_duplicates"], stats["codex_session_copies"],
               stats["late_dropped"]))
        if result["done"] or not until_done:
            total["done"] = result["done"]
            return total


def cmd_spend(args):
    failed = []
    for machine in args.machine or MACHINES:
        try:
            spend_machine(args.data, machine, args.until_done)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            failed.append(machine)
            print("spend: %s: %s" % (machine, exc), file=sys.stderr)
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", default=DATA)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("limits", help="append changed limit readings (every 10 min)")
    p.add_argument("--machine", action="append", choices=MACHINES)
    p.set_defaults(func=cmd_limits)
    p = sub.add_parser("spend", help="append finished days of token totals (daily)")
    p.add_argument("--machine", action="append", choices=MACHINES)
    p.add_argument("--until-done", action="store_true", help="keep reading in chunks (backfill)")
    p.set_defaults(func=cmd_spend)
    p = sub.add_parser("weeks", help="append weeks whose reset has passed to weeks.jsonl")
    p.set_defaults(func=cmd_weeks)
    p = sub.add_parser("import-hub", help="one time: import the hub's history file")
    p.add_argument("file", nargs="?", default=os.path.join(DATA, "import", "hub-history.jsonl"))
    p.set_defaults(func=cmd_import_hub)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
