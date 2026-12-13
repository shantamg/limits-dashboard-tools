"""The portal install script, run against a scratch HOME."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "herdr" / "install-portal.py"
SOURCE = SCRIPT.parent / "portal"

BASE = {
    "global": {"cmd-h": "app.hide", "cmd-shift-u": "mod.open:ai-usage"},
    "terminal": {"alt-left": "send:\u001bb"},
}


class InstallPortal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.app = self.home / ".config" / "herdr-app"
        self.app.mkdir(parents=True)
        self.keys = self.app / "keys.json"

    def run_install(self):
        env = {k: v for k, v in os.environ.items() if k != "HERDR_APP_HOME"}
        env["HOME"] = str(self.home)
        env["PATH"] = "/usr/bin:/bin"  # No herdr-app here.
        return subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)

    def write_keys(self, data):
        text = json.dumps(data, indent=2) + "\n"
        self.keys.write_text(text)
        return text

    def backups(self):
        return sorted(p.name for p in self.app.glob("keys.json.bak-*"))

    def assert_mod_installed(self):
        for name in ("main.js", "mod.json"):
            self.assertEqual((self.app / "mods" / "portal" / name).read_text(), (SOURCE / name).read_text())

    def assert_unchanged(self, text):
        self.assertEqual(self.keys.read_text(), text)
        self.assertEqual(self.backups(), [])
        self.assertFalse((self.app / "mods" / "portal").exists())

    def test_unbound_key_is_added_with_backup(self):
        before = self.write_keys(BASE)
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        after = json.loads(self.keys.read_text())
        self.assertEqual(after["global"]["cmd-shift-h"], "mod.open:portal")
        self.assertEqual({k: v for k, v in after["global"].items() if k != "cmd-shift-h"}, BASE["global"])
        self.assertEqual(after["terminal"], BASE["terminal"])
        self.assertTrue(self.keys.read_text().endswith("\n"))
        [backup] = self.backups()
        self.assertEqual((self.app / backup).read_text(), before)
        self.assert_mod_installed()
        self.assertEqual([p.name for p in self.app.iterdir() if p.name.startswith(".")], [])

    def test_already_ours_changes_nothing(self):
        self.write_keys(BASE)
        self.assertEqual(self.run_install().returncode, 0)
        installed = self.keys.read_text()
        backups = self.backups()
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already bound", r.stdout)
        self.assertEqual(self.keys.read_text(), installed)
        self.assertEqual(self.backups(), backups)
        self.assert_mod_installed()

    def test_clash_in_global_is_refused(self):
        before = self.write_keys({**BASE, "global": {**BASE["global"], "cmd-shift-h": "app.help"}})
        r = self.run_install()
        self.assertEqual(r.returncode, 1)
        self.assertIn('"global": "cmd-shift-h" -> "app.help"', r.stderr)
        self.assert_unchanged(before)

    def test_clash_in_another_section_or_spelling_is_refused(self):
        before = self.write_keys({**BASE, "mod:recap": {"shift-cmd-H": "recap.help"}})
        r = self.run_install()
        self.assertEqual(r.returncode, 1)
        self.assertIn('"mod:recap": "shift-cmd-H" -> "recap.help"', r.stderr)
        self.assert_unchanged(before)

    def test_missing_keys_file_is_refused(self):
        r = self.run_install()
        self.assertEqual(r.returncode, 2)
        self.assertIn("not found", r.stderr)
        self.assertFalse(self.keys.exists())
        self.assertFalse((self.app / "mods").exists())

    def test_malformed_json_is_refused(self):
        before = '{\n  "global": { "cmd-h": "app.hide", }\n}\n'
        self.keys.write_text(before)
        r = self.run_install()
        self.assertEqual(r.returncode, 2)
        self.assertIn("not plain JSON", r.stderr)
        self.assert_unchanged(before)

    def test_herdr_app_home_is_honoured(self):
        other = self.home / "elsewhere"
        other.mkdir()
        (other / "keys.json").write_text(json.dumps(BASE))
        env = {**os.environ, "HOME": str(self.home), "HERDR_APP_HOME": str(other), "PATH": "/usr/bin:/bin"}
        r = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads((other / "keys.json").read_text())["global"]["cmd-shift-h"], "mod.open:portal")
        self.assertFalse(self.keys.exists())


if __name__ == "__main__":
    unittest.main()
