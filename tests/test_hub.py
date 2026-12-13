"""Hub tests: viewer auth, ingest auth and strict validation. Run: python3 -m unittest -v"""
import hashlib
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "hub"))
sys.path.insert(0, os.path.join(ROOT, "collector"))
import limits_hub  # noqa: E402
import limits_collector  # noqa: E402

TOKEN = "test-token-node-a"
TEAM = "test-token-team"
VIEWER = {"Tailscale-User-Login": "viewer1@example.invalid", "X-Forwarded-For": "192.0.2.1"}


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


class HubTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cfg = {"viewers": ["viewer1@example.invalid"], "viewer_ips": ["192.0.2.1", "192.0.2.2"],
               "account_order": ["Personal", "Team"],
               "machines": {"node-a": {"token_sha256": sha(TOKEN), "ips": ["192.0.2.1"]},
                            "node-b": {"token_sha256": sha("other"), "ips": ["192.0.2.3"]},
                            "team-node": {"token_sha256": sha(TEAM), "login_health": True, "ips": ["192.0.2.4"]}}}
        path = os.path.join(cls.tmp, "config.json")
        with open(path, "w") as fh:
            json.dump(cfg, fh)
        limits_hub.Handler.hub = limits_hub.Hub(path, os.path.join(cls.tmp, "hub.db"),
                                                os.path.join(ROOT, "hub", "static"))
        cls.server = limits_hub.LocalHTTPServer(("127.0.0.1", 0), limits_hub.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        limits_hub.Handler.hub.last_post.clear()

    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def payload(self, **over):
        p = {"v": 1, "machine": "node-a", "sent_at": int(time.time()), "collector_version": "1",
             "readings": [{"provider": "codex", "account": "Personal", "observed_at": int(time.time()) - 5,
                           "source": "rollout", "plan": "pro", "five_hour": None,
                           "weekly": {"used_percent": 3.0, "resets_at": int(time.time()) + 3600},
                           "credits": 62500.0}]}
        p.update(over)
        return p

    def ingest(self, payload, token=TOKEN, ip="192.0.2.1", raw=None):
        body = raw if raw is not None else json.dumps(payload).encode()
        h = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
        if ip:
            h["X-Forwarded-For"] = ip
        return self.req("POST", "/ingest", body, h)

    # ---- viewer
    def test_viewer_allowed(self):
        self.assertEqual(self.req("GET", "/", headers=VIEWER)[0], 200)
        self.assertEqual(self.req("GET", "/api/status", headers=VIEWER)[0], 200)

    def test_no_identity_forbidden(self):
        status, body = self.req("GET", "/api/status")
        self.assertEqual(status, 403)
        self.assertNotIn(b"accounts", body)

    def test_other_user_forbidden(self):
        h = dict(VIEWER, **{"Tailscale-User-Login": "viewer2@example.invalid"})
        self.assertEqual(self.req("GET", "/api/status", headers=h)[0], 403)

    def test_right_user_from_bot_forbidden(self):
        h = dict(VIEWER, **{"X-Forwarded-For": "192.0.2.5"})
        self.assertEqual(self.req("GET", "/api/status", headers=h)[0], 403)

    def test_ingest_token_cannot_read(self):
        self.assertEqual(self.req("GET", "/api/status", headers={"Authorization": "Bearer " + TOKEN})[0], 403)

    # ---- ingest
    def test_ingest_ok_and_visible(self):
        self.assertEqual(self.ingest(self.payload())[0], 200)
        status, body = self.req("GET", "/api/status", headers=VIEWER)
        data = json.loads(body)
        acct = [a for a in data["accounts"] if a["account"] == "Personal"][0]
        self.assertEqual(acct["weekly"]["used_percent"], 3.0)
        self.assertEqual(acct["machine"], "node-a")
        self.assertIn("node-a", [m["name"] for m in data["machines"]])

    def test_wrong_token(self):
        self.assertEqual(self.ingest(self.payload(), token="nope")[0], 401)

    def test_token_for_other_machine(self):
        self.assertEqual(self.ingest(self.payload(machine="node-b"))[0], 403)

    def test_token_from_wrong_ip(self):
        self.assertEqual(self.ingest(self.payload(), ip="192.0.2.5")[0], 403)

    def test_unknown_field(self):
        p = self.payload()
        p["readings"][0]["prompt"] = "secret"
        self.assertEqual(self.ingest(p)[0], 400)
        p = self.payload(extra=1)
        self.assertEqual(self.ingest(p)[0], 400)

    def test_email_label(self):
        p = self.payload()
        p["readings"][0]["account"] = "viewer1@example.invalid"
        self.assertEqual(self.ingest(p)[0], 400)

    def test_bad_types(self):
        p = self.payload()
        p["readings"][0]["weekly"]["used_percent"] = "3"
        self.assertEqual(self.ingest(p)[0], 400)
        p = self.payload()
        p["readings"][0]["provider"] = "gemini"
        self.assertEqual(self.ingest(p)[0], 400)
        p = self.payload()
        p["readings"][0]["observed_at"] = 99
        self.assertEqual(self.ingest(p)[0], 400)

    def test_too_large(self):
        self.assertEqual(self.ingest(None, raw=b"a" * 20000)[0], 413)

    def test_invalid_json(self):
        self.assertEqual(self.ingest(None, raw=b"{nope")[0], 400)

    def test_rate_limited(self):
        self.assertEqual(self.ingest(self.payload())[0], 200)
        self.assertEqual(self.ingest(self.payload())[0], 429)

    def test_get_ingest_not_allowed(self):
        self.assertEqual(self.req("GET", "/ingest", headers=VIEWER)[0], 405)

    def test_reset_snapshot_survives_unrelated_usage_and_ignores_older_changes(self):
        p = self.payload()
        now = p["sent_at"]
        reading = p["readings"][0]
        reading.update(account="Group", resets={"observed_at": now, "count": 4,
                       "details": [{"target": "full", "expires_at": now + offset}
                                   for offset in (7200, -1, 3600)] +
                                  [{"target": "unknown", "expires_at": None}]})

        def send():
            limits_hub.Handler.hub.last_post.clear()
            return self.ingest(p)[0]

        def status():
            body = json.loads(self.req("GET", "/api/status", headers=VIEWER)[1])
            return next(a["resets"] for a in body["accounts"] if a["account"] == "Group")

        self.assertEqual(send(), 200)
        self.assertEqual(status()["count"], 3)
        self.assertEqual(status()["expiries"], [now + 3600, now + 7200])
        self.assertTrue(status()["expires_unused_soon"])
        self.assertEqual(send(), 200)
        reading["resets"] = {"observed_at": now - 1, "count": 0, "details": []}
        self.assertEqual(send(), 200)
        self.assertEqual(status()["count"], 3)
        reading.pop("resets")
        self.assertEqual(send(), 200)
        self.assertEqual(status()["count"], 3)
        reading["resets"] = {"observed_at": now + 1, "count": 0, "details": []}
        self.assertEqual(send(), 200)
        self.assertEqual(status()["count"], 0)
        db = limits_hub.Handler.hub.store.db
        self.assertEqual(db.execute("SELECT count FROM reset_history WHERE account='Group' "
                                    "ORDER BY id").fetchall(), [(4,), (0,)])

    def test_status_includes_every_expiry_from_a_large_snapshot(self):
        p = self.payload()
        now = p["sent_at"]
        expiries = [now + offset for offset in range(60, 93)]
        p["readings"][0]["resets"] = {
            "observed_at": now, "count": len(expiries),
            "details": [{"target": "full", "expires_at": expiry} for expiry in reversed(expiries)],
        }
        self.assertEqual(self.ingest(p)[0], 200)
        body = json.loads(self.req("GET", "/api/status", headers=VIEWER)[1])
        resets = next(a["resets"] for a in body["accounts"] if "resets" in a)
        self.assertEqual(resets["count"], len(expiries))
        self.assertEqual(resets["expiries"], expiries)

    def test_reset_snapshot_rejects_non_inventory_fields(self):
        p = self.payload()
        now = p["sent_at"]
        reading = p["readings"][0]
        for count, details in (
            (True, []), (0, [{"target": "full", "expires_at": now}]),
            (1, [{"target": "full", "expires_at": now, "unexpected": "value"}]),
            (1, [{"target": "full", "expires_at": "tomorrow"}]),
        ):
            reading["resets"] = {"observed_at": now, "count": count, "details": details}
            self.assertEqual(self.ingest(p)[0], 400)

    def test_scoped_fable_window(self):
        p = self.payload()
        r = p["readings"][0]
        r.update(provider="claude", source="usage-api", credits=None,
                 scoped=[{"name": "Fable", "used_percent": 12.0, "resets_at": int(time.time()) + 3600}])
        self.assertEqual(self.ingest(p)[0], 200)
        data = json.loads(self.req("GET", "/api/status", headers=VIEWER)[1])
        acct = [a for a in data["accounts"] if a["provider"] == "claude" and a["account"] == "Personal"][0]
        self.assertEqual(acct["scoped"][0]["name"], "Fable")
        self.assertEqual(acct["scoped"][0]["used_percent"], 12.0)

    def test_scoped_strict(self):
        for bad in ([{"name": "Fable", "used_percent": 1, "resets_at": None, "x": 1}],
                    [{"name": "viewer3@example.invalid", "used_percent": 1, "resets_at": None}],
                    [{"name": "Fable", "used_percent": "1", "resets_at": None}],
                    [{"name": "F%d" % i, "used_percent": 1, "resets_at": None} for i in range(5)]):
            limits_hub.Handler.hub.last_post.clear()
            p = self.payload()
            p["readings"][0]["scoped"] = bad
            self.assertEqual(self.ingest(p)[0], 400, bad)

    def test_usage_answer_parsing(self):
        answer = {"subscription_type": "max", "rate_limits": {
            "five_hour": None,
            "seven_day": {"utilization": 1, "resets_at": "2026-12-04T05:00:00.418843+00:00"},
            "model_scoped": [{"display_name": "Fable", "utilization": 7,
                              "resets_at": "2026-12-04T05:00:00+00:00"},
                             {"display_name": "bad@name", "utilization": 1, "resets_at": None}]}}
        r = limits_collector._usage_reading(answer, int(time.time()))
        self.assertEqual(r["plan"], "max")
        self.assertEqual(r["weekly"]["used_percent"], 1)
        self.assertEqual(r["scoped"], [{"name": "Fable", "used_percent": 7, "resets_at": 1796360400}])

    def test_agy_usage_parsing(self):
        answer = {"command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [{"id": "gemini-weekly", "window": "weekly",
             "remaining_fraction": 0.986, "reset_time": "2026-12-06T17:49:50Z"}]},
            {"name": "Claude and GPT models", "buckets": [{"window": "weekly",
             "remaining_fraction": 1, "reset_time": "2026-12-07T00:55:25Z"}]}]}}}
        r = limits_collector._agy_reading(answer, int(time.time()))
        self.assertEqual([s["name"] for s in r["scoped"]], ["Gemini", "Claude and GPT"])
        self.assertAlmostEqual(r["scoped"][0]["used_percent"], 1.4)
        self.assertEqual(r["scoped"][1]["used_percent"], 0)
        self.assertIsNone(limits_collector._agy_reading({"response": "Not signed in"}, 0))

    def test_codex_server_parsing(self):
        rl = {"limitId": "codex", "planType": "pro",
              "primary": {"usedPercent": 3, "windowDurationMins": 10080, "resetsAt": 1796489700},
              "secondary": None,
              "credits": {"hasCredits": True, "unlimited": False, "balance": "62500.0000000000"}}
        result = {"rateLimits": rl, "rateLimitsByLimitId": {"codex": rl, "spark": {
            "limitName": "Spark", "primary": {"usedPercent": 9, "windowDurationMins": 10080,
                                             "resetsAt": 1796489700}}}}
        r = limits_collector._codex_server_reading(result, int(time.time()))
        self.assertEqual((r["plan"], r["weekly"]["used_percent"], r["credits"]), ("pro", 3, 62500.0))
        self.assertEqual(r["scoped"], [{"name": "Spark", "used_percent": 9, "resets_at": 1796489700}])
        self.assertIsNone(limits_collector._codex_server_reading({}, 0))

    def test_collector_payload_validates(self):
        cfg = {"machine": "node-a", "sources": [{"provider": "codex", "account": "Personal",
                                              "home": os.path.join(self.tmp, "missing")}]}
        p = limits_collector.collect(cfg)
        p["readings"].append({"provider": "claude", "account": "Team", "observed_at": int(time.time()),
                              "source": "usage-api", "plan": "max", "five_hour": None, "weekly": None,
                              "credits": None, "scoped": [{"name": "Fable", "used_percent": 0.0,
                                                           "resets_at": int(time.time()) + 60}]})
        limits_hub.validate(p, "node-a", {"claude", "codex"}, int(time.time()))


    # ---- team-node login health
    def team(self, health, **extra):
        p = self.payload(machine="team-node", readings=[], **extra)
        if health is not None:
            p["login_health"] = health
        return self.ingest(p, token=TEAM, ip="192.0.2.4")[0]

    def team_health(self):
        data = json.loads(self.req("GET", "/api/status", headers=VIEWER)[1])
        self.assertEqual(data["health_machines"], ["team-node"])
        return next(m for m in data["machines"] if m["name"] == "team-node")["login_health"]

    def test_login_health_stored_and_shown(self):
        for state in ("healthy", "signed-out", "unverified", "worker-stale"):
            with self.subTest(state=state):
                limits_hub.Handler.hub.last_post.clear()
                self.assertEqual(self.team({"claude": state, "codex": "healthy"}), 200)
                self.assertEqual(self.team_health(), {"claude": state, "codex": "healthy"})

    def test_login_health_cleared_by_a_report_without_it(self):
        self.assertEqual(self.team({"claude": "signed-out", "codex": "healthy"}), 200)
        limits_hub.Handler.hub.last_post.clear()
        self.assertEqual(self.team(None), 200)
        self.assertIsNone(self.team_health())

    def test_login_health_only_from_team_bot(self):
        p = self.payload(login_health={"claude": "healthy", "codex": "healthy"})
        self.assertEqual(self.ingest(p)[0], 400)

    def test_login_health_strict(self):
        for bad in ({"claude": "healthy"}, {"claude": "healthy", "codex": "healthy", "agy": "healthy"},
                    {"claude": "logged-in", "codex": "healthy"}, {"claude": None, "codex": "healthy"},
                    ["healthy", "healthy"], "healthy"):
            with self.subTest(bad=bad):
                limits_hub.Handler.hub.last_post.clear()
                self.assertEqual(self.team(bad), 400)


if __name__ == "__main__":
    unittest.main()
