"""Usage history tests: limit lines, spend reader dedupe rules, weeks, hub import. Run: python3 -m unittest -v"""
import hashlib
import json
import os
import sys
from unittest.mock import patch
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "history"))
import limits_gather  # noqa: E402
import spend_reader  # noqa: E402
import usage_history  # noqa: E402


def write_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(value, fh)


def lines(path):
    return list(usage_history.read_jsonl(path))


READING = {"observed_at": 1796438159, "source": "usage-api", "plan": "max",
           "five_hour": {"used_percent": 40.0, "resets_at": 1796450000},
           "weekly": {"used_percent": 14.0, "resets_at": 1796965199}, "credits": None,
           "scoped": [{"name": "Fable", "used_percent": 2.0, "resets_at": 1796965199}]}


class LimitsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_gather_reads_the_cache_the_collector_keys_by_home(self):
        home = os.path.join(self.tmp, "claude-home")
        os.makedirs(home)
        cache = os.path.join(self.tmp, "cache")
        key = hashlib.sha256(os.path.realpath(home).encode()).hexdigest()[:16]
        write_json(os.path.join(cache, "claude-usage-%s.json" % key), {"tried_at": 1, "reading": READING})
        config = os.path.join(self.tmp, "config.json")
        write_json(config, {"machine": "node-a", "sources": [
            {"provider": "claude", "account": "Personal", "home": home},
            {"provider": "codex", "account": "Personal", "home": os.path.join(self.tmp, "no-cache")}]})
        got = limits_gather.gather(config, cache)
        self.assertEqual(got["machine"], "node-a")
        self.assertEqual([(r["provider"], r["account"]) for r in got["readings"]], [("claude", "Personal")])

    def test_one_line_per_window_and_only_changes_are_appended(self):
        gathered = {"readings": [{"provider": "claude", "account": "Personal", "home": "~/.claude",
                                  "reading": READING}]}
        rows = usage_history.limit_rows("node-a", gathered)
        self.assertEqual(sorted(r["window"] for r in rows), ["5h", "Fable", "week"])
        self.assertEqual(len(usage_history.record_limits(self.tmp, rows, 100)), 3)
        self.assertEqual(usage_history.record_limits(self.tmp, rows, 200), [])   # unchanged: nothing

        moved = dict(READING, observed_at=READING["observed_at"] + 600,
                     weekly={"used_percent": 15.0, "resets_at": 1796965199})
        rows = usage_history.limit_rows("node-a", {"readings": [dict(gathered["readings"][0], reading=moved)]})
        fresh = usage_history.record_limits(self.tmp, rows, 300)
        self.assertEqual([(r["window"], r["used_percent"]) for r in fresh], [("week", 15.0)])
        path = os.path.join(self.tmp, "limits-node-a-2026-12.jsonl")
        self.assertEqual(len(lines(path)), 4)

    def test_append_after_a_torn_last_line_keeps_the_new_rows(self):
        path = os.path.join(self.tmp, "x.jsonl")
        with open(path, "w") as fh:
            fh.write('{"a":1}\n{"a":2')                         # a crash mid-write
        usage_history.append_jsonl(path, [{"a": 3}, {"a": 4}])
        self.assertEqual(lines(path), [{"a": 1}, {"a": 3}, {"a": 4}])


# ---------------------------------------------------------------- spend reader fixtures

HOME = "/demo"
NOW = 1796241600            # 2026-12-02 12:00 Pacific


