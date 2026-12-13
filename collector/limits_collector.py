#!/usr/bin/env python3
"""Collect usage windows and send a dashboard update. See README.md for configuration."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import glob
import hashlib
import http.client
import json
import os
import re
import select
import socket
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "2"
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,39}$")
TAIL_BYTES = 4_000_000       # how much of each rollout file to scan from the end
ROLLOUT_FILES = 6            # newest N rollout files per Codex home
HTTP_TIMEOUT = 15
RUN_DEADLINE = 110           # collection, post and login alert all end this long after start.
USAGE_INTERVAL = 300         # seconds between Claude Code get_usage calls per home
USAGE_FAIL_BACKOFF = 1800    # wait this long after a failed get_usage call
USAGE_TIMEOUT = 45
CACHE_DIR = os.path.expanduser("~/.cache/limits-collector")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,23}$")


def _num(value):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) < 1e12 else None  # rejects NaN / absurd values


def _epoch(value):
    """Accept epoch seconds or an ISO-8601 string; return int epoch or None."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        v = float(value)
        if v > 1e11:          # milliseconds
            v /= 1000.0
        return int(v) if 1e9 < v < 1e10 else None
    if isinstance(value, str):
        try:
            s = value.strip().replace("Z", "+00:00")
            d = dt.datetime.fromisoformat(s)
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            return int(d.timestamp())
        except ValueError:
            return None
    return None


def _window(used, resets):
    used = _num(used)
    resets = _epoch(resets)
    if used is None:
        return None
    return {"used_percent": round(max(0.0, min(used, 1000.0)), 2), "resets_at": resets}


def _plan(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,24}", value):
        return value.lower()
    return None


# ---------------------------------------------------------------- Codex

def _rollout_files(home):
    root = os.path.join(home, "sessions")
    found = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if name.startswith("rollout-") and name.endswith(".jsonl"):
                path = os.path.join(dirpath, name)
                try:
                    found.append((os.stat(path).st_mtime, path))
                except OSError:
                    pass
    found.sort(reverse=True)
    return [p for _m, p in found[:ROLLOUT_FILES]]


