"""Incremental daily token accounting. Only aggregate usage and cursors leave this process."""
import hashlib
import json
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/Los_Angeles")
FIELDS = ("input", "cache_read", "output", "reasoning", "cache_write")


def folder_of(cwd, home):
    if not cwd:
        return "unknown"
    path = Path(cwd)
    if path.is_relative_to(home):
        return "/".join(path.relative_to(home).parts[:2]) or "~"
    return next((part for part in path.parts if part != "/"), "unknown")


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:32]


def counts(usage):
    def number(key):
        value = usage.get(key)
        return value if type(value) is int and value > 0 else 0

    cached = number("cached_input_tokens")
    return [max(0, number("input_tokens") - cached), cached + number("cache_read_input_tokens"),
            number("output_tokens"), number("reasoning_output_tokens"), number("cache_creation_input_tokens")]


def claude(event, seen, stats):
    message = event.get("message") or {}
    usage = message.get("usage")
    if event.get("type") != "assistant" or not isinstance(usage, dict):
        return
    key = digest(message.get("id") or event.get("uuid") or digest(event), event.get("requestId"))
    split = any(field in usage for field in ("cache_read_input_tokens", "cache_creation_input_tokens"))
    values = counts(usage)
    previous = seen.get(key)
    if previous:
        stats["claude_duplicates"] += 1
        old, had_split = previous
        combined = list(map(max, old, values))
        if had_split != split:
            combined[0] = values[0] if split else old[0]
        seen[key] = [combined, split or had_split]
        return message.get("model"), [x - y for x, y in zip(combined, old)], 0
    seen[key] = [values, split]
    return message.get("model"), values, 1


def codex(event, cursor, sessions, stats):
    payload = event.get("payload") or {}
    kind = event.get("type")
    if kind == "session_meta":
        sid = payload.get("id") or ""
        cursor["session"] = digest(sid) if sid else cursor["file"]
        if "subagent" in (payload.get("source") or {}):
            cursor["birth"] = sid[:13]
        return
    if kind == "turn_context":
        cursor["model"] = payload.get("model")
        cursor["inherited"] = (payload.get("turn_id") or "")[:13] < cursor.get("birth", "")
        return
    if kind != "event_msg" or payload.get("type") != "token_count":
        return
    info = payload.get("info") or {}
    total = info.get("total_token_usage")
    last = info.get("last_token_usage")
    if not (total or last):
        return
    # Copies replay the same prefix, even if a later counter reset made the
    # current total smaller. A truncated file can start at a different event.
    # Keep the position within each prefix separate from the session totals.
    if "prefix" not in cursor:
        cursor["prefix"] = digest(event["timestamp"], total, last)
    sequence = cursor["sequence"] = cursor.get("sequence", 0) + 1
    session = sessions.setdefault(cursor.get("session", cursor["file"]), {})
    positions = session.setdefault("positions", {})
    if sequence <= positions.get(cursor["prefix"], 0):
        stats["codex_session_copies"] += 1
        return
    positions[cursor["prefix"]] = sequence
    previous = session.get("totals", [0] * len(FIELDS))
    if total:
        current = counts(total)
        if current == previous:
            return
        if sum(current) < sum(previous):
            # A new counter begins with the usage of the latest request.
            if not last or current != counts(last):
                return
            previous = [0] * len(FIELDS)
        delta = [max(0, x - y) for x, y in zip(current, previous)]
        session["totals"] = current
    else:
        delta = counts(last)
        session["totals"] = list(map(sum, zip(previous, delta)))
    if not cursor.get("inherited") and any(delta):
        return cursor.get("model"), delta, 1


def process(event, provider, cursor, state, stats, home):
    timestamp = event.get("timestamp")
    if not timestamp:
        return
    day = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(ZONE).date().isoformat()
    cwd = event.get("cwd") if provider == "claude" else (event.get("payload") or {}).get("cwd")
    if cwd:
        cursor["folder"] = folder_of(cwd, home)
    if provider == "codex":
        result = codex(event, cursor, state["sessions"], stats)
    elif day >= state["since"]:
        result = claude(event, state["seen"].setdefault(day, {}), stats)
    else:
        result = None
    if not result:
        return
    if day < state["since"]:
        stats["late_dropped"] += 1
        return
    model, values, messages = result
    folder = cursor.get("folder", "unknown")
    row = state["rows"].setdefault(digest(day, provider, model, folder), dict(
        day=day, provider=provider, model=model or "unknown", folder=folder, messages=0))
    row["messages"] += messages
    for field, count in zip(FIELDS, values):
        row[field] = row.get(field, 0) + count


def read_files(args, state, stats, start, home, roots):
    budget = args.get("max_bytes") or float("inf")
    for provider, directory in roots.items():
        for subdir in (["projects"] if provider == "claude" else ["sessions", "archived_sessions"]):
            for path in sorted((directory / subdir).rglob("*.jsonl")):
                try:
                    stream = path.open("rb")
                except FileNotFoundError:
                    continue
                with stream:
                    info = os.fstat(stream.fileno())
                    key = digest(provider, info.st_dev, info.st_ino)
                    cursor = state["files"].get(key, {})
                    if not cursor or info.st_size < cursor["offset"]:
                        cursor = state["files"][key] = {"file": key, "offset": 0}
                    stream.seek(cursor["offset"])
                    while stream.tell() < info.st_size:
                        if stats["bytes"] >= budget or time.monotonic() - start >= args.get("seconds", 420):
                            return False
                        raw = stream.readline()
                        if not raw.endswith(b"\n"):
                            break
                        cursor["offset"] = stream.tell()
                        stats["bytes"] += len(raw)
                        try:
                            process(json.loads(raw), provider, cursor, state, stats, home)
                        except (ValueError, TypeError, AttributeError):
                            stats["malformed"] += 1
    return True


def run(args):
    start = time.monotonic()
    home = Path(args.get("home", Path.home()))
    roots = {p: Path(args.get(p + "_home", home / ("." + p))) for p in ("claude", "codex")}
    state = args.get("state") or dict(files={}, rows={}, sessions={}, seen={}, since="")
    stats = dict(bytes=0, claude_duplicates=0, codex_session_copies=0, late_dropped=0, malformed=0)
    done = read_files(args, state, stats, start, home, roots)
    day = datetime.fromtimestamp(args.get("now", time.time()), ZONE).date().isoformat()
    closed = []
    if done:
        for key, row in list(state["rows"].items()):
            if row["day"] < day:
                closed.append(state["rows"].pop(key))
        state["since"] = day
        state["seen"] = {d: items for d, items in state["seen"].items() if d >= day}
    accounts = {}
    try:
        config = json.loads((home / ".config/limits-collector/config.json").read_text())
        for source in config["sources"]:
            provider = source["provider"]
            if provider in roots and source.get("home") and Path(source["home"]).expanduser() == roots[provider]:
                accounts[provider] = source["account"]
    except (OSError, ValueError, KeyError):
        pass
    stats["seconds"] = time.monotonic() - start
    return dict(state=state, done=done, closed=closed, accounts=accounts, stats=stats,
                today=[r for r in state["rows"].values() if r["day"] == day])


if __name__ == "__main__":
    print(json.dumps(run(json.loads(globals().get("_ARGS", "{}")))))
