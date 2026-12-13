"""Synthetic examples for README's local quota projection."""
import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

script = Path(__file__).resolve().parents[1] / "collector" / "limits_collector.py"
spec = importlib.util.spec_from_file_location("projection_collector", script)
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)


class LocalProjection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "quota.json"
        self.config = dict(quota_snapshot=str(self.path), sources=[], quota_sources=[])
        self.dashboard = {"readings": []}
        fake = patch.object(collector, "collect", side_effect=AssertionError("unexpected read"))
        self.collect = fake.start()
        self.addCleanup(fake.stop)

    def project(self, expected):
        before = copy.deepcopy(self.dashboard)
        collector.write_quota_snapshot(self.config, self.dashboard)
        self.assertEqual(json.loads(self.path.read_text()), {"readings": expected})
        self.assertEqual(before, self.dashboard)

    def test_provider_specific_aliases_and_window_fields(self):
        self.config["sources"] = [
            dict(provider="claude", home="shared", account="Blue"),
            dict(provider="codex", home="shared", account="Red"),
        ]
        self.config["quota_sources"] = [
            dict(provider="codex", home="shared", account="First"),
            dict(provider="claude", home="shared", account="Second"),
        ]
        self.dashboard["readings"] = [
            dict(provider="claude", account="Blue", observed_at=10, five_hour=None,
                 weekly=dict(used_percent=0, resets_at=None, extra=4), scoped=[], resets=None),
            dict(provider="codex", account="Blue", observed_at=11, five_hour=None, weekly=None),
            dict(provider="codex", account="Red", observed_at=12, plan="sample", credits=3,
                 five_hour=dict(used_percent=42, resets_at=17, other=True), weekly=None),
            dict(provider="claude", account="Red", observed_at=13, five_hour=None, weekly=None),
        ]
        self.project([
            dict(provider="codex", account="First", observed_at=12,
                 five_hour=dict(used_percent=42, resets_at=17), weekly=None),
            dict(provider="claude", account="Second", observed_at=10,
                 five_hour=None, weekly=dict(used_percent=0, resets_at=None)),
        ])
        self.collect.assert_not_called()

    def test_scopes_and_independent_reset_inventory(self):
        self.config["sources"] = [dict(provider="codex", home="sample", account="Demo")]
        self.config["quota_sources"] = list(self.config["sources"])
        self.dashboard["readings"] = [
            dict(provider="codex", account="Demo", observed_at=30, five_hour=None, weekly=None,
                 scoped=[dict(name="Z", used_percent=3, resets_at=55, observed_at=29, debug=7),
                         dict(name="A", used_percent=8)],
                 resets=dict(count=2, observed_at=22, details=[
                     dict(target="full", expires_at=80), dict(target="unknown", expires_at=None)]))
        ]
        expected = dict(provider="codex", account="Demo", observed_at=30,
                        five_hour=None, weekly=None,
                        scoped=[dict(name="Z", used_percent=3, resets_at=55, observed_at=29),
                                dict(name="A", used_percent=8, resets_at=None, observed_at=None)],
                        resets=dict(observed_at=22, count=2, details=[
                            dict(expires_at=80, target="full"), dict(expires_at=None, target="unknown")]))
        self.project([expected])
        self.dashboard["readings"][0]["resets"] = dict(count=0, observed_at=33, details=[])
        expected["resets"] = dict(count=0, observed_at=33, details=[])
        self.project([expected])

    def test_fallback_preserves_request_order(self):
        first = dict(provider="claude", account="Zulu", home="one")
        second = dict(provider="codex", account="Alpha", home="two")
        self.config.update(ai_accounts=True, login_health=True, quota_sources=[first, second],
                           sources=[dict(provider="claude", account="Missing", home="one")])
        ready = threading.Event()

        def fake_collect(options):
            self.assertIs(options["ai_accounts"], False)
            self.assertIs(options["login_health"], False)
            source, = options["sources"]
            if source == first:
                self.assertTrue(ready.wait(5))
                return {"readings": [dict(provider="claude", account="Zulu", observed_at=2,
                                          five_hour=None, weekly=None, source="none")]}
            self.assertEqual(source, second)
            ready.set()
            return {"readings": [dict(provider="codex", account="Alpha", observed_at=9,
                                      five_hour=None, weekly=None)]}

        self.collect.side_effect = fake_collect
        self.project([
            dict(provider="claude", account="Zulu", observed_at=2, five_hour=None, weekly=None),
            dict(provider="codex", account="Alpha", observed_at=9, five_hour=None, weekly=None),
        ])
        self.assertEqual(self.collect.call_count, 2)

    def test_empty_replaces_previous(self):
        self.path.write_text('{"readings":[{}]}')
        self.project([])
        self.collect.assert_not_called()

    def test_collection_failure_preserves_previous(self):
        self.path.write_bytes(b"previous")
        self.config["quota_sources"] = [dict(provider="codex", account="Demo", home="sample")]
        self.collect.side_effect = RuntimeError("unavailable")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            collector.write_quota_snapshot(self.config, self.dashboard)
        self.assertEqual(self.path.read_bytes(), b"previous")

    def test_replace_failure_preserves_previous_and_cleans_up(self):
        self.path.write_bytes(b"previous")
        with patch.object(collector.os, "replace", side_effect=OSError("blocked")):
            with self.assertRaisesRegex(OSError, "blocked"):
                collector.write_quota_snapshot(self.config, self.dashboard)
        self.assertEqual(self.path.read_bytes(), b"previous")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
