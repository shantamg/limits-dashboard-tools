"""collector login health and its optional desk alert, both in the collector. Run: python3 -m unittest -v"""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "collector"))
import limits_collector as lc  # noqa: E402

SECRET = "synthetic marker"
EMAIL = "test@example.invalid"
T0 = 1_800_000_000


class FakeDesk:
    """Records `desk ask` calls and follows desk's rules for open, withdrawn and closed keys."""

    def __init__(self):
        self.calls, self.asks, self.fail, self.fail_key = [], {}, False, False

    def __call__(self, args, question=""):
        self.calls.append((args, question))
        if self.fail:
            return False, "desk: something broke\nERROR: cannot write STATUS.md"
        if args[0] == "--list":
            return True, "".join("%s: asked 2027-01-15T08:00:00Z by x: q\n" % k
                                 for k in self.open_keys())
        if args[0] == "--withdraw":
            state = self.asks.get(args[1])
            if state is None:
                return False, "no ask `%s` in this desk" % args[1]
            if state != "open":
                return False, "ask `%s` is already %s" % (args[1], state)
            self.asks[args[1]] = "withdrawn"
            return True, ""
        key = args[1]
        if self.fail_key:
            return False, "desk: could not write the ask"
        if self.asks.get(key, "open") != "open":
            return False, "ask `%s` was closed at ... Use a new key for a new question." % key
        self.asks[key] = "open"
        return True, ""

    def opened(self):
        return [(a, q) for a, q in self.calls if a[0] == "--key"]

    def withdrawn(self):
        return [a[1] for a, _ in self.calls if a[0] == "--withdraw"]

    def open_keys(self):
        return [k for k, s in self.asks.items() if s == "open"]