def _last_token_count(path):
    """Newest token_count event with rate_limits in one rollout file."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - TAIL_BYTES))
            data = fh.read()
    except OSError:
        return None
    for line in reversed(data.split(b"\n")):
        if b'"token_count"' not in line or b'"rate_limits"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        payload = event.get("payload") or {}
        limits = payload.get("rate_limits")
        if payload.get("type") == "token_count" and isinstance(limits, dict):
            return _epoch(event.get("timestamp")), limits
    return None


def _read_codex_rollouts(home):
    best = None
    for path in _rollout_files(home):
        found = _last_token_count(path)
        if found and found[0] and (best is None or found[0] > best[0]):
            best = found
    if best is None:
        return None
    observed, limits = best
    reading = {"observed_at": observed, "source": "rollout",
               "plan": _plan(limits.get("plan_type")),
               "five_hour": None, "weekly": None, "credits": None, "scoped": []}
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if not isinstance(w, dict):
            continue
        minutes = _num(w.get("window_minutes"))
        win = _window(w.get("used_percent"), w.get("resets_at"))
        if win is None or minutes is None:
            continue
        if minutes == 300:
            reading["five_hour"] = win
        elif minutes == 10080:
            reading["weekly"] = win
    credits = limits.get("credits")
    if isinstance(credits, dict) and not credits.get("unlimited"):
        bal = _num(credits.get("balance"))
        if bal is not None and credits.get("has_credits", True):
            reading["credits"] = round(bal, 2)
    return reading


def _codex_bin(config):
    configured = config.get("codex_bin")
    if configured:
        return os.path.expanduser(configured)
    extra = ["~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"]
    # User installs first: services get a minimal PATH that may hold an outdated system copy.
    path = os.pathsep.join([os.path.expanduser(d) for d in extra] + [os.environ.get("PATH", "")])
    return shutil.which("codex", path=path)


def _codex_rate_limits(codex, home):
    """Ask `codex app-server` for account/rateLimits/read (no thread, no model call)."""
    env = dict(os.environ)
    env.pop("CODEX_HOME", None)
    if os.path.realpath(home) != os.path.realpath(os.path.expanduser("~/.codex")):
        env["CODEX_HOME"] = home
    os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
    proc = subprocess.Popen([codex, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, cwd=CACHE_DIR, env=env)
    try:
        for msg in ({"id": 1, "method": "initialize",
                     "params": {"clientInfo": {"name": "limits-collector", "version": VERSION}}},
                    {"method": "initialized"},
                    {"id": 2, "method": "account/rateLimits/read"}):
            proc.stdin.write((json.dumps(msg) + "\n").encode())
        proc.stdin.flush()
        deadline = time.time() + USAGE_TIMEOUT
        while time.time() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], 1)
            if not ready:
                continue
            line = proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == 2:
                return msg.get("result")
        return None
    finally:
        proc.kill()
        proc.wait(timeout=10)


def _codex_resets(result, now):
    summary = result.get("rateLimitResetCredits")
    if not isinstance(summary, dict):
        return None
    count = summary.get("availableCount")
    if type(count) is not int or not 0 <= count <= 10000:
        return None
    credits = summary.get("credits")
    details = []
    for credit in credits if isinstance(credits, list) else []:
        if not isinstance(credit, dict) or credit.get("status") != "available":
            continue
        if "expiresAt" not in credit:
            continue
        expiry = credit["expiresAt"]
        if expiry is not None and (type(expiry) is not int or not 1600000000 <= expiry < 4102444800):
            continue
        target = "full" if credit.get("resetType") == "codexRateLimits" else "unknown"
        details.append({"expires_at": expiry, "target": target})
    details.sort(key=lambda d: (d["expires_at"] is None, d["expires_at"] or 0, d["target"]))
    return {"observed_at": now, "count": count, "details": details[:count]}


def _codex_server_reading(result, now):
    rl = (result or {}).get("rateLimits")
    if not isinstance(rl, dict):
        return None
    reading = {"observed_at": now, "source": "usage-api", "plan": _plan(rl.get("planType")),
               "five_hour": None, "weekly": None, "credits": None, "scoped": []}
    for key in ("primary", "secondary"):
        w = rl.get(key)
        if not isinstance(w, dict):
            continue
        minutes, win = _num(w.get("windowDurationMins")), _window(w.get("usedPercent"), w.get("resetsAt"))
        if win and minutes == 300:
            reading["five_hour"] = win
        elif win and minutes == 10080:
            reading["weekly"] = win
    credits = rl.get("credits")
    if isinstance(credits, dict) and credits.get("hasCredits") and not credits.get("unlimited"):
        bal = _num(credits.get("balance"))
        if bal is not None:
            reading["credits"] = round(bal, 2)
    resets = _codex_resets(result, now)
    if resets is not None:
        reading["resets"] = resets
    # Extra per-model limits (e.g. a separate model bucket) show as their own weekly bars.
    for lid, other in sorted(((result or {}).get("rateLimitsByLimitId") or {}).items()):
        if lid == rl.get("limitId") or not isinstance(other, dict):
            continue
        name = other.get("limitName") or lid
        w = other.get("primary") or {}
        win = _window(w.get("usedPercent"), w.get("resetsAt"))
        if isinstance(name, str) and MODEL_RE.match(name) and win:
            reading["scoped"].append(dict(name=name, **win))
    reading["scoped"] = reading["scoped"][:4]
    if reading["five_hour"] is None and reading["weekly"] is None and resets is None:
        return None
    return reading


def _cache_path(kind, home):
    key = hashlib.sha256(os.path.realpath(home).encode()).hexdigest()[:16]
    return os.path.join(CACHE_DIR, "%s-usage-%s.json" % (kind, key))


def _cached_call(kind, home, config, fetch):
    """Run fetch() at most every <kind>_usage_interval seconds per home; cache the reading."""
    cache_path = _cache_path(kind, home)
    cached = _read_json(cache_path, 65_536) or {}
    now = int(time.time())
    interval = int(config.get("%s_usage_interval" % kind, USAGE_INTERVAL))
    reading = cached.get("reading")
    if now - int(cached.get("tried_at", 0)) < (interval if reading else USAGE_FAIL_BACKOFF):
        return reading
    try:
        fresh = fetch(now)
    except (OSError, subprocess.SubprocessError, ValueError):
        fresh = None
    if fresh is None and reading and now - (reading.get("observed_at") or 0) > 86400:
        reading = None                     # don't keep showing day-old server numbers
    try:
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        tmp = cache_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"tried_at": now, "reading": fresh or reading}, fh)
        os.replace(tmp, cache_path)
    except OSError:
        pass
    return fresh or reading


def _observed_scopes(reading):
    # Stamp the scopes before combining this source with any other reading.
    return [dict(scope, observed_at=reading["observed_at"]) for scope in reading.get("scoped", [])]


def read_codex(home, config=None):
    config = config or {}
    local = _read_codex_rollouts(home)
    server = None
    if config.get("codex_usage") is not False:
        codex = _codex_bin(config)
        if codex:
            server = _cached_call("codex", home, config,
                                  lambda now: _codex_server_reading(_codex_rate_limits(codex, home), now))
    options = [r for r in (local, server) if r]
    if not options:
        return None
    best = dict(max(options, key=lambda r: r["observed_at"]))
    best["scoped"] = _observed_scopes(best)
    if server and "resets" in server:
        best["resets"] = server["resets"]
    return best


# ---------------------------------------------------------------- Claude

SNAPSHOT_NAME = "limits-snapshot.json"


def _read_json(path, limit):
    try:
        with open(path, "rb") as fh:
            data = fh.read(limit + 1)
    except OSError:
        return None
    if len(data) > limit:
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


def _claude_snapshot(home):
    """Written by the status-line script from Claude Code's own rate_limits JSON."""
    snap = _read_json(os.path.join(home, SNAPSHOT_NAME), 16_384)
    if not isinstance(snap, dict):
        return None
    rl = snap.get("rate_limits") or {}
    fh, sd = rl.get("five_hour") or {}, rl.get("seven_day") or {}
    reading = {"observed_at": _epoch(snap.get("written_at")), "source": "statusline",
               "plan": _plan(snap.get("subscription_type")),
               "five_hour": _window(fh.get("used_percentage"), fh.get("resets_at")),
               "weekly": _window(sd.get("used_percentage"), sd.get("resets_at")),
               "credits": None}
    if reading["observed_at"] is None or (reading["five_hour"] is None and reading["weekly"] is None):
        return None
    return reading