def claude_line(msg_id, req_id, out, ts="2026-11-30T18:00:00Z", inp=10, cr=1000, cw=50,
                cwd=HOME + "/projects/demo/worktrees/x", model="claude-opus-5-5"):
    return {"type": "assistant", "timestamp": ts, "cwd": cwd, "requestId": req_id,
            "message": {"id": msg_id, "model": model, "role": "assistant",
                        "usage": {"input_tokens": inp, "output_tokens": out,
                                  "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw}}}


def tc(total, last, ts="2026-11-30T18:00:00Z"):
    """A Codex token_count event: total and last are [input, cached, output, reasoning]."""
    def usage(v):
        return {"input_tokens": v[0], "cached_input_tokens": v[1], "output_tokens": v[2],
                "reasoning_output_tokens": v[3], "total_tokens": v[0] + v[2]}
    info = {"total_token_usage": usage(total) if total else None, "last_token_usage": usage(last) if last else None}
    return {"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "info": info}}


def meta(sid, cwd=HOME + "/team/app", **extra):
    return {"timestamp": "2026-11-30T17:00:00Z", "type": "session_meta", "payload": dict({"id": sid, "cwd": cwd}, **extra)}


def turn(turn_id, model="gpt-6.2-sol", cwd=HOME + "/team/app"):
    return {"timestamp": "2026-11-30T17:00:01Z", "type": "turn_context",
            "payload": {"turn_id": turn_id, "model": model, "cwd": cwd}}


class SpendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.claude = os.path.join(self.tmp, "claude")
        self.codex = os.path.join(self.tmp, "codex")
        self.state = None

    def put(self, rel, entries, mode="w"):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode) as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")
        return path

    def run_reader(self, now=NOW, max_bytes=None):
        result = spend_reader.run({"state": self.state, "now": now, "home": HOME, "max_bytes": max_bytes,
                                   "claude_home": self.claude, "codex_home": self.codex})
        self.state = json.loads(json.dumps(result["state"]))      # as it travels: through JSON
        return result

    def totals(self, rows, field):
        out = {}
        for r in rows:
            out[(r["provider"], r["model"])] = out.get((r["provider"], r["model"]), 0) + r[field]
        return out

    # Claude ---------------------------------------------------------------

    def test_claude_streamed_copies_count_once_with_the_largest_values(self):
        self.put("claude/projects/p/a.jsonl", [claude_line("m1", "r1", 5), claude_line("m1", "r1", 120),
                                               claude_line("m1", "r1", 40), claude_line("m2", "r2", 7)])
        result = self.run_reader()
        self.assertEqual(self.totals(result["closed"], "output"), {("claude", "claude-opus-5-5"): 127})
        self.assertEqual(self.totals(result["closed"], "cache_read"), {("claude", "claude-opus-5-5"): 2000})
        self.assertEqual(self.totals(result["closed"], "messages"), {("claude", "claude-opus-5-5"): 2})
        self.assertEqual(result["closed"][0]["folder"], "projects/demo")

    def test_claude_same_reply_in_two_files_counts_once(self):
        self.put("claude/projects/p/a.jsonl", [claude_line("m1", "r1", 100)])
        self.put("claude/projects/q/b.jsonl", [claude_line("m1", "r1", 100), claude_line("m9", "r9", 1)])
        result = self.run_reader()
        self.assertEqual(self.totals(result["closed"], "output"), {("claude", "claude-opus-5-5"): 101})

    def test_claude_same_message_id_with_another_request_id_counts_twice(self):
        self.put("claude/projects/p/a.jsonl", [claude_line("m1", "r1", 100), claude_line("m1", "r2", 100)])
        self.assertEqual(self.totals(self.run_reader()["closed"], "output"), {("claude", "claude-opus-5-5"): 200})

    def test_claude_input_comes_from_the_copy_that_reports_the_cache_split(self):
        bare = claude_line("m1", "r1", 10, inp=900)
        del bare["message"]["usage"]["cache_read_input_tokens"]
        del bare["message"]["usage"]["cache_creation_input_tokens"]
        self.put("claude/projects/p/a.jsonl", [claude_line("m1", "r1", 10, inp=4), bare])
        self.assertEqual(self.totals(self.run_reader()["closed"], "input"), {("claude", "claude-opus-5-5"): 4})

    def test_claude_reply_finishing_after_a_run_adds_only_the_difference(self):
        path = self.put("claude/projects/p/a.jsonl", [claude_line("m1", "r1", 5, ts="2026-12-02T18:00:00Z")])
        first = self.run_reader(now=NOW)
        self.assertEqual(self.totals(first["today"], "output"), {("claude", "claude-opus-5-5"): 5})
        size = os.path.getsize(path)
        self.put("claude/projects/p/a.jsonl", [claude_line("m1", "r1", 120, ts="2026-12-02T18:00:01Z")], mode="a")
        second = self.run_reader(now=NOW + 86400)           # the next day: 2026-12-02 is closed
        self.assertEqual(second["stats"]["bytes"], os.path.getsize(path) - size)   # only what grew
        self.assertEqual(self.totals(second["closed"], "output"), {("claude", "claude-opus-5-5"): 120})
        self.assertEqual(self.totals(second["closed"], "messages"), {("claude", "claude-opus-5-5"): 1})

    def test_finished_days_are_handed_back_once(self):
        self.put("claude/projects/p/a.jsonl", [claude_line("m1", "r1", 5)])
        self.assertEqual(len(self.run_reader()["closed"]), 1)
        again = self.run_reader()
        self.assertEqual((again["closed"], again["stats"]["bytes"]), ([], 0))
        # a copy of an old reply in a new file (a fork) is not counted again
        self.put("claude/projects/p/fork.jsonl", [claude_line("m1", "r1", 5)])
        self.assertEqual(self.run_reader()["closed"], [])

    def test_claude_entry_without_message_id_counts_once_when_read_again(self):
        today = "2026-12-02T18:00:00Z"
        bare = claude_line("m1", "r1", 5, ts=today)
        del bare["message"]["id"]
        bare["uuid"] = "u-1"
        nouuid = claude_line("m2", "r2", 7, ts=today)
        del nouuid["message"]["id"]
        self.put("claude/projects/p/a.jsonl", [bare, nouuid, claude_line("m3", "r3", 11, ts=today)])
        self.run_reader()
        self.put("claude/projects/p/a.jsonl", [bare, nouuid])      # truncated in place: read from the start
        result = self.run_reader()
        self.assertGreater(result["stats"]["bytes"], 0)
        self.assertEqual(self.totals(result["today"], "output"), {("claude", "claude-opus-5-5"): 23})
        self.assertEqual(self.totals(result["today"], "messages"), {("claude", "claude-opus-5-5"): 3})

    # Codex ----------------------------------------------------------------

    def test_codex_running_totals_duplicates_and_out_of_order_snapshots(self):
        self.put("codex/sessions/2026/11/30/rollout-a.jsonl", [
            meta("s1"), turn("t1"),
            tc([100, 60, 10, 2], [100, 60, 10, 2]),
            tc([100, 60, 10, 2], [100, 60, 10, 2]),      # same total again: skipped
            tc([250, 160, 20, 4], [150, 100, 10, 2]),
            tc([240, 150, 20, 4], [150, 100, 10, 2]),    # stale, slightly lower total: skipped
            tc([400, 260, 30, 6], [150, 100, 10, 2]),
            tc([400, 260, 30, 6], [0, 0, 0, 0]),         # zero increment: skipped
            tc([60, 0, 5, 0], [60, 0, 5, 0])])           # a real reset (far lower): counted
        rows = self.run_reader()["closed"]
        self.assertEqual(self.totals(rows, "input"), {("codex", "gpt-6.2-sol"): 400 - 260 + 60})   # uncached
        self.assertEqual(self.totals(rows, "cache_read"), {("codex", "gpt-6.2-sol"): 260})
        self.assertEqual(self.totals(rows, "output"), {("codex", "gpt-6.2-sol"): 35})
        self.assertEqual(self.totals(rows, "messages"), {("codex", "gpt-6.2-sol"): 4})
        self.assertEqual(rows[0]["folder"], "team/app")

    def test_codex_session_in_sessions_and_archived_counts_once(self):
        entries = [meta("s1"), turn("t1"), tc([100, 0, 10, 0], [100, 0, 10, 0]), tc([300, 0, 30, 0], [200, 0, 20, 0])]
        self.put("codex/sessions/2026/11/30/rollout-a.jsonl", entries)
        self.put("codex/archived_sessions/rollout-a.jsonl", entries)
        result = self.run_reader()
        self.assertEqual(self.totals(result["closed"], "output"), {("codex", "gpt-6.2-sol"): 30})
        self.assertEqual(result["stats"]["codex_session_copies"], 2)

    def test_codex_session_copy_with_last_only_events_counts_once(self):
        entries = [meta("s1"), turn("t1"), tc([100, 0, 10, 0], [100, 0, 10, 0]),
                   tc(None, [50, 0, 5, 0]), tc(None, [20, 0, 2, 0])]
        self.put("codex/sessions/2026/11/30/rollout-a.jsonl", entries)
        self.put("codex/archived_sessions/rollout-a.jsonl", entries)
        result = self.run_reader()
        self.assertEqual(self.totals(result["closed"], "output"), {("codex", "gpt-6.2-sol"): 17})
        self.assertEqual(result["stats"]["codex_session_copies"], 3)

    def test_codex_file_moved_to_the_archive_is_not_read_again(self):
        path = self.put("codex/sessions/2026/11/30/rollout-a.jsonl",
                        [meta("s1"), turn("t1"), tc([100, 0, 10, 0], [100, 0, 10, 0])])
        self.assertEqual(self.totals(self.run_reader()["closed"], "output"), {("codex", "gpt-6.2-sol"): 10})
        os.makedirs(os.path.join(self.codex, "archived_sessions"))
        os.rename(path, os.path.join(self.codex, "archived_sessions", "rollout-a.jsonl"))
        again = self.run_reader()
        self.assertEqual((again["stats"]["bytes"], again["closed"], again["stats"]["late_dropped"]), (0, [], 0))

    def test_codex_fork_skips_the_replayed_parent_history(self):
        child = "00000002-0000-7000-8000-000000000001"
        parent_turn = "00000001-0000-7000-8000-000000000000"     # minted before the child
        own_turn = "00000003-0000-7000-8000-000000000002"        # minted after it
        self.put("codex/sessions/2026/11/30/rollout-child.jsonl", [
            meta(child, source={"subagent": {"thread_spawn": {"parent_thread_id": "00000001-0000-7000-8000-00000000000p"}}}),
            turn(parent_turn, model="parent-model"),
            tc([1000, 0, 100, 0], [1000, 0, 100, 0]),              # the parent's, replayed
            turn(own_turn),
            tc([1000, 0, 100, 0], [1000, 0, 100, 0]),              # still the inherited total
            tc([1300, 0, 130, 0], [300, 0, 30, 0])])
        rows = self.run_reader()["closed"]
        self.assertEqual(self.totals(rows, "output"), {("codex", "gpt-6.2-sol"): 30})

    def test_codex_rollout_replaced_at_the_same_path_counts_once(self):
        today = "2026-12-02T18:00:00Z"
        first = [meta("s1"), turn("t1"), tc([100, 0, 10, 0], [100, 0, 10, 0], ts=today),
                 tc([300, 0, 30, 0], [200, 0, 20, 0], ts=today)]
        path = self.put("codex/sessions/2026/12/02/rollout-a.jsonl", first)
        self.assertEqual(self.totals(self.run_reader()["today"], "output"), {("codex", "gpt-6.2-sol"): 30})
        ino = os.stat(path).st_ino
        new = self.put("codex/new.jsonl", first + [tc([450, 0, 45, 0], [150, 0, 15, 0], ts=today)])
        os.replace(new, path)                                   # a new inode at the same path
        self.assertNotEqual(os.stat(path).st_ino, ino)
        result = self.run_reader()
        self.assertEqual(self.totals(result["today"], "output"), {("codex", "gpt-6.2-sol"): 45})
        self.assertEqual(self.totals(result["today"], "messages"), {("codex", "gpt-6.2-sol"): 3})
        # and it reads on from there like any file
        self.put("codex/sessions/2026/12/02/rollout-a.jsonl", [tc([500, 0, 50, 0], [50, 0, 5, 0], ts=today)], mode="a")
        self.assertEqual(self.totals(self.run_reader()["today"], "messages"), {("codex", "gpt-6.2-sol"): 4})

    def test_codex_rollout_truncated_in_place_is_read_again_once(self):
        today = "2026-12-02T18:00:00Z"
        path = self.put("codex/sessions/2026/12/02/rollout-a.jsonl", [
            meta("s1"), turn("t1"), tc([100, 0, 10, 0], [100, 0, 10, 0], ts=today),
            tc([300, 0, 30, 0], [200, 0, 20, 0], ts=today), tc([400, 0, 40, 0], [100, 0, 10, 0], ts=today)])
        self.run_reader()
        ino, size = os.stat(path).st_ino, os.path.getsize(path)
        self.put("codex/sessions/2026/12/02/rollout-a.jsonl", [       # mode "w": same inode, shorter
            meta("s1"), turn("t1"), tc([400, 0, 40, 0], [100, 0, 10, 0], ts=today),
            tc([460, 0, 46, 0], [60, 0, 6, 0], ts=today)])
        self.assertEqual((os.stat(path).st_ino, os.path.getsize(path) < size), (ino, True))
        result = self.run_reader()
        self.assertEqual(self.totals(result["today"], "output"), {("codex", "gpt-6.2-sol"): 46})
        self.assertEqual(self.totals(result["today"], "messages"), {("codex", "gpt-6.2-sol"): 4})

    def test_claude_file_truncated_in_place_is_read_again_once(self):
        today = "2026-12-02T18:00:00Z"
        path = self.put("claude/projects/p/a.jsonl", [claude_line("m1", "r1", 5, ts=today),
                                                      claude_line("m2", "r2", 7, ts=today)])
        self.run_reader()
        self.put("claude/projects/p/a.jsonl", [claude_line("m3", "r3", 11, ts=today)])
        result = self.run_reader()
        self.assertGreater(result["stats"]["bytes"], 0)
        self.assertEqual(self.totals(result["today"], "output"), {("claude", "claude-opus-5-5"): 23})
        self.assertEqual(self.totals(result["today"], "messages"), {("claude", "claude-opus-5-5"): 3})
        self.put("claude/projects/p/a.jsonl", [claude_line("m1", "r1", 5, ts=today)])   # an old reply again
        self.assertEqual(self.totals(self.run_reader()["today"], "messages"), {("claude", "claude-opus-5-5"): 3})

    # Both -------------------------------------------------------------------

    def test_a_bounded_backfill_gives_the_same_totals_as_one_pass(self):
        self.put("claude/projects/p/a.jsonl", [claude_line("m%d" % i, "r", i, ts="2026-11-%02dT18:00:00Z" % (1 + i % 28))
                                               for i in range(1, 60)])
        self.put("codex/sessions/2026/11/30/rollout-a.jsonl",
                 [meta("s1"), turn("t1")] + [tc([100 * i, 0, 10 * i, 0], [100, 0, 10, 0]) for i in range(1, 40)])
        whole = self.run_reader()["closed"]
        self.state = None
        rows, chunks = [], 0
        while True:
            result = self.run_reader(max_bytes=3000)
            chunks += 1
            rows += result["closed"]
            if result["done"]:
                break
            self.assertEqual(result["closed"], [])           # nothing is handed back mid-backfill
        self.assertGreater(chunks, 3)
        self.assertEqual(sorted(map(json.dumps, rows)), sorted(map(json.dumps, whole)))

    def test_archive_copy_across_reset_and_later_growth(self):
        def usage(n, output):
            values = [n, 0, output, 0]
            return tc(values, values, ts="2026-12-02T18:00:00Z")

        entries = [meta("s1"), turn("t1"), usage(100, 10), usage(60, 5)]
        self.put("codex/sessions/rollout-a.jsonl", entries)
        archived = "codex/archived_sessions/rollout-a.jsonl"
        self.put(archived, entries)

        def totals():
            [row] = self.run_reader()["today"]
            return row["input"], row["output"], row["messages"]

        self.assertEqual(totals(), (160, 15, 2))
        self.assertEqual(totals(), (160, 15, 2))
        self.put(archived, [usage(30, 3)], mode="a")
        self.assertEqual(totals(), (190, 18, 3))
        self.put("codex/sessions/rollout-a.jsonl", [usage(30, 3)], mode="a")
        self.assertEqual(totals(), (190, 18, 3))

    def test_archive_arriving_after_day_closed_does_not_affect_new_day(self):
        entries = [meta("s1"), turn("t1"), tc([100, 0, 10, 0], [100, 0, 10, 0]),
                   tc([60, 0, 5, 0], [60, 0, 5, 0])]
        self.put("codex/sessions/rollout-a.jsonl", entries)
        [closed] = self.run_reader()["closed"]
        self.assertEqual((closed["input"], closed["output"]), (160, 15))
        entries.append(tc([90, 0, 8, 0], [30, 0, 3, 0], ts="2026-12-02T18:00:00Z"))
        self.put("codex/archived_sessions/rollout-a.jsonl", entries)
        for _ in range(12):
            result = self.run_reader(max_bytes=1)
            if result["done"]:
                break
        self.assertTrue(result["done"])
        [row] = result["today"]
        self.assertEqual((row["input"], row["output"]), (30, 3))

    def test_first_spend_without_finished_days(self):
        machine = usage_history.LOCAL
        data = os.path.join(self.tmp, "empty", "history")
        with patch.dict(os.environ, HOME=self.tmp):
            for _ in range(2):
                result = usage_history.spend_machine(data, machine, True, log=lambda _: None)
                self.assertTrue(result["done"])
                self.assertEqual(result["rows"], 0)
                with open(os.path.join(data, f"spend-today-{machine}.json")) as fh:
                    self.assertEqual(json.load(fh)["rows"], [])
                self.assertIsNotNone(usage_history.load_state(data, f"spend-{machine}.json", None))

    def test_first_spend_today_only(self):
        self.put("claude/projects/demo/a.jsonl", [
            claude_line("reply", "request", 12, ts="2026-12-02T18:00:00Z")])
        result = self.run_reader()
        self.assertEqual(result["closed"], [])
        data = os.path.join(self.tmp, "new")
        machine = usage_history.LOCAL
        with patch.object(usage_history, "run_script", return_value=result):
            usage_history.spend_machine(data, machine, True, log=lambda _: None)
        with open(os.path.join(data, f"spend-today-{machine}.json")) as fh:
            [row] = json.load(fh)["rows"]
        self.assertEqual(row["output"], 12)
        self.assertEqual(usage_history.load_state(data, f"spend-{machine}.json", None), result["state"])

    def test_spend_command_round_trip(self):
        row = claude_line("reply", "request", 22, ts="2020-01-02T12:00:00Z")
        row["message"]["content"] = "synthetic body"
        row["cwd"] = os.path.join(self.tmp, "projects", "demo")
        self.put(".claude/projects/sample/usage.jsonl", [row])
        write_json(os.path.join(self.tmp, ".config/limits-collector/config.json"),
                   {"sources": [{"home": "~/.claude", "account": "Example", "provider": "claude"}]})
        with patch.dict(os.environ, HOME=self.tmp):
            first = usage_history.spend_machine(self.tmp, usage_history.LOCAL, True, log=lambda _: None)
            second = usage_history.spend_machine(self.tmp, usage_history.LOCAL, True, log=lambda _: None)
        self.assertEqual((first["rows"], second["rows"]), (1, 0))
        [saved] = lines(os.path.join(self.tmp, f"spend-{usage_history.LOCAL}-2020-01.jsonl"))
        self.assertEqual((saved["account"], saved["output"]), ("Example", 22))
        state = usage_history.load_state(self.tmp, f"spend-{usage_history.LOCAL}.json", {})
        self.assertNotIn("synthetic body", json.dumps([saved, state]))

    def test_folder_of(self):
        f = spend_reader.folder_of
        self.assertEqual(f(HOME + "/projects/demo/worktrees/limits-dashboard/x", HOME), "projects/demo")
        self.assertEqual(f(HOME + "/team/sample-app/bot-workspaces/a", HOME), "team/sample-app")
        self.assertEqual(f("/tmp/claude-1000/s/1/scratchpad", HOME), "tmp")
        self.assertEqual(f(HOME, HOME), "~")
        self.assertEqual(f(None, HOME), "unknown")

    def test_record_spend_skips_a_day_already_written(self):
        row = {"day": "2026-11-30", "provider": "claude", "folder": "tmp", "model": "claude-opus-5-5",
               "input": 1, "output": 1, "cache_read": 0, "cache_write": 0, "reasoning": 0, "messages": 1}
        self.assertEqual(len(usage_history.record_spend(self.tmp, "node-a", [row])), 1)
        self.assertEqual(usage_history.record_spend(self.tmp, "node-a", [row]), [])
        self.assertEqual(len(lines(os.path.join(self.tmp, "spend-node-a-2026-11.jsonl"))), 1)


# ---------------------------------------------------------------- weeks

R = 1796634000          # a weekly reset
H = 3600


def limit(t, used, reset=R, window="week", account="Team", machine="node-b"):
    return {"machine": machine, "provider": "claude", "account": account, "home": "~/.claude",
            "window": window, "observed_at": t, "used_percent": used, "resets_at": reset}


class WeeksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def write_limits(self, rows):
        usage_history.append_jsonl(os.path.join(self.tmp, "limits-node-b-2026-12.jsonl"), rows)

    def test_a_week_is_summed_up_once_after_its_reset(self):
        self.write_limits([
            limit(R - 7 * 86400 + H, 10.0), limit(R - 48 * H, 100.0),
            limit(R - 47 * H, 100.0, reset=R + 1),                     # resets_at moved a second: same week
            limit(R - 30 * H, 60.0, account="Lab"),
            limit(R - 4 * H, 50.0, window="5h", reset=R - H),          # 5-hour windows are not weeks
            limit(R + H, 3.0, reset=R + 7 * 86400)])                   # the next week, still running
        self.assertEqual(usage_history.record_weeks(self.tmp, R - 60), [])   # before the reset: nothing
        weeks = usage_history.record_weeks(self.tmp, R + 2 * H)
        got = {w["account"]: (w["peak_percent"], w["percent_at_reset"], w["hours_at_100"], w["points_lost"], w["partial"])
               for w in weeks}
        self.assertEqual(got, {"Team": (100.0, 100.0, 48.0, 0.0, False), "Lab": (60.0, 60.0, 0.0, 40.0, True)})
        self.assertEqual(usage_history.record_weeks(self.tmp, R + 3 * H), [])   # written once
        self.assertEqual(len(lines(os.path.join(self.tmp, "weeks.jsonl"))), 2)

    def test_hub_history_imports_once_and_feeds_the_weeks(self):
        hub = os.path.join(self.tmp, "import", "hub-history.jsonl")
        os.makedirs(os.path.dirname(hub))
        rows = [{"id": 1, "provider": "claude", "account": "Team", "machine": "node-b",
                 "observed_at": R - 3 * 86400, "five_used": 20.0, "five_reset": R - 3 * 86400 + 4 * H,
                 "week_used": 70.0, "week_reset": R, "credits": None},
                {"id": 2, "provider": "claude", "account": "Team", "machine": "node-b",
                 "observed_at": R - H, "five_used": None, "five_reset": None,
                 "week_used": 85.0, "week_reset": R, "credits": None}]
        with open(hub, "w") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in rows))
        self.assertEqual(len(usage_history.import_hub(self.tmp, hub)), 3)
        self.assertEqual(usage_history.import_hub(self.tmp, hub), [])      # nothing twice
        os.remove(os.path.join(self.tmp, ".state", "hub-import.json"))     # a crash before last_id was saved
        self.assertEqual(usage_history.import_hub(self.tmp, hub), [])      # the hub ids already appended
        path = os.path.join(self.tmp, "limits-node-b-%s.jsonl" % usage_history.month_of(R - H))
        with open(path) as fh:
            kept = [line for line in fh if '"window":"week"' not in line or '"hub_id":1,' not in line]
        with open(path, "w") as fh:                                       # a crash between a row's two lines
            fh.writelines(kept)
        os.remove(os.path.join(self.tmp, ".state", "hub-import.json"))
        self.assertEqual([(r["hub_id"], r["window"]) for r in usage_history.import_hub(self.tmp, hub)], [(1, "week")])
        self.assertEqual(len(lines(os.path.join(self.tmp, "limits-node-b-%s.jsonl"
                                                % usage_history.month_of(R - H)))), 3)
        weeks = usage_history.record_weeks(self.tmp, R + H)
        self.assertEqual([(w["window"], w["peak_percent"], w["points_lost"]) for w in weeks], [("week", 85.0, 15.0)])


if __name__ == "__main__":
    unittest.main()
