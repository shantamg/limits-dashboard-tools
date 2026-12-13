#!/usr/bin/env python3
"""Limits hub: tiny stdlib HTTP server + SQLite for the AI-account limits dashboard.

Listens on a Unix socket or loopback behind an identity-aware proxy.

  POST /ingest       machine collectors, bearer token, strict schema, write-only
  GET  / /api/status dashboard, only for allowed Tailscale identities

The hub never sends anything to machines.
"""

import argparse
from datetime import datetime
import hashlib
import hmac
import json
import mimetypes
import os
import re
import socket
import socketserver
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

MAX_BODY = 16 * 1024
MAX_READINGS = 32
MIN_INGEST_INTERVAL = 10          # seconds between accepted posts per machine
HISTORY_CAP = 50_000              # rows kept in the history table
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,39}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PLAN_RE = re.compile(r"^[a-z0-9_.-]{1,24}$")
SOURCES = {"rollout", "statusline", "usage-cache", "usage-api", "none"}
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,23}$")
MAX_SCOPED = 4
STATIC_FILES = {
    "/": "index.html", "/index.html": "index.html", "/app.js": "app.js",
    "/style.css": "style.css", "/manifest.webmanifest": "manifest.webmanifest",
}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self'; style-src 'self'; "
                               "script-src 'self'; connect-src 'self'; base-uri 'none'; "
                               "frame-ancestors 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}


def log(msg):
    sys.stderr.write(msg[:300].replace("\n", " ") + "\n")
    sys.stderr.flush()