def _claude_usage_cache(home):
    """Claude Code's own cached /usage result in .claude.json (no credentials involved).

    The default config dir keeps .claude.json beside it (~/.claude.json); a custom
    CLAUDE_CONFIG_DIR keeps it inside. Only the cachedUsageUtilization numbers are used.
    """
    candidates = [os.path.join(home, ".claude.json")]
    if os.path.basename(os.path.normpath(home)) == ".claude":
        candidates.insert(0, os.path.join(os.path.dirname(os.path.normpath(home)), ".claude.json"))
    for path in candidates:
        state = _read_json(path, 20_000_000)
        if not isinstance(state, dict):
            continue
        cache = state.get("cachedUsageUtilization")
        if not isinstance(cache, dict):
            continue
        util = cache.get("utilization") or {}
        fh, sd = util.get("five_hour") or {}, util.get("seven_day") or {}
        reading = {"observed_at": _epoch(cache.get("fetchedAtMs")), "source": "usage-cache",
                   "plan": None,
                   "five_hour": _window(fh.get("utilization"), fh.get("resets_at")),
                   "weekly": _window(sd.get("utilization"), sd.get("resets_at")),
                   "credits": None}
        if reading["observed_at"] and (reading["five_hour"] or reading["weekly"]):
            return reading
    return None