class AlertTest(unittest.TestCase):
    """The state machine, one collector run per minute."""

    def setUp(self):
        self.desk, self.state, self.logs = FakeDesk(), {}, []

    def run_minutes(self, start, states, codex="healthy"):
        """Feed one claude state per minute from minute `start`; returns the next minute."""
        for i, s in enumerate(states):
            self.at(start + i, s, codex)
        return start + len(states)

    def at(self, minute, claude, codex="healthy"):
        self.state = lc.login_alert_step({"claude": claude, "codex": codex}, T0 + 60 * minute,
                                         self.state, self.desk, self.logs.append)
        ours = [k for k in self.desk.open_keys() if re.fullmatch(r"login-collector-[a-z]+-[0-9]{8}t[0-9]{4}z", k)]
        self.assertLessEqual(len(ours), 2)

    def test_opens_only_after_three_minutes_of_one_bad_state(self):
        self.run_minutes(0, ["signed-out"] * 3)
        self.assertEqual(self.desk.calls, [])
        self.at(3, "signed-out")
        [(args, question)] = self.desk.opened()
        self.assertEqual(args[:4], ["--key", "login-collector-claude-20270115t0803z", "--priority", "1"])
        self.assertEqual(args[4:], ["--reason", "down: collector claude login signed-out"])
        self.assertTrue(question.startswith("collector Claude login: signed out\n"))
        self.assertIn("/login", question)
        self.run_minutes(4, ["signed-out"] * 10)
        self.assertEqual(len(self.desk.opened()), 1)

    def test_a_changing_bad_state_restarts_the_debounce(self):
        self.run_minutes(0, ["signed-out", "signed-out", "unverified", "unverified", "unverified"])
        self.assertEqual(self.desk.calls, [])
        self.at(5, "unverified")
        self.assertEqual(self.desk.opened()[0][0][5], "down: collector claude login unverified")

    def test_a_missed_run_breaks_the_streak(self):
        self.at(0, "signed-out")
        self.at(2, "signed-out")   # 120 s gap: one run late, still consecutive
        self.at(6, "signed-out")   # 240 s gap: the bot or timer was down, start over
        self.at(8, "signed-out")
        self.assertEqual(self.desk.calls, [])
        self.at(9, "signed-out")
        self.assertEqual(len(self.desk.opened()), 1)

    def test_reason_change_rewrites_the_one_open_ask(self):
        self.run_minutes(0, ["signed-out"] * 4)
        self.run_minutes(4, ["worker-stale"] * 4)
        keys = [a[1] for a, _ in self.desk.opened()]
        self.assertEqual(keys, ["login-collector-claude-20270115t0803z"] * 2)
        self.assertIn("worker login projection", self.desk.opened()[-1][1])
        self.assertEqual(self.desk.opened()[-1][0][5], "down: collector claude login worker-stale")
        self.assertEqual(self.desk.open_keys(), ["login-collector-claude-20270115t0803z"])

    def test_withdrawn_only_after_five_healthy_minutes(self):
        m = self.run_minutes(0, ["signed-out"] * 4)
        m = self.run_minutes(m, ["healthy"] * 4 + ["signed-out"] * 4)  # a short recovery
        self.assertEqual(self.desk.withdrawn(), [])
        self.assertEqual(len(self.desk.opened()), 1)
        m = self.run_minutes(m, ["healthy"] * 5)
        self.assertEqual(self.desk.withdrawn(), [])
        self.at(m, "healthy")
        self.assertEqual(self.desk.withdrawn(), ["login-collector-claude-20270115t0803z"])
        self.assertEqual(self.desk.open_keys(), [])
        self.run_minutes(m + 1, ["healthy"] * 10)
        self.assertEqual(len(self.desk.withdrawn()), 1)

    def test_no_new_ask_for_a_flap_inside_thirty_minutes(self):
        m = self.run_minutes(0, ["signed-out"] * 4 + ["healthy"] * 6)  # withdrawn at minute 9
        self.assertEqual(len(self.desk.withdrawn()), 1)
        m = self.run_minutes(m, ["signed-out"] * 29)                   # to minute 38
        self.assertEqual(len(self.desk.opened()), 1)
        self.at(m, "signed-out")                                       # 30 minutes after the withdrawal
        self.assertEqual([a[1] for a, _ in self.desk.opened()],
                         ["login-collector-claude-20270115t0803z", "login-collector-claude-20270115t0839z"])
        self.assertEqual(self.desk.open_keys(), ["login-collector-claude-20270115t0839z"])

    def test_a_key_that_never_opened_does_not_start_the_flap_window(self):
        self.desk.fail_key = True                                # --key fails, not a timeout
        m = self.run_minutes(0, ["signed-out"] * 5)
        self.assertEqual(self.desk.asks, {})
        self.desk.fail_key = False
        m = self.run_minutes(m, ["healthy"] * 6)                 # withdraw at minute 10: "no ask"
        self.assertIn("login alert: claude ask login-collector-claude-20270115t0803z was never opened, "
                      "nothing to withdraw", self.logs)
        self.assertEqual(self.state["claude"].keys() & {"open", "asked", "ended"}, set())
        self.run_minutes(m, ["signed-out"] * 4)                  # relapse, desk healthy now
        self.assertEqual(self.desk.open_keys(), ["login-collector-claude-20270115t0814z"])

    def test_log_names_what_was_done(self):
        self.run_minutes(0, ["signed-out"] * 4)
        self.run_minutes(4, ["unverified"] * 4)
        self.state = {}
        self.run_minutes(8, ["worker-stale"] * 4)
        self.desk.fail = True
        self.run_minutes(12, ["healthy"] * 6)
        self.desk.fail = False
        self.at(18, "healthy")
        key = "login-collector-claude-20270115t0803z"
        self.assertEqual([l for l in self.logs if "failed" not in l], [
            "login alert: opened claude ask %s (signed-out)" % key,
            "login alert: rewrote claude ask %s (unverified)" % key,
            "login alert: adopted and rewrote claude ask %s (worker-stale)" % key,
            "login alert: withdrew claude ask %s (collector claude login healthy for five minutes "
            "at 2027-01-15T08:18Z)" % key])

    def test_providers_are_independent(self):
        for m in range(4):
            self.at(m, "healthy", codex="unverified")
        [(args, question)] = self.desk.opened()
        self.assertTrue(args[1].startswith("login-collector-codex-"))
        self.assertIn("codex login", question)

    def test_failed_ask_is_logged_and_retried(self):
        self.desk.fail = True
        self.run_minutes(0, ["signed-out"] * 4)
        self.assertEqual(self.desk.asks, {})
        self.assertIn("ERROR: cannot write STATUS.md", self.logs[-1])
        self.desk.fail = False
        self.at(4, "signed-out")
        self.assertEqual(self.desk.open_keys(), ["login-collector-claude-20270115t0804z"])
        m = self.run_minutes(5, ["healthy"] * 5)
        self.desk.fail = True
        self.at(m, "healthy")
        self.desk.fail = False
        self.at(m + 1, "healthy")
        self.assertEqual(self.desk.open_keys(), [])

    def test_owner_closed_ask_counts_as_ended(self):
        self.run_minutes(0, ["signed-out"] * 4)
        self.desk.asks["login-collector-claude-20270115t0803z"] = "closed"
        self.run_minutes(4, ["unverified"] * 4)                 # the rewrite finds it closed
        self.assertEqual(self.desk.open_keys(), [])
        self.assertNotIn("open", self.state["claude"])
        self.run_minutes(8, ["unverified"] * 20)
        self.assertEqual(self.desk.open_keys(), [])              # still inside the flap window
        self.run_minutes(28, ["unverified"] * 10)
        self.assertEqual(len(self.desk.open_keys()), 1)

    def test_owner_closed_ask_then_recovery(self):
        self.run_minutes(0, ["signed-out"] * 4)
        self.desk.asks["login-collector-claude-20270115t0803z"] = "closed"
        self.run_minutes(4, ["healthy"] * 6)
        self.assertNotIn("open", self.state["claude"])

    def test_lost_state_adopts_the_open_ask(self):
        self.run_minutes(0, ["signed-out"] * 4)
        self.state = {}                                          # the cache was wiped mid-incident
        self.run_minutes(4, ["signed-out"] * 5)
        self.assertEqual(self.desk.open_keys(), ["login-collector-claude-20270115t0803z"])
        self.assertEqual(self.state["claude"]["open"], "login-collector-claude-20270115t0803z")
        self.run_minutes(9, ["healthy"] * 6)
        self.assertEqual(self.desk.withdrawn(), ["login-collector-claude-20270115t0803z"])

    def test_adopts_only_its_own_provider(self):
        self.desk.asks["login-collector-codex-20270115t0700z"] = "open"
        self.run_minutes(0, ["signed-out"] * 4)
        self.assertEqual(sorted(self.desk.open_keys()),
                         ["login-collector-claude-20270115t0803z", "login-collector-codex-20270115t0700z"])

    def test_adopts_only_keys_it_could_have_made(self):
        for key in ("login-collector-claude-reset", "login-collector-claude-20270115t0700", "login-collector-claude-20270115T0700Z",
                    "login-collector-claude-2027011t0700z", "login-collector-claude-20270115t0700zz"):
            self.desk.asks[key] = "open"
        self.run_minutes(0, ["signed-out"] * 4)
        self.assertIn("login-collector-claude-20270115t0803z", self.desk.open_keys())
        self.assertEqual(len(self.desk.open_keys()), 6)          # the others are left alone
        self.assertEqual(self.desk.withdrawn(), [])

    def test_two_open_asks_adopt_the_newest_and_withdraw_the_other(self):
        self.desk.asks["login-collector-claude-20270114t0900z"] = "open"
        self.desk.asks["login-collector-claude-20270113t2300z"] = "open"
        self.run_minutes(0, ["signed-out"] * 4)
        self.assertEqual(self.desk.open_keys(), ["login-collector-claude-20270114t0900z"])
        [(args, _)] = [c for c in self.desk.calls if c[0][0] == "--withdraw"]
        self.assertEqual(args, ["--withdraw", "login-collector-claude-20270113t2300z", "--reason",
                                "superseded by the newer login-collector-claude-20270114t0900z"])
        self.assertEqual(self.desk.opened()[0][0][1], "login-collector-claude-20270114t0900z")

    def test_list_failure_opens_nothing(self):
        self.desk.fail = True
        self.run_minutes(0, ["signed-out"] * 4)
        self.assertEqual(self.desk.asks, {})
        self.assertIn("desk ask --list failed", self.logs[-1])

    def test_wrong_shape_state_starts_over_and_logs_once(self):
        for bad in ({"claude": "x"}, [], {"claude": {"since": "yesterday"}}, {"other": {}},
                    {"claude": {"open": None}}):
            self.desk, self.state, self.logs = FakeDesk(), bad, []
            self.run_minutes(0, ["signed-out"] * 4)
            self.assertEqual(self.logs.count("login alert: state has the wrong shape, starting over"), 1)
            self.assertEqual(self.desk.open_keys(), ["login-collector-claude-20270115t0803z"])

    def test_clock_jump_backwards_breaks_the_streak(self):
        self.run_minutes(0, ["signed-out"] * 4 + ["healthy"] * 2)  # open, then healthy at 4
        self.run_minutes(-54, ["healthy"] * 5)                   # clock jumps back an hour
        self.assertEqual(self.desk.withdrawn(), [])
        self.at(-49, "healthy")
        self.assertEqual(self.desk.withdrawn(), ["login-collector-claude-20270115t0803z"])

    def test_clock_jump_backwards_during_onset(self):
        self.at(0, "signed-out")
        self.run_minutes(-60, ["signed-out"] * 3)
        self.assertEqual(self.desk.opened(), [])
        self.at(-57, "signed-out")
        self.assertEqual(len(self.desk.opened()), 1)

    def test_questions_fit_the_desk_title_limit(self):
        for provider in ("claude", "codex"):
            for state in lc.LOGIN_PROBLEMS:
                title = lc.login_question(provider, state).split("\n")[0]
                self.assertLessEqual(len(title), 90)
                self.assertLessEqual(len(title.split(": ")[0]), 30)


