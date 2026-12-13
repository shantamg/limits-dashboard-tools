import os
import tempfile
import unittest
from unittest.mock import patch

from collector import limits_collector as collector
from hub import limits_hub as hub

NOW = 1_800_000_000
EXPIRY = NOW + 48 * 3600


def detail(expiry=EXPIRY, target="full"):
    return dict(expires_at=expiry, target=target)


def account(provider="codex", used=10, reset=NOW + 3600, **overrides):
    return dict(dict(provider=provider, account="Personal", observed_at=NOW,
                     weekly=dict(used_percent=used, resets_at=reset)), **overrides)


class ResetsTest(unittest.TestCase):
    def test_codex_projects_only_available_expiries(self):
        response = {"rateLimits": {"primary": {"windowDurationMins": 10080, "usedPercent": 10,
                                              "resetsAt": NOW + 3600}},
                    "rateLimitResetCredits": {"availableCount": 2, "credits": [
                        {"status": "available", "resetType": "codexRateLimits",
                         "expiresAt": EXPIRY, "id": "do-not-retain"},
                        {"status": "redeemed", "expiresAt": NOW + 100}]}}
        expected = dict(observed_at=NOW, count=2, details=[detail()])
        reading = collector._codex_server_reading(response, NOW)
        self.assertEqual(reading["resets"], expected)
        local = dict(reading, observed_at=NOW + 1)
        local = {k: v for k, v in local.items() if k != "resets"}
        with patch.object(collector, "_read_codex_rollouts", return_value=local), \
             patch.object(collector, "_cached_call", return_value=reading):
            newest = collector.read_codex("/unused", {"codex_bin": "/unused/codex"})
        self.assertEqual(newest["observed_at"], NOW + 1)
        self.assertEqual(newest["resets"], expected)
        self.assertIsNone(collector._codex_resets({}, NOW))
        self.assertEqual(collector._codex_resets({"rateLimitResetCredits": {"availableCount": 0}}, NOW)["count"], 0)

    def test_codex_keeps_more_than_32_reported_expiries(self):
        credits = [{"status": "available", "expiresAt": NOW + offset}
                   for offset in range(33, 0, -1)]
        result = {"rateLimitResetCredits": {"availableCount": len(credits), "credits": credits}}
        snapshot = collector._codex_resets(result, NOW)
        self.assertEqual([d["expires_at"] for d in snapshot["details"]],
                         list(range(NOW + 1, NOW + 34)))

    def test_fable_hint_uses_cached_scope_timestamp_even_when_base_is_fresh(self):
        store = hub.Store(os.path.join(tempfile.mkdtemp(), "hub.db"))
        base = dict(account("claude"), source="statusline", plan=None, five_hour=None, credits=None)
        store.edit_manual_reset("Personal", "add", detail(target="fable"), NOW)
        for age, expected in ((21600, False), (1801, False), (1800, True)):
            with self.subTest(age=age), patch.object(hub.time, "time", return_value=NOW):
                api = collector._usage_reading({"rate_limits": {"model_scoped": [
                    {"display_name": "Fable", "utilization": 10, "resets_at": NOW + 3600}]}},
                    NOW - age)
                with patch.object(collector, "_claude_usage_api", return_value=api), \
                     patch.object(collector, "_claude_snapshot", return_value=base), \
                     patch.object(collector, "_claude_usage_cache", return_value=None):
                    reading = collector.read_claude("/unused")
                payload = dict(v=1, machine="node-a", sent_at=NOW, collector_version="test",
                               readings=[reading])
                version, readings, health = hub.validate(payload, "node-a", {"claude"}, NOW)
                store.ingest("node-a", version, readings, NOW, health)
                stored = store.status([])["accounts"][0]
                self.assertEqual(stored["observed_at"], NOW)
                self.assertEqual(stored["scoped"][0]["observed_at"], NOW - age)
                self.assertEqual(stored["resets"]["expires_unused_soon"], expected)
                self.assertEqual(stored["resets"]["warning_until"], NOW if expected else None)
        store.db.close()

    def test_expiry_count_hint_and_scope(self):
        snap = hub.reset_status(account(), NOW, 3, [detail(), detail(NOW)], NOW)
        self.assertEqual(snap["count"], 2)
        self.assertEqual(snap["expiries"], [EXPIRY])
        self.assertTrue(snap["details_incomplete"])
        self.assertTrue(snap["expires_unused_soon"])
        self.assertEqual(hub.reset_status(account(), NOW, 2, [detail(), detail()], NOW)
                         ["expiries"], [EXPIRY, EXPIRY])
        for reading, credits in (
            (account(used=90), [detail()]),
            (account(reset=NOW), [detail()]),
            (account(), [detail(EXPIRY + 1)]),
            (account(), [detail(target="unknown")]),
            (account("claude"), [detail(target="five_hour")]),
            (account(observed_at=NOW - 21601), [detail()]),
        ):
            with self.subTest(reading=reading, credits=credits):
                self.assertFalse(hub.reset_status(reading, NOW, 1, credits, NOW)["expires_unused_soon"])
        self.assertFalse(hub.reset_status(account(), NOW - 21601, 1, [detail()], NOW)["expires_unused_soon"])
        self.assertTrue(hub.reset_status(account("claude"), NOW, 1,
                                         [detail(target="weekly")], NOW)["expires_unused_soon"])

    def test_manual_commands_record_changes_without_usage(self):
        path = os.path.join(tempfile.mkdtemp(), "hub.db")
        store = hub.Store(path)
        args = ["Personal", "claude", "--db", path, "--target", "weekly",
                "--expires", "2030-12-25T21:00:00-08:00"]
        with patch.object(hub.time, "time", return_value=NOW):
            for action in ("add", "add"):
                hub.main(["resets", action, *args])
            saved = store.status([])["accounts"][0]
            self.assertTrue(saved["resets"]["manual"])
            self.assertEqual(saved["resets"]["count"], 1)
            self.assertIsNone(saved["observed_at"])
            hub.main(["resets", "rm", *args])
            self.assertEqual(store.status([])["accounts"][0]["resets"]["count"], 0)
        self.assertEqual(store.db.execute("SELECT count FROM reset_history ORDER BY id").fetchall(), [(1,), (0,)])
        store.db.close()