def _claude_bin(config):
    configured = config.get("claude_bin")
    if configured:
        return os.path.expanduser(configured)
    extra = ["~/.local/bin", "~/.claude/local", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"]
    # User installs first: services get a minimal PATH that may hold an outdated system copy.
    path = os.pathsep.join([os.path.expanduser(d) for d in extra] + [os.environ.get("PATH", "")])
    return shutil.which("claude", path=path)


def _usage_request(claude, home):
    """Ask Claude Code itself for the account's plan usage (its SDK get_usage request).

    Claude Code makes the call with its own sign-in, exactly as /usage does; this
    script never sees a credential. No prompt is sent, so no model is called and no
    usage is spent. Hooks, plugins, MCP servers and session files are all off.
    """
    env = dict(os.environ)
    env["DISABLE_AUTOUPDATER"] = "1"
    env.pop("CLAUDE_CONFIG_DIR", None)
    default = os.path.realpath(os.path.expanduser("~/.claude"))
    if os.path.realpath(home) != default:
        env["CLAUDE_CONFIG_DIR"] = home
    lines = [
        {"type": "control_request", "request_id": "init", "request": {"subtype": "initialize"}},
        {"type": "control_request", "request_id": "usage",
         "request": {"subtype": "get_usage", "skip_behaviors": True}},
    ]
    os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
    proc = subprocess.run(
        [claude, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
         "--verbose", "--no-session-persistence", "--setting-sources", "",
         "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--no-chrome"],
        input="".join(json.dumps(x) + "\n" for x in lines).encode(),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=CACHE_DIR, env=env,
        timeout=USAGE_TIMEOUT)
    for line in proc.stdout.split(b"\n"):
        if b'"usage"' not in line or b"control_response" not in line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        resp = (msg.get("response") or {})
        if resp.get("request_id") == "usage" and resp.get("subtype") == "success":
            return resp.get("response") or {}
    return None


def _usage_reading(answer, now):
    rl = answer.get("rate_limits") if isinstance(answer, dict) else None
    if not isinstance(rl, dict):
        return None
    fh, sd = rl.get("five_hour") or {}, rl.get("seven_day") or {}
    scoped = []
    for m in rl.get("model_scoped") or []:
        if not isinstance(m, dict):
            continue
        name = m.get("display_name")
        win = _window(m.get("utilization"), m.get("resets_at"))
        if isinstance(name, str) and MODEL_RE.match(name) and win:
            scoped.append(dict(name=name, **win))
    reading = {"observed_at": now, "source": "usage-api",
               "plan": _plan(answer.get("subscription_type")),
               "five_hour": _window(fh.get("utilization"), fh.get("resets_at")),
               "weekly": _window(sd.get("utilization"), sd.get("resets_at")),
               "credits": None, "scoped": scoped[:4]}
    if reading["five_hour"] is None and reading["weekly"] is None and not scoped:
        return None
    return reading


def _claude_usage_api(home, config):
    """Server-side numbers (incl. per-model weekly limits such as Fable), cached per home."""
    if config.get("claude_usage") is False:
        return None
    claude = _claude_bin(config)
    if not claude:
        return None
    return _cached_call("claude", home, config,
                        lambda now: _usage_reading(_usage_request(claude, home), now))


def read_claude(home, config=None):
    api = _claude_usage_api(home, config or {})
    options = [r for r in (_claude_snapshot(home), _claude_usage_cache(home), api) if r]
    if not options:
        return None
    best = dict(max(options, key=lambda r: r["observed_at"]))
    if api and best["source"] == "usage-cache" and best["observed_at"] - api["observed_at"] < 120:
        best = dict(api)   # that cache entry was written by our own get_usage call
    best["scoped"] = _observed_scopes(api) if api else []
    if api and best is not api and not best.get("plan"):
        best["plan"] = api.get("plan")
    return best


# ---------------------------------------------------------------- Antigravity

def _agy_bin(config):
    configured = config.get("agy_bin")
    if configured:
        return os.path.expanduser(configured)
    extra = ["~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"]
    # User installs first: services get a minimal PATH that may hold an outdated system copy.
    path = os.pathsep.join([os.path.expanduser(d) for d in extra] + [os.environ.get("PATH", "")])
    return shutil.which("agy", path=path)


def _agy_reading(answer, now):
    """Map `agy -p /usage --output-format json` groups to per-group weekly windows."""
    data = ((answer or {}).get("command") or {}).get("data") or {}
    scoped = []
    for group in data.get("groups") or []:
        if not isinstance(group, dict):
            continue
        name = re.sub(r"\s+models?$", "", str(group.get("name", "")), flags=re.I).strip()
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict) or bucket.get("window") != "weekly":
                continue
            left = _num(bucket.get("remaining_fraction"))
            win = _window(None if left is None else (1.0 - left) * 100.0, bucket.get("reset_time"))
            if win and MODEL_RE.match(name) and name not in {s["name"] for s in scoped}:
                scoped.append(dict(name=name, **win))
    if not scoped:
        return None
    return {"observed_at": now, "source": "usage-api", "plan": None,
            "five_hour": None, "weekly": None, "credits": None, "scoped": scoped[:4]}


def _agy_usage(agy, now):
    os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
    proc = subprocess.run([agy, "-p", "/usage", "--output-format", "json"],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, cwd=CACHE_DIR, timeout=USAGE_TIMEOUT)
    return _agy_reading(json.loads(proc.stdout.decode("utf-8", "replace") or "null"), now)


def read_antigravity(home, config=None):
    """Antigravity CLI quota via its own `/usage` command (no prompt, no tokens used)."""
    config = config or {}
    agy = _agy_bin(config)
    if not agy:
        return None
    reading = _cached_call("agy", home, config, lambda now: _agy_usage(agy, now))
    return dict(reading, scoped=_observed_scopes(reading)) if reading else None


READERS = {"codex": read_codex, "claude": read_claude, "antigravity": read_antigravity}


# ---------------------------------------------------------------- sources