class RunTest(unittest.TestCase):
    """run_login_alert and the real `desk ask` wrapper: never crash, always persist."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state_path = os.path.join(self.tmp, "cache", "login-alert.json")

    def run_pass(self, now, ask, health=None):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            lc.run_login_alert({"machine": "collector", "login_alert": {}}, health or {"claude": "signed-out", "codex": "healthy"},
                               now, self.state_path, ask)
        return err.getvalue()

    def test_state_survives_between_runs(self):
        desk = FakeDesk()
        for m in range(4):
            self.run_pass(T0 + 60 * m, desk)
        self.assertEqual(len(desk.opened()), 1)
        with open(self.state_path) as fh:
            self.assertEqual(json.load(fh)["claude"]["open"], "login-collector-claude-20270115t0803z")

    def test_an_exception_never_escapes(self):
        def broken(args, question=""):
            raise RuntimeError(SECRET)
        for m in range(4):
            out = self.run_pass(T0 + 60 * m, broken)
        self.assertIn("login alert failed: RuntimeError", out)
        self.assertNotIn(SECRET, out)

    def test_corrupt_state_starts_over(self):
        os.makedirs(os.path.dirname(self.state_path))
        with open(self.state_path, "w") as fh:
            fh.write("{not json")
        self.assertEqual(self.run_pass(T0, FakeDesk()), "")

    def test_missing_desk_is_reported_not_raised(self):
        ask = lc.desk_asker({"desk": os.path.join(self.tmp, "no-desk")})
        ok, err = ask(["--list"])
        self.assertFalse(ok)
        self.assertIn("desk not found", err)
        for m in range(4):
            out = self.run_pass(T0 + 60 * m, ask)
        self.assertIn("desk ask --list failed, retrying next run: desk not found", out)

    def test_missing_desk_binary_is_reported_not_raised(self):
        ok, err = lc.desk_asker({"desk": self.tmp, "desk_bin": os.path.join(self.tmp, "nope")})(["--list"])
        self.assertFalse(ok)
        self.assertIn("FileNotFoundError", err)

    def test_key_is_saved_before_desk_ask_runs(self):
        desk, seen = FakeDesk(), []

        def ask(args, question=""):
            if args[0] == "--key":
                with open(self.state_path) as fh:
                    seen.append(json.load(fh)["claude"].get("open"))
            return desk(args, question)
        for m in range(4):
            self.run_pass(T0 + 60 * m, ask)
        self.assertEqual(seen, ["login-collector-claude-20270115t0803z"])

    def test_state_is_fsynced_before_it_replaces_the_old(self):
        events = []
        real_fsync, real_replace = os.fsync, os.replace
        with mock.patch.object(lc.os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))), \
                mock.patch.object(lc.os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))):
            self.run_pass(T0, FakeDesk())
        self.assertEqual(events, ["fsync", "replace"])

    def test_a_desk_ask_that_times_out_after_writing_is_retried_with_its_key(self):
        desk_dir = os.path.join(self.tmp, "desk")
        os.makedirs(os.path.join(desk_dir, "asks"))
        fake = write_script(self.tmp, "fake-desk", FAKE_DESK)
        ask = lc.desk_asker({"desk": desk_dir, "desk_bin": fake, "timeout": 2})
        for m in range(3):
            self.run_pass(T0 + 60 * m, ask)
        with mock.patch.dict(os.environ, {"FAKE_DESK_SLOW": "1"}):
            out = self.run_pass(T0 + 180, ask)
        self.assertIn("desk ask login-collector-claude-20270115t0803z failed", out)
        for m in range(4, 6):
            self.run_pass(T0 + 60 * m, ask)
        self.assertEqual(sorted(os.listdir(os.path.join(desk_dir, "asks"))), ["login-collector-claude-20270115t0803z"])

    def test_wrong_shape_state_file_is_reset(self):
        os.makedirs(os.path.dirname(self.state_path))
        with open(self.state_path, "w") as fh:
            fh.write('{"claude": "x"}')
        desk = FakeDesk()
        outs = [self.run_pass(T0 + 60 * m, desk) for m in range(4)]
        self.assertEqual(outs[0], "login alert: state has the wrong shape, starting over\n")
        self.assertEqual(desk.open_keys(), ["login-collector-claude-20270115t0803z"])
        self.assertNotIn("wrong shape", "".join(outs[1:]))

    def test_no_desk_ask_runs_past_the_deadline(self):
        record = os.path.join(self.tmp, "record")
        hang = write_script(self.tmp, "desk", "#!/bin/sh\necho \"$@\" >> %s\nsleep 30\n" % record)
        ask = lc.desk_asker({"desk": self.tmp, "desk_bin": hang}, deadline=time.monotonic() + 1.5)
        started = time.monotonic()
        self.assertFalse(ask(["--list"])[0])
        self.assertEqual(ask(["--list"]), (False, "no time left in this run"))
        self.assertLess(time.monotonic() - started, 5)
        with open(record) as fh:
            self.assertEqual(fh.read(), "ask --list\n")

    def test_desk_asker_runs_desk_ask_in_the_desk(self):
        record = os.path.join(self.tmp, "record")
        fake = write_script(self.tmp, "desk", "#!/bin/sh\npwd > %s\necho \"$@\" >> %s\ncat >> %s\n"
                            % (record, record, record))
        ok, _ = lc.desk_asker({"desk": self.tmp, "desk_bin": fake})(["--key", "k"], "the question")
        self.assertTrue(ok)
        with open(record) as fh:
            self.assertEqual(fh.read().split("\n"), [os.path.realpath(self.tmp), "ask --key k",
                                                     "the question"])


class MainTest(unittest.TestCase):
    """The collector run: the usage post goes first, and a hung desk cannot outlast the run."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.record = os.path.join(self.tmp, "record")
        hang = write_script(self.tmp, "desk", "#!/bin/sh\necho \"$@\" >> %s\nsleep 30\n" % self.record)
        config = os.path.join(self.tmp, "config.json")
        with open(config, "w") as fh:
            json.dump({"machine": "collector", "login_alert": {"desk": self.tmp, "desk_bin": hang}}, fh)
        self.argv = ["--config", config]
        now = int(time.time())
        self.state_path = os.path.join(self.tmp, "login-alert.json")
        with open(self.state_path, "w") as fh:  # both providers already three minutes bad
            json.dump({p: {"state": "signed-out", "since": now - 240, "last": now - 60}
                       for p in ("claude", "codex")}, fh)
        self.payload = {"readings": [], "sent_at": now,
                        "login_health": {"claude": "signed-out", "codex": "signed-out"}}

    def run_main(self, post):
        err = io.StringIO()
        with mock.patch.object(lc, "collect", lambda config: self.payload), \
                mock.patch.object(lc, "post", post), \
                mock.patch.object(lc, "ALERT_STATE", self.state_path), \
                mock.patch.object(lc, "RUN_DEADLINE", 2), contextlib.redirect_stderr(err):
            started = time.monotonic()
            rc = lc.main(self.argv)
        return rc, time.monotonic() - started, err.getvalue()

    def test_post_runs_before_any_desk_ask_and_the_run_ends_by_the_deadline(self):
        posts = []

        def post(config, payload, timeout):
            posts.append((os.path.exists(self.record), timeout))
            return 200, "ok"
        rc, took, err = self.run_main(post)
        self.assertEqual(rc, 0)
        [(desk_ran, timeout)] = posts
        self.assertFalse(desk_ran)
        self.assertLessEqual(timeout, 2)
        self.assertLess(took, 5)
        self.assertIn("no time left in this run", err)

    def test_alert_still_runs_when_the_hub_is_down(self):
        def post(config, payload, timeout):
            raise OSError("timed out")
        rc, _, err = self.run_main(post)
        self.assertEqual(rc, 1)
        self.assertIn("could not reach hub: timed out", err)
        self.assertTrue(os.path.exists(self.record))