class Rejected(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


# ------------------------------------------------------------------ validation

def _exact_keys(obj, required, optional=()):
    if not isinstance(obj, dict):
        raise Rejected(400, "expected object")
    keys = set(obj)
    missing = set(required) - keys
    extra = keys - set(required) - set(optional)
    if missing or extra:
        raise Rejected(400, "bad keys: missing=%s unknown=%s" % (sorted(missing), sorted(extra)))


def _int_ts(v, now, allow_none=True, future=86400 * 40):
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise Rejected(400, "timestamp must be an integer")
    if not (1_600_000_000 <= v <= now + future):
        raise Rejected(400, "timestamp out of range")
    return v


def _window(w, now):
    if w is None:
        return None
    _exact_keys(w, ("used_percent", "resets_at"))
    p = w["used_percent"]
    if isinstance(p, bool) or not isinstance(p, (int, float)) or not (0 <= p <= 1000):
        raise Rejected(400, "used_percent out of range")
    return {"used_percent": float(p), "resets_at": _int_ts(w["resets_at"], now)}


def _scoped(items, now):
    """Per-model weekly windows (e.g. Fable). Optional; older collectors omit it."""
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > MAX_SCOPED:
        raise Rejected(400, "scoped must be a list of at most %d" % MAX_SCOPED)
    out, names = [], set()
    for item in items:
        _exact_keys(item, ("name", "used_percent", "resets_at"), ("observed_at",))
        name = item["name"]
        if not isinstance(name, str) or not MODEL_RE.match(name) or name in names:
            raise Rejected(400, "bad scoped name")
        names.add(name)
        w = _window({"used_percent": item["used_percent"], "resets_at": item["resets_at"]}, now)
        out.append(dict(name=name, observed_at=_int_ts(item.get("observed_at"), now, future=300), **w))
    return out


def _reset_snapshot(value, now):
    if not isinstance(value, dict) or set(value) != {"observed_at", "count", "details"}:
        raise Rejected(400, "bad reset snapshot")
    observed = _int_ts(value["observed_at"], now, allow_none=False, future=300)
    count, details = value["count"], value["details"]
    if type(count) is not int or not 0 <= count <= 10000:
        raise Rejected(400, "bad reset count")
    if not isinstance(details, list) or len(details) > count:
        raise Rejected(400, "bad reset details")
    for item in details:
        if not isinstance(item, dict) or set(item) != {"expires_at", "target"}:
            raise Rejected(400, "bad reset detail")
        expiry = item["expires_at"]
        if expiry is not None and (type(expiry) is not int or not 1600000000 <= expiry < 4102444800):
            raise Rejected(400, "bad reset expiry")
        if item["target"] not in ("full", "unknown"):
            raise Rejected(400, "bad reset target")
    return dict(observed_at=observed, count=count, details=details)


def validate(payload, machine, providers, now, allow_health=False):
    _exact_keys(payload, ("v", "machine", "sent_at", "collector_version", "readings"), ("login_health",))
    if payload["v"] != 1:
        raise Rejected(400, "unsupported version")
    if payload["machine"] != machine:
        raise Rejected(403, "token is not valid for that machine")
    sent = _int_ts(payload["sent_at"], now, allow_none=False, future=300)
    if abs(now - sent) > 900:
        raise Rejected(400, "clock skew too large")
    cv = payload["collector_version"]
    if not isinstance(cv, str) or not re.fullmatch(r"[0-9A-Za-z.-]{1,16}", cv):
        raise Rejected(400, "bad collector_version")
    readings = payload["readings"]
    if not isinstance(readings, list) or len(readings) > MAX_READINGS:
        raise Rejected(400, "readings must be a list of at most %d" % MAX_READINGS)
    out, seen = [], set()
    for r in readings:
        _exact_keys(r, ("provider", "account", "observed_at", "source", "plan",
                        "five_hour", "weekly", "credits"), ("scoped", "resets"))
        if r["provider"] not in providers:
            raise Rejected(400, "unknown provider")
        if not isinstance(r["account"], str) or not LABEL_RE.match(r["account"]) or "@" in r["account"]:
            raise Rejected(400, "bad account label")
        if r["source"] not in SOURCES:
            raise Rejected(400, "unknown source")
        if r["plan"] is not None and (not isinstance(r["plan"], str) or not PLAN_RE.match(r["plan"])):
            raise Rejected(400, "bad plan")
        c = r["credits"]
        if c is not None and (isinstance(c, bool) or not isinstance(c, (int, float)) or not (0 <= c < 1e9)):
            raise Rejected(400, "bad credits")
        key = (r["provider"], r["account"])
        if key in seen:
            raise Rejected(400, "duplicate account")
        seen.add(key)
        out.append({
            "provider": r["provider"], "account": r["account"],
            "observed_at": _int_ts(r["observed_at"], now, future=300),
            "source": r["source"], "plan": r["plan"],
            "five_hour": _window(r["five_hour"], now), "weekly": _window(r["weekly"], now),
            "credits": None if c is None else float(c),
            "scoped": _scoped(r.get("scoped"), now),
        })
        if "resets" in r:
            if r["provider"] != "codex":
                raise Rejected(400, "only Codex reports automatic resets")
            out[-1]["resets"] = _reset_snapshot(r["resets"], now)
    health = payload.get("login_health")
    if "login_health" in payload:
        _exact_keys(health, ("claude", "codex"))
        if not allow_health or any(v not in ("healthy", "signed-out", "unverified", "worker-stale")
                                          for v in health.values()):
            raise Rejected(400, "bad login health")
    return cv, out, health


# ------------------------------------------------------------------ storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS login_health (machine TEXT PRIMARY KEY, claude TEXT, codex TEXT);
CREATE TABLE IF NOT EXISTS machines (
  name TEXT PRIMARY KEY, last_seen INTEGER, collector_version TEXT, readings INTEGER);
CREATE TABLE IF NOT EXISTS latest (
  provider TEXT, account TEXT, machine TEXT, observed_at INTEGER, received_at INTEGER,
  source TEXT, plan TEXT, five_used REAL, five_reset INTEGER, week_used REAL,
  week_reset INTEGER, credits REAL, PRIMARY KEY (provider, account, machine));
CREATE TABLE IF NOT EXISTS reset_history (
  id INTEGER PRIMARY KEY, provider TEXT NOT NULL, account TEXT NOT NULL,
  changed_at INTEGER NOT NULL, observed_at INTEGER NOT NULL, count INTEGER NOT NULL,
  details TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS reset_history_account ON reset_history(provider, account, id);
CREATE TABLE IF NOT EXISTS history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT, account TEXT, machine TEXT,
  observed_at INTEGER, five_used REAL, five_reset INTEGER, week_used REAL,
  week_reset INTEGER, credits REAL);
"""


class Store:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        cols = {row[1] for row in self.db.execute("PRAGMA table_info(latest)")}
        if "scoped" not in cols:
            self.db.execute("ALTER TABLE latest ADD COLUMN scoped TEXT")
        self.db.execute("PRAGMA wal_autocheckpoint=200")

    def _latest_reset(self, provider, account):
        return self.db.execute(
            "SELECT id, observed_at, count, details FROM reset_history "
            "WHERE provider=? AND account=? ORDER BY id DESC LIMIT 1",
            (provider, account)).fetchone()

    def _record_reset(self, provider, account, snapshot):
        observed, count = snapshot["observed_at"], snapshot["count"]
        details = json.dumps(sorted(snapshot["details"], key=lambda d: (
            d["expires_at"] is None, d["expires_at"] or 0, d["target"])), sort_keys=True)
        previous = self._latest_reset(provider, account)
        if previous and observed < previous[1]:
            return
        if previous and previous[2:] == (count, details):
            if observed > previous[1]:
                self.db.execute("UPDATE reset_history SET observed_at=? WHERE id=?", (observed, previous[0]))
        else:
            self.db.execute(
                "INSERT INTO reset_history (provider, account, changed_at, observed_at, count, details) "
                "VALUES (?,?,?,?,?,?)", (provider, account, observed, observed, count, details))

    def edit_manual_reset(self, account, action, detail, now):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self._latest_reset("claude", account)
                details = json.loads(row[3]) if row else []
                details = [d for d in details if d["expires_at"] is None or d["expires_at"] > now]
                if action == "add" and detail not in details:
                    if len(details) >= 32:
                        raise ValueError("at most 32 resets per account")
                    details.append(detail)
                elif action == "rm" and detail in details:
                    details.remove(detail)
                else:
                    self.db.execute("COMMIT")
                    return False
                self._record_reset("claude", account, dict(observed_at=now, count=len(details), details=details))
                self.db.execute("COMMIT")
                return True
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def ingest(self, machine, version, readings, now, health=None):
        with self.lock:
            db = self.db
            db.execute("BEGIN")
            try:
                db.execute("INSERT INTO machines VALUES (?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                           "last_seen=excluded.last_seen, collector_version=excluded.collector_version, "
                           "readings=excluded.readings", (machine, now, version, len(readings)))
                if health:
                    db.execute("INSERT OR REPLACE INTO login_health VALUES (?,?,?)",
                               (machine, health["claude"], health["codex"]))
                else:
                    db.execute("DELETE FROM login_health WHERE machine=?", (machine,))
                for r in readings:
                    if "resets" in r:
                        self._record_reset(r["provider"], r["account"], r["resets"])
                    f, w = r["five_hour"] or {}, r["weekly"] or {}
                    row = (r["provider"], r["account"], machine, r["observed_at"], now, r["source"],
                           r["plan"], f.get("used_percent"), f.get("resets_at"),
                           w.get("used_percent"), w.get("resets_at"), r["credits"],
                           json.dumps(r["scoped"], separators=(",", ":")) if r["scoped"] else None)
                    prev = db.execute(
                        "SELECT observed_at, five_used, five_reset, week_used, week_reset, credits "
                        "FROM latest WHERE provider=? AND account=? AND machine=?",
                        row[:3]).fetchone()
                    if prev and prev[0] and (r["observed_at"] or 0) < prev[0]:
                        continue  # never let an older reading replace a newer one
                    db.execute("INSERT OR REPLACE INTO latest VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
                    values = (row[7], row[8], row[9], row[10], row[11])
                    if r["observed_at"] and (prev is None or tuple(prev[1:]) != values):
                        db.execute("INSERT INTO history (provider, account, machine, observed_at, "
                                   "five_used, five_reset, week_used, week_reset, credits) "
                                   "VALUES (?,?,?,?,?,?,?,?,?)", row[:4] + values)
                db.execute("DELETE FROM history WHERE id <= (SELECT MAX(id) FROM history) - ?",
                           (HISTORY_CAP,))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

    def status(self, order):
        with self.lock:
            rows = self.db.execute(
                "SELECT provider, account, machine, observed_at, received_at, source, plan, "
                "five_used, five_reset, week_used, week_reset, credits, scoped FROM latest").fetchall()
            machines = self.db.execute(
                "SELECT name, last_seen, collector_version, readings, claude, codex FROM machines "
                "LEFT JOIN login_health ON machine=name ORDER BY name"
            ).fetchall()
            resets = self.db.execute(
                "SELECT provider, account, observed_at, count, details FROM reset_history "
                "WHERE id IN (SELECT MAX(id) FROM reset_history GROUP BY provider, account)"
            ).fetchall()
        now = int(time.time())
        accounts, scoped = {}, {}
        for (prov, acct, mach, obs, recv, src, plan, fu, fr, wu, wr, cr, sc) in rows:
            key = (prov, acct)
            if sc:
                try:
                    windows = json.loads(sc)
                except ValueError:
                    windows = []
                by_name = scoped.setdefault(key, {})
                for window in windows:
                    name = window["name"]
                    previous = by_name.get(name)
                    if previous is None or (window.get("observed_at") or 0) > (previous.get("observed_at") or 0):
                        by_name[name] = dict(window, observed_at=window.get("observed_at"))
            cur = accounts.get(key)
            if cur is not None and (cur["observed_at"] or 0) >= (obs or 0):
                if not cur["plan"] and plan:
                    cur["plan"] = plan
                continue
            accounts[key] = {
                "provider": prov, "account": acct, "machine": mach if obs else None,
                "observed_at": obs, "received_at": recv, "source": src,
                "plan": plan or (cur or {}).get("plan"),
                "five_hour": None if fu is None else {"used_percent": fu, "resets_at": fr},
                "weekly": None if wu is None else {"used_percent": wu, "resets_at": wr},
                "credits": cr,
            }
        for key, a in accounts.items():
            a["scoped"] = list(scoped.get(key, {}).values())
            a["scoped_at"] = max((w["observed_at"] or 0 for w in a["scoped"]), default=0) or None
        for provider, account, observed, count, details in resets:
            key = (provider, account)
            if key not in accounts:
                accounts[key] = dict(provider=provider, account=account, observed_at=None)
            accounts[key]["resets"] = reset_status(
                accounts[key], observed, count, json.loads(details), now)
        rank = {name: i for i, name in enumerate(order)}
        provider_rank = {"claude": 0, "codex": 1, "antigravity": 2}
        ordered = sorted(accounts.values(), key=lambda a: (
            rank.get(a["account"], len(rank)), a["account"].lower(),
            provider_rank.get(a["provider"], 9), a["provider"]))
        return {
            "now": now, "accounts": ordered,
            "machines": [{"name": n, "last_seen": s, "collector_version": v, "readings": c,
                          "login_health": {"claude": cl, "codex": cx} if cl else None}
                         for (n, s, v, c, cl, cx) in machines],
        }


RESET_STALE = 6 * 3600
SCOPE_STALE = 30 * 60
RESET_NEAR_CAP = 90


def reset_status(account, observed, count, details, now):
    """Show reported counts without guessing the expiries of unlisted resets."""
    active = [d for d in details if d["expires_at"] is None or d["expires_at"] > now]
    expiries = sorted(d["expires_at"] for d in active if d["expires_at"] is not None)
    nearest = expiries[0] if expiries else None
    manual = account["provider"] == "claude"
    stale = not manual and now - observed > RESET_STALE
    warning_until = None
    reading_at = account.get("observed_at")
    if nearest is not None and nearest - now <= 48 * 3600 and not stale and reading_at:
        if now - reading_at <= RESET_STALE:
            for d in active:
                if d["expires_at"] == nearest:
                    windows = _restored_windows(account, d["target"], now)
                    if windows and all(
                        w.get("resets_at") is not None and w["resets_at"] > now
                        and w["used_percent"] < RESET_NEAR_CAP for w in windows
                    ):
                        until = nearest
                        if d["target"] == "fable":
                            until = min(until, windows[0]["observed_at"] + SCOPE_STALE)
                        warning_until = max(warning_until or 0, until)
    return dict(count=count - (len(details) - len(active)), expiries=expiries,
                expires_unused_soon=warning_until is not None, warning_until=warning_until,
                manual=manual, stale=stale, observed_at=observed,
                details_incomplete=len(details) < count)


def _restored_windows(account, target, now):
    if target == "full":
        return [account[k] for k in ("five_hour", "weekly") if account.get(k)]
    if target in ("five_hour", "weekly") and account.get(target):
        return [account[target]]
    if target == "fable":
        fable = next((w for w in account.get("scoped", []) if w["name"].lower() == "fable"), None)
        observed = fable.get("observed_at") if fable else None
        if observed is None or now - observed > SCOPE_STALE:
            return []
        return [w for w in (fable, account.get("five_hour")) if w]
    return []


def manual_resets(argv):
    ap = argparse.ArgumentParser(prog="limits resets")
    ap.add_argument("action", choices=("add", "rm"))
    ap.add_argument("account")
    ap.add_argument("provider", choices=("claude",))
    ap.add_argument("--expires", required=True, help="ISO 8601 with timezone, or never")
    ap.add_argument("--target", required=True, choices=("five_hour", "weekly", "fable", "unknown"))
    ap.add_argument("--db", default="/var/lib/limits-hub/hub.db")
    args = ap.parse_args(argv)
    if not LABEL_RE.fullmatch(args.account):
        ap.error("expected an account label")
    now = int(time.time())
    expiry = None
    if args.expires != "never":
        try:
            date = datetime.fromisoformat(args.expires.replace("Z", "+00:00"))
            if date.tzinfo is None:
                raise ValueError
            expiry = int(date.timestamp())
            if not (1600000000 <= expiry < 4102444800) or (args.action == "add" and expiry <= now):
                raise ValueError
        except (ValueError, OverflowError):
            ap.error("expected a valid expiry with timezone (future for add), or never")
    if not os.path.isfile(args.db):
        ap.error("hub database does not exist")
    store = Store(args.db)
    try:
        changed = store.edit_manual_reset(args.account, args.action,
                                         dict(expires_at=expiry, target=args.target), now)
    except ValueError as exc:
        ap.error(str(exc))
    finally:
        store.db.close()
    print("Local record updated." if changed else "Local record unchanged.")


# ------------------------------------------------------------------ HTTP

class Hub:
    def __init__(self, config_path, db_path, static_dir):
        with open(config_path) as fh:
            cfg = json.load(fh)
        self.viewers = {v.lower() for v in cfg["viewers"]}
        self.viewer_ips = set(cfg.get("viewer_ips", []))
        self.providers = set(cfg.get("providers", ["claude", "codex"]))
        self.order = cfg.get("account_order", [])
        self.machines = {}
        self.health_machines = set()
        for name, m in cfg["machines"].items():
            if not NAME_RE.match(name) or not re.fullmatch(r"[0-9a-f]{64}", m["token_sha256"]):
                raise SystemExit("bad machine entry: %s" % name)
            if m.get("login_health") is True:
                self.health_machines.add(name)
            self.machines[name] = {"hash": bytes.fromhex(m["token_sha256"]), "ips": set(m.get("ips", []))}
        self.store = Store(db_path)
        self.static_dir = static_dir
        self.last_post = {}

    def machine_for_token(self, token):
        digest = hashlib.sha256(token.encode()).digest()
        found = None
        for name, m in self.machines.items():
            if hmac.compare_digest(digest, m["hash"]):
                found = name
        return found


def client_ip(headers):
    """The tailnet address tailscale serve reports for the client (last hop)."""
    xff = headers.get("X-Forwarded-For", "")
    return xff.split(",")[-1].strip() if xff else None


class Handler(BaseHTTPRequestHandler):
    server_version = "limits-hub"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    hub = None  # set at startup

    def log_message(self, fmt, *args):  # no access log: keeps logs bounded
        pass

    def address_string(self):
        return "local"

    def _send(self, status, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, separators=(",", ":")).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _viewer_ok(self):
        login = (self.headers.get("Tailscale-User-Login") or "").strip().lower()
        if login not in self.hub.viewers:
            return False
        if self.hub.viewer_ips and client_ip(self.headers) not in self.hub.viewer_ips:
            return False
        return True

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/ingest":
            return self._send(405, {"error": "method not allowed"}, extra={"Allow": "POST"})
        if not self._viewer_ok():
            return self._send(403, "Forbidden\n", "text/plain; charset=utf-8")
        if path == "/api/status":
            status = self.hub.store.status(self.hub.order)
            status["health_machines"] = sorted(self.hub.health_machines)
            return self._send(200, status)
        name = STATIC_FILES.get(path)
        if name is None:
            return self._send(404, "Not found\n", "text/plain; charset=utf-8")
        try:
            with open(os.path.join(self.hub.static_dir, name), "rb") as fh:
                data = fh.read()
        except OSError:
            return self._send(404, "Not found\n", "text/plain; charset=utf-8")
        ctype = {"manifest.webmanifest": "application/manifest+json"}.get(
            name, mimetypes.guess_type(name)[0] or "application/octet-stream")
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self._send(200, data, ctype)

    do_HEAD = do_GET

    def do_POST(self):
        if self.path != "/ingest":
            return self._send(404, "Not found\n", "text/plain; charset=utf-8")
        try:
            machine, version, readings, health = self._ingest()
        except Rejected as exc:
            log("ingest rejected (%s): %s" % (exc.status, exc.reason))
            return self._send(exc.status, {"error": exc.reason}, extra={"Connection": "close"})
        self.hub.store.ingest(machine, version, readings, int(time.time()), health)
        self._send(200, {"ok": True, "stored": len(readings)})

    def _ingest(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or len(auth) > 200:
            raise Rejected(401, "missing token")
        machine = self.hub.machine_for_token(auth[7:].strip())
        if machine is None:
            raise Rejected(401, "invalid token")
        ips = self.hub.machines[machine]["ips"]
        if ips and client_ip(self.headers) not in ips:
            raise Rejected(403, "token used from the wrong machine")
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            raise Rejected(415, "expected application/json")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise Rejected(411, "length required")
        if length <= 0 or length > MAX_BODY:
            raise Rejected(413, "body too large")
        now = time.time()
        if now - self.hub.last_post.get(machine, 0) < MIN_INGEST_INTERVAL:
            raise Rejected(429, "too frequent")
        body = self.rfile.read(length)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise Rejected(400, "invalid json")
        version, readings, health = validate(payload, machine, self.hub.providers, int(now),
                                             machine in self.hub.health_machines)
        self.hub.last_post[machine] = now
        return machine, version, readings, health


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        sock, _ = super().get_request()
        sock.settimeout(20)
        return sock, ("local", 0)


class LocalHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["resets"]:
        return manual_resets(argv[1:])
    ap = argparse.ArgumentParser(description="limits dashboard hub")
    ap.add_argument("--config", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--static", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"))
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--socket", help="Unix socket path (recommended)")
    group.add_argument("--port", type=int, help="TCP port on 127.0.0.1 (testing)")
    args = ap.parse_args(argv)
    Handler.hub = Hub(args.config, args.db, args.static)
    if args.socket:
        try:
            os.unlink(args.socket)
        except FileNotFoundError:
            pass
        old = os.umask(0o177)
        server = UnixHTTPServer(args.socket, Handler)
        os.umask(old)
        os.chmod(args.socket, 0o600)
        where = args.socket
    else:
        server = LocalHTTPServer(("127.0.0.1", args.port), Handler)
        where = "127.0.0.1:%d" % args.port
    log("limits hub listening on %s with %d machines" % (where, len(Handler.hub.machines)))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