def _ai_account_sources():
    """Derive labels from ~/.config/ai-accounts profile directories (never auth files).

    A directory ~/.config/ai-accounts/accounts/<key>/<provider> belongs to the profile
    whose own key is <key>; default homes (~/.claude, ~/.codex) are "Personal".
    """
    base = os.path.expanduser("~/.config/ai-accounts")
    labels = {}
    for path in sorted(glob.glob(os.path.join(base, "profiles", "*.json"))):
        prof = _read_json(path, 4096)
        if isinstance(prof, dict) and isinstance(prof.get("label"), str):
            labels[os.path.basename(path)[:-5]] = prof["label"]
    sources = []
    for key, label in labels.items():
        for provider in ("claude", "codex"):
            home = os.path.join(base, "accounts", key, provider)
            if os.path.isdir(home):
                sources.append({"provider": provider, "account": label, "home": home})
    return sources


def _expand(source):
    if "home" in source:
        return [os.path.expanduser(source["home"])]
    pattern = os.path.expanduser(source.get("glob", ""))
    max_age = float(source.get("max_age_days", 8)) * 86400
    now = time.time()
    homes = []
    for path in glob.glob(pattern):
        try:
            if os.path.isdir(path) and now - os.stat(path).st_mtime <= max_age:
                homes.append(path)
        except OSError:
            pass
    return homes


def login_health(provider, config, now):
    home = os.path.expanduser("~/." + provider)
    try:
        if provider == "claude":
            result = subprocess.run([_claude_bin(config), "auth", "status", "--json"],
                                    capture_output=True, timeout=10,
                                    env=dict(os.environ, CLAUDE_CONFIG_DIR=home))
            logged_in = json.loads(result.stdout).get("loggedIn")
            if logged_in is False:
                return "signed-out"
            if logged_in is not True or result.returncode:
                return "unverified"
        else:
            result = subprocess.run([_codex_bin(config), "login", "status"],
                                    capture_output=True, timeout=10,
                                    env=dict(os.environ, CODEX_HOME=home))
            if b"not logged in" in (result.stderr + result.stdout).lower():
                return "signed-out"  # codex can say so and still exit 0
            if result.returncode:
                return "unverified"
        cached = _read_json(_cache_path(provider, home), 65536) or {}
        observed = (cached.get("reading") or {}).get("observed_at") or 0
        if now - observed > 900:
            return "unverified"
        filename = ".credentials.json" if provider == "claude" else "auth.json"
        directory = config.get("projected_login_dir")
        if not directory:
            return "healthy"
        projected = os.path.join(os.path.expanduser(directory), "." + provider, filename)
        try:
            updated = os.stat(projected).st_mtime
        except OSError:
            return "worker-stale"
        if now - updated > 180:
            return "worker-stale"
    except (OSError, TypeError, ValueError, AttributeError, subprocess.SubprocessError):
        return "unverified"
    return "healthy"


# Optional per-provider alerts through an external desk command.
LOGIN_PROBLEMS = {  # state: (title, detail)
    "signed-out": ("signed out", "is signed out"),
    "unverified": ("unverified", "has gone 15 minutes without a verified login, or its status check failed"),
    "worker-stale": ("stale worker copy", "has a stale worker login copy"),
}
ALERT_OPEN_AFTER = 180       # the same bad state this long before an ask opens (or is rewritten)
ALERT_CLEAR_AFTER = 300      # healthy this long before the ask is withdrawn
ALERT_FLAP_WINDOW = 1800     # no new ask this soon after the last one ended
ALERT_MAX_GAP = 150          # a longer gap between runs breaks a streak
ALERT_STATE = os.path.join(CACHE_DIR, "login-alert-{machine}.json")


def login_question(provider, state, machine="collector"):
    name = provider.capitalize()
    remedy = "run claude, then enter /login" if provider == "claude" else "run codex login"
    if state == "worker-stale":
        remedy = "check the worker login projection"
    title, detail = LOGIN_PROBLEMS[state]
    return ("%s %s login: %s\n"
            "The limits collector on %s reports that its %s login %s. On the reporting machine, "
            "%s. This ask is withdrawn after five healthy minutes."
            % (machine, name, title, machine, name, detail, remedy))


_ALERT_FIELDS = {"state": str, "since": (int, float), "last": (int, float), "ended": (int, float),
                 "open": str, "asked": str}


def _alert_state_ok(state):
    return isinstance(state, dict) and all(
        provider in ("claude", "codex") and isinstance(p, dict) and all(
            k in _ALERT_FIELDS and isinstance(v, _ALERT_FIELDS[k]) and not isinstance(v, bool)
            for k, v in p.items())
        for provider, p in state.items())


def _login_key(machine, provider, now):
    return "login-%s-%s-%s" % (machine, provider, time.strftime("%Y%m%dt%H%Mz", time.gmtime(now)))