FAKE_DESK = """#!/usr/bin/env python3
# Fake desk: asks are files asks/<key> holding open or withdrawn. FAKE_DESK_SLOW writes the ask,
# then hangs past the caller's timeout.
import os, sys, time
a = sys.argv[2:]
d = os.path.join(os.getcwd(), "asks")
if a == ["--list"]:
    for k in sorted(os.listdir(d)):
        if open(os.path.join(d, k)).read() == "open":
            print("%s: asked 2027-01-15T08:03:00Z by x: q" % k)
    sys.exit(0)
if "--withdraw" in a:
    p = os.path.join(d, a[a.index("--withdraw") + 1])
    if not os.path.exists(p):
        sys.exit("desk: no ask in this desk")
    open(p, "w").write("withdrawn")
    sys.exit(0)
sys.stdin.read()
open(os.path.join(d, a[a.index("--key") + 1]), "w").write("open")
if os.environ.get("FAKE_DESK_SLOW"):
    time.sleep(10)
"""


def write_script(folder, name, body):
    path = os.path.join(folder, name)
    with open(path, "w") as fh:
        fh.write(body)
    os.chmod(path, 0o700)
    return path


class LoginHealthTest(unittest.TestCase):
    """login_health on the collector, with fake CLIs, cache and projected worker copies."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.home = os.path.join(self.tmp, "home")
        self.projected = os.path.join(self.tmp, "projected")
        self.cache = os.path.join(self.tmp, "cache")
        for d in (self.home, self.cache, os.path.join(self.projected, ".claude"),
                  os.path.join(self.projected, ".codex")):
            os.makedirs(d)
        self.now = int(time.time())
        patches = [mock.patch.dict(os.environ, {"HOME": self.home}),
                   mock.patch.object(lc, "CACHE_DIR", self.cache)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.config = {"projected_login_dir": self.projected, "claude_bin": self.cli("claude", 0, json.dumps({"loggedIn": True, "email": EMAIL})),
                       "codex_bin": self.cli("codex", 0, "Logged in using ChatGPT")}
        for provider in ("claude", "codex"):
            self.observed(provider, self.now - 60)
            self.projection(provider, self.now - 30)

    def cli(self, name, code, out):
        """A fake CLI that also prints a secret on stderr, which must never reach a log."""
        return write_script(self.tmp, name, "#!/bin/sh\necho '%s'\necho 'token %s' >&2\nexit %d\n"
                            % (out, SECRET, code))

    def observed(self, provider, when):
        home = os.path.join(self.home, "." + provider)
        os.makedirs(home, exist_ok=True)
        with open(lc._cache_path(provider, home), "w") as fh:
            json.dump({"tried_at": when, "reading": {"observed_at": when}}, fh)

    def projection(self, provider, mtime):
        path = os.path.join(self.projected, "." + provider,
                            ".credentials.json" if provider == "claude" else "auth.json")
        with open(path, "w") as fh:
            fh.write(SECRET)
        os.utime(path, (mtime, mtime))

    def health(self, provider):
        return lc.login_health(provider, self.config, self.now)

    def test_projection_is_optional(self):
        self.config.pop("projected_login_dir")
        self.assertEqual(self.health("claude"), "healthy")

    def test_healthy(self):
        self.assertEqual((self.health("claude"), self.health("codex")), ("healthy", "healthy"))

    def test_signed_out(self):
        self.config["claude_bin"] = self.cli("claude", 1, json.dumps({"loggedIn": False}))
        self.config["codex_bin"] = self.cli("codex", 1, "Not logged in")
        self.assertEqual((self.health("claude"), self.health("codex")), ("signed-out", "signed-out"))

    def test_codex_not_logged_in_with_exit_zero_is_signed_out(self):
        self.config["codex_bin"] = self.cli("codex", 0, "Not logged in")
        self.assertEqual(self.health("codex"), "signed-out")

    def test_status_check_failures_are_unverified(self):
        self.config["claude_bin"] = self.cli("claude", 0, "not json")
        self.config["codex_bin"] = self.cli("codex", 2, "server error")
        self.assertEqual((self.health("claude"), self.health("codex")), ("unverified", "unverified"))
        self.config["claude_bin"] = os.path.join(self.tmp, "missing")
        self.assertEqual(self.health("claude"), "unverified")

    def test_no_recent_authenticated_request_is_unverified(self):
        self.observed("claude", self.now - 901)
        self.assertEqual(self.health("claude"), "unverified")
        os.remove(lc._cache_path("codex", os.path.join(self.home, ".codex")))
        self.assertEqual(self.health("codex"), "unverified")

    def test_stale_or_missing_worker_copy(self):
        self.projection("claude", self.now - 181)
        self.assertEqual(self.health("claude"), "worker-stale")
        os.remove(os.path.join(self.projected, ".codex", "auth.json"))
        self.assertEqual(self.health("codex"), "worker-stale")

    def test_status_check_timeout_is_unverified(self):
        with mock.patch.object(lc.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 10)):
            self.assertEqual(self.health("claude"), "unverified")

    def test_secrets_never_logged_or_sent(self):
        self.config.update(machine="collector", login_health=True, login_alert={"desk": self.tmp},
                           sources=[])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            payload = lc.collect(self.config)
            self.config["claude_bin"] = self.cli("claude", 1, json.dumps({"loggedIn": False, "email": EMAIL}))
            for m in range(5):
                payload = lc.collect(self.config)
                lc.run_login_alert(self.config, payload["login_health"], self.now + 60 * m,
                                   os.path.join(self.cache, "login-alert.json"),
                                   lambda args, q="": (False, "desk: refused"))
        self.assertEqual(payload["login_health"], {"claude": "signed-out", "codex": "healthy"})
        logged = out.getvalue() + err.getvalue()
        self.assertIn("retrying next run: desk: refused", logged)
        for text in (logged, json.dumps(payload)):
            self.assertNotIn(SECRET, text)
            self.assertNotIn(EMAIL, text)
        with open(os.path.join(self.cache, "login-alert.json")) as fh:
            self.assertNotIn(SECRET, fh.read())


class MachineIsolation(unittest.TestCase):
    def test_recovery_on_shared_desk(self):
        desk = FakeDesk()
        def advance(machine, state, health, start, stop):
            for minute in range(start, stop):
                state = lc.login_alert_step({"claude": health}, T0 + minute * 60,
                                            state, desk, lambda _: None, machine=machine)
            return state

        first = advance("east", {}, "signed-out", 0, 4)
        second = advance("west", first, "signed-out", 4, 8)
        self.assertEqual(len(desk.open_keys()), 2)
        self.assertIn("west", desk.opened()[-1][1])
        advance("west", second, "healthy", 8, 14)
        self.assertEqual(desk.open_keys(), [first["claude"]["open"]])