def _open_login_asks(machine, provider, ask):
    """(ok, keys): the open asks whose key has exactly the form _login_key makes, oldest
    first; (False, error) when `desk ask --list` fails."""
    ok, out = ask(["--list"])
    if not ok:
        return False, out
    key_re = re.compile(r"(login-%s-%s-[0-9]{8}t[0-9]{4}z): " % (re.escape(machine), provider))
    return True, sorted({m.group(1) for m in map(key_re.match, out.splitlines()) if m})


def login_alert_step(health, now, state, ask, log, save=lambda state: None, machine="collector"):
    """Advance each provider's alert by one observation and return the new state.

    state[provider] = {"state", "since", "last"} (the current streak), "open" (the open ask's
    key, saved before `desk ask` runs so a retry reuses it), "asked" (the state that ask
    describes) and "ended" (when the last ask ended). ask(args, question) runs `desk ask` and
    returns (ok, output); save(state) persists the state."""
    if not _alert_state_ok(state):
        log("login alert: state has the wrong shape, starting over")
        state = {}
    state = dict(state)
    for provider in ("claude", "codex"):
        s = health.get(provider)
        if s is None:
            continue
        p = dict(state.get(provider) or {})
        if "open" in p and not re.fullmatch(
                r"login-%s-%s-[0-9]{8}t[0-9]{4}z" % (re.escape(machine), provider), p["open"]):
            p = {}
        last = p.get("last", 0)
        if p.get("state") != s or now < last or now - last > ALERT_MAX_GAP:
            p["state"], p["since"] = s, now
        p["last"] = now
        held = now - p["since"]
        key = p.get("open")
        if s in LOGIN_PROBLEMS and held >= ALERT_OPEN_AFTER and p.get("asked") != s:
            if key is None and now - p.get("ended", -ALERT_FLAP_WINDOW) < ALERT_FLAP_WINDOW:
                state[provider] = p
                continue  # a flap: the last ask ended under 30 minutes ago
            verb = "rewrote" if "asked" in p else "opened"
            if key is None:  # adopt an ask a lost or older state left open, never open a second
                listed, found = _open_login_asks(machine, provider, ask)
                if not listed:
                    log("login alert: desk ask --list failed, retrying next run: %s" % _last_line(found))
                    state[provider] = p
                    continue
                for extra in found[:-1]:
                    _withdraw(ask, log, provider, extra, "superseded by the newer %s" % found[-1])
                key = found[-1] if found else _login_key(machine, provider, now)
                verb = "adopted and rewrote" if found else "opened"
                p["open"] = key
                state[provider] = p
                save(state)
            ok, err = ask(["--key", key, "--priority", "1",
                           "--reason", "down: %s %s login %s" % (machine, provider, s)],
                          login_question(provider, s, machine))
            if ok:
                p["asked"] = s
                log("login alert: %s %s ask %s (%s)" % (verb, provider, key, s))
            elif "was closed" in err:  # the owner answered it while it was open
                p.pop("open"), p.pop("asked", None)
                p["ended"] = now
                log("login alert: %s ask %s was closed by the owner" % (provider, key))
            else:
                log("login alert: desk ask %s failed, retrying next run: %s" % (key, _last_line(err)))
        elif s == "healthy" and key and held >= ALERT_CLEAR_AFTER:
            stamp = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now))
            ended = _withdraw(ask, log, provider, key,
                              "%s %s login healthy for five minutes at %s" % (machine, provider, stamp))
            if ended == "never opened":  # every `desk ask --key` for it failed: no incident to space
                p.pop("open"), p.pop("asked", None)
            elif ended:
                p.pop("open"), p.pop("asked", None)
                p["ended"] = now
        state[provider] = p
    return state


def _withdraw(ask, log, provider, key, reason):
    """Withdraw one ask. Returns "withdrew", "already closed" (the owner closed it first),
    "never opened" (desk has no such ask) or None (desk failed; retry next run)."""
    ok, err = ask(["--withdraw", key, "--reason", reason])
    if ok:
        log("login alert: withdrew %s ask %s (%s)" % (provider, key, reason))
        return "withdrew"
    if "already" in err:
        log("login alert: %s ask %s was already closed" % (provider, key))
        return "already closed"
    if "no ask" in err:
        log("login alert: %s ask %s was never opened, nothing to withdraw" % (provider, key))
        return "never opened"
    log("login alert: desk ask --withdraw %s failed, retrying next run: %s" % (key, _last_line(err)))
    return None


def _last_line(text):
    lines = [l for l in (text or "").strip().splitlines() if l.strip()]
    return lines[-1][:200] if lines else "no output"


def desk_asker(alert_config, deadline=None):
    """ask(args, question) runs `desk ask` in the desk. Each call gets the configured timeout,
    cut to what is left before `deadline` (a time.monotonic() value); none runs after it."""
    desk = os.path.expanduser(alert_config.get("desk", ""))
    desk_bin = os.path.expanduser(alert_config.get("desk_bin", "~/.local/bin/desk"))

    def ask(args, question=""):
        timeout = alert_config.get("timeout", 30)
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout < 1:
                return False, "no time left in this run"
        if not os.path.isdir(desk):
            return False, "desk not found: %s" % desk
        try:
            path = os.pathsep.join([os.path.expanduser("~/.local/bin"), os.environ.get("PATH", "")])
            result = subprocess.run([desk_bin, "ask"] + args, cwd=desk, input=question, text=True,
                                    capture_output=True, timeout=timeout, env=dict(os.environ, PATH=path))
        except (OSError, subprocess.SubprocessError) as exc:
            return False, "could not run %s: %s" % (desk_bin, exc.__class__.__name__)
        return result.returncode == 0, result.stderr + result.stdout
    return ask


def run_login_alert(config, health, now, state_path=None, ask=None, deadline=None):
    """One alert pass; never raises, so the collector always reaches its post."""
    try:
        machine = config["machine"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", machine):
            raise ValueError("invalid alert machine")
        state_path = state_path or ALERT_STATE.format(machine=machine)
        state = _read_json(state_path, 65_536)
        state = {} if state is None else state

        def save(state):
            os.makedirs(os.path.dirname(state_path), mode=0o700, exist_ok=True)
            tmp = state_path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(state, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, state_path)

        save(login_alert_step(health, now, state, ask or desk_asker(config["login_alert"], deadline),
                              lambda msg: print(msg, file=sys.stderr), save, machine))
    except Exception as exc:  # noqa: BLE001 - an alert bug must not stop the usage report
        print("login alert failed: %s" % exc.__class__.__name__, file=sys.stderr)


def collect(config):
    sources = list(config.get("sources", []))
    if config.get("ai_accounts"):
        known = {(s["provider"], os.path.realpath(os.path.expanduser(s["home"])))
                 for s in sources if "home" in s}
        for s in _ai_account_sources():
            if (s["provider"], os.path.realpath(s["home"])) not in known:
                sources.append(s)
    merged, resets = {}, {}
    for source in sources:
        provider, account = source.get("provider"), source.get("account")
        reader = READERS.get(provider)
        if reader is None or not isinstance(account, str) or not LABEL_RE.match(account):
            continue
        key = (provider, account)
        merged.setdefault(key, None)
        # Server checks only for fixed homes, never for every directory a glob matches.
        cfg = config if "home" in source else dict(config, codex_usage=False, claude_usage=False)
        for home in _expand(source):
            if not os.path.isdir(home):
                continue
            try:
                reading = reader(home, cfg)
            except Exception:  # one broken home must not stop the others
                reading = None
            snapshot = (reading or {}).get("resets")
            if snapshot and snapshot["observed_at"] > resets.get(key, {}).get("observed_at", 0):
                resets[key] = snapshot
            if reading and (merged[key] is None or reading["observed_at"] > merged[key]["observed_at"]):
                merged[key] = reading
    readings = []
    for (provider, account), r in sorted(merged.items()):
        if r is None:
            r = {"observed_at": None, "source": "none", "plan": None,
                 "five_hour": None, "weekly": None, "credits": None, "scoped": []}
        r.setdefault("scoped", [])
        entry = dict(provider=provider, account=account, **r)
        if (provider, account) in resets:
            entry["resets"] = resets[provider, account]
        readings.append(entry)
    payload = {"v": 1, "machine": config["machine"], "sent_at": int(time.time()),
            "collector_version": VERSION, "readings": readings[:32]}
    if config.get("login_health"):
        payload["login_health"] = {p: login_health(p, config, payload["sent_at"])
                                   for p in ("claude", "codex")}
    return payload


def write_quota_snapshot(config, dashboard):
    path = os.path.expanduser(config["quota_snapshot"])
    existing = {(r["account"], r["provider"]): r for r in dashboard["readings"]}
    aliases = {(s["provider"], s["home"]): s["account"] for s in config["sources"] if "home" in s}

    def read(source):
        alias = aliases.get((source["provider"], source["home"]))
        prior = existing.get((alias, source["provider"]))
        if prior is not None:
            return dict(prior, account=source["account"])
        options = dict(config, sources=[source], ai_accounts=False, login_health=False)
        return collect(options)["readings"][0]

    rows = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        readings = list(pool.map(read, config["quota_sources"]))
    for reading in readings:
        row = {key: reading[key] for key in ("account", "provider", "observed_at")}
        for key in ("five_hour", "weekly"):
            window = reading[key]
            row[key] = {field: window[field] for field in ("used_percent", "resets_at")} if window else None
        if reading.get("scoped"):
            row["scoped"] = [
                {field: window.get(field) for field in ("name", "used_percent", "resets_at", "observed_at")}
                for window in reading["scoped"]
            ]
        if reading.get("resets") is not None:
            # Banked resets include count, expiries, scope.
            row["resets"] = reading["resets"]
        rows.append(row)
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as fh:
        tmp = fh.name
        try:
            json.dump({"readings": rows}, fh)
            fh.close()
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def post(config, payload, timeout=HTTP_TIMEOUT):
    token_path = os.path.expanduser(config.get("token_file", "~/.config/limits-collector/token"))
    with open(token_path) as fh:
        token = fh.read().strip()
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token,
               "User-Agent": "limits-collector/" + VERSION}
    ctx = ssl.create_default_context()
    hub_ip = config.get("hub_ip")
    if hub_ip:
        # Machines without Tailscale DNS: connect to the hub's tailnet IP but still
        # Keep the configured hostname for TLS verification.
        url = urllib.parse.urlsplit(config["hub_url"])
        if url.scheme != "https":
            raise OSError("hub_ip requires an https hub_url")
        conn = http.client.HTTPSConnection(url.hostname, url.port or 443,
                                           timeout=timeout, context=ctx)
        raw = socket.create_connection((hub_ip, url.port or 443), timeout=timeout)
        conn.sock = ctx.wrap_socket(raw, server_hostname=url.hostname)
        try:
            conn.request("POST", url.path or "/", body=body, headers=headers)
            resp = conn.getresponse()
            text = resp.read(512).decode("utf-8", "replace")
        finally:
            conn.close()
        if resp.status >= 400:
            raise urllib.error.HTTPError(config["hub_url"], resp.status, text, resp.headers, None)
        return resp.status, text
    req = urllib.request.Request(config["hub_url"], data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.status, resp.read(512).decode("utf-8", "replace")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default="~/.config/limits-collector/config.json")
    ap.add_argument("--dry-run", action="store_true", help="print the payload, don't send")
    ap.add_argument("--verbose", action="store_true", help="also report successful sends")
    ap.add_argument("--log", help="append errors to this file (kept under 256 KB)")
    args = ap.parse_args(argv)
    deadline = time.monotonic() + RUN_DEADLINE
    if args.log:
        _open_log(os.path.expanduser(args.log))
    with open(os.path.expanduser(args.config)) as fh:
        config = json.load(fh)
    payload = collect(config)
    if args.dry_run:
        print(json.dumps(payload, indent=1))
        return 0
    rc = 1
    try:  # the usage report first: a slow desk must never cost it
        status, text = post(config, payload, max(1, min(HTTP_TIMEOUT, deadline - time.monotonic())))
        rc = 0
    except urllib.error.HTTPError as exc:
        detail = exc.read(200).decode("utf-8", "replace") if exc.fp else exc.msg
        print("hub rejected payload: %s %s" % (exc.code, detail), file=sys.stderr)
    except (OSError, urllib.error.URLError) as exc:
        print("could not reach hub: %s" % exc, file=sys.stderr)
    if rc == 0 and args.verbose:
        print("sent %d readings: %s %s" % (len(payload["readings"]), status, text.strip()))
    if config.get("quota_snapshot"):
        try:
            write_quota_snapshot(config, payload)
        except OSError:
            print("could not write local quota snapshot", file=sys.stderr)
            rc = 1
    if config.get("login_alert") and payload.get("login_health"):
        run_login_alert(config, payload["login_health"], payload["sent_at"], deadline=deadline)
    return rc


def _open_log(path, cap=256 * 1024):
    """Send stderr to a small self-rotating file (launchd has no log rotation)."""
    try:
        if os.path.getsize(path) > cap:
            os.replace(path, path + ".1")
    except OSError:
        pass
    handle = open(path, "a")
    sys.stderr = _Stamped(handle)


class _Stamped:
    def __init__(self, handle):
        self.handle = handle

    def write(self, text):
        if text.strip():
            self.handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text.rstrip("\n") + "\n")
            self.handle.flush()

    def flush(self):
        self.handle.flush()


if __name__ == "__main__":
    sys.exit(main())
