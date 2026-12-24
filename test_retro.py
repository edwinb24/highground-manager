"""Tests for retro.py. They never call Claude or read the real logs, skills or data folder."""
import datetime as dt
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing_settings  # noqa: F401 - must come first
import metrics
import retro

MONDAY = dt.datetime(2026, 12, 14, 15, 0, tzinfo=dt.timezone.utc)
EXTRACT = "import sys; open(sys.argv[sys.argv.index('--out') + 1], 'w').write('text'); print('1 session')"


class RetroTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.data, self.skills, self.calls = root / "data", root / "skills", []
        self.data.mkdir()
        for skill in retro.LISTS.values():
            (self.skills / skill).mkdir(parents=True)
            (self.skills / skill / "SKILL.md").write_text(f"---\nname: {skill}\n---\n\nRules of {skill} {{x}} $ARGUMENTS", encoding="utf-8")
            (self.skills / skill / "extract.py").write_text(EXTRACT, encoding="utf-8")
        self.now, self.broken, self.sessions = MONDAY, "", [{"path": "a.jsonl"}]
        for target, name, value in ((retro, "DATA", self.data), (retro, "SKILLS", self.skills), (retro, "ask", self.ask),
                                    (retro.metrics, "now_utc", lambda: self.now), (retro.friction, "update", lambda *_: 0),
                                    (retro.friction, "worst", lambda *_: self.sessions)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ask(self, prompt, schema, tools, minutes, budget):
        """A writer returns two suggestions, and a ranking agent turns the order around."""
        if schema is retro.WRITER_SCHEMA:
            skill = next(s for s in sorted(retro.LISTS.values(), key=len, reverse=True) if f"Rules of {s} " in prompt)
            self.calls.append((skill, tools, prompt))
            if self.broken == skill:
                raise RuntimeError("no answer")
            return {"suggestions": [{"suggestion": f"{skill} {n}", "why": "w", "evidence": "e", "fix": "token=abc123", "level": "", "repo": ""} for n in (1, 2)]}, 1.0
        rows = json.loads(prompt.split("<suggestions>\n")[1].split("\n</suggestions>")[0])
        self.calls.append(("top" if "rank" in rows[0] else "rank", tools, prompt))
        return {"ranking": [row["id"] for row in reversed(rows)], "dropped": []}, 0.1

    def events(self, kind="retro"):
        return [e for e in metrics.read_jsonl(self.data / "events.jsonl") if e["kind"] == kind]

    def test_seven_agents_fill_the_lists_and_the_top_10(self):
        self.assertEqual(retro.main(), 0)
        self.assertEqual(sorted(name for name, _, _ in self.calls), ["conversation-retro", "rank", "rank", "rank", "retro", "top", "went-wrong-retro"])
        self.assertEqual({name: tools for name, tools, _ in self.calls if name in ("rank", "top", "retro")}, {"rank": "", "top": "", "retro": "Read,Grep,Glob"})
        events = self.events()
        ranks = {(e["list"], e["rank"]): e["suggestion"] for e in events}
        self.assertEqual((len(events), ranks["went_wrong", 1], ranks["conversation", 2]), (6, "went-wrong-retro 2", "conversation-retro 1"))
        self.assertEqual(sorted(e["top"] for e in events), [1, 2, 3, 4, 5, 6])
        self.assertNotIn("abc123", json.dumps(events))
        self.assertEqual([(e["cost"], e["since"]) for e in self.events("retro_run")], [(3.4, "2026-12-07T15:00:00+00:00")])

    def test_it_runs_once_a_week_and_goes_on_where_it_stopped(self):
        retro.main()
        self.now += dt.timedelta(days=1)
        self.calls.clear()
        self.assertEqual((retro.main(), self.calls), (0, []))
        self.now += dt.timedelta(days=9)  # Thursday of the next week
        retro.main()
        self.assertEqual(self.events("retro_run")[1]["since"], "2026-12-14T15:00:00+00:00")

    def test_a_failed_run_saves_nothing_and_repeats_only_the_failed_part(self):
        self.broken = "retro"
        self.assertEqual((retro.main(), self.events()), (1, []))
        self.broken = ""
        self.calls.clear()
        self.now += dt.timedelta(days=1)
        self.assertEqual(retro.main(), 0)
        self.assertEqual([name for name, _, _ in self.calls], ["retro", "rank", "top"])
        self.assertEqual(len(self.events()), 6)

    def test_it_stops_after_three_failures_until_the_next_week(self):
        self.broken = "retro"
        for _ in range(4):
            retro.main()
        self.assertEqual(sum(name == "retro" for name, _, _ in self.calls), retro.MAX_TRIES)
        self.broken, self.now = "", self.now + dt.timedelta(days=7)
        self.assertEqual(retro.main(), 0)
        self.assertEqual(self.events("retro_run")[0]["since"], "2026-12-14T15:00:00+00:00")  # 7 days: no run finished before

    def test_a_list_without_sources_starts_no_agent(self):
        self.sessions = []
        for skill in ("conversation-retro", "went-wrong-retro"):
            (self.skills / skill / "extract.py").write_text(EXTRACT.replace("'text'", "''"), encoding="utf-8")
        self.assertEqual((retro.main(), self.calls, self.events()), (0, [], []))
        self.assertEqual(len(self.events("retro_run")), 1)

    def test_the_writer_gets_the_skill_and_the_earlier_decisions(self):
        for event in ({"kind": "retro", "id": "a", "suggestion": "Old idea", "at": "2026-12-07T15:00:00+00:00"},
                      {"kind": "retro_status", "id": "a", "status": "rejected", "at": "2026-12-08T15:00:00+00:00"}):
            metrics.append_event(self.data, event)
        retro.main()
        prompt = next(prompt for name, _, prompt in self.calls if name == "went-wrong-retro")
        self.assertIn("[rejected, 2026-12-08] Old idea (suggested 2026-12-07)", prompt)
        self.assertIn("full history", prompt)
        self.assertNotIn("$ARGUMENTS", prompt)
        self.assertNotIn("name: went-wrong-retro", prompt)

    def test_a_save_that_breaks_is_logged_and_repeated_without_duplicates(self):
        real, left = metrics.append_event, [3]

        def locked(*args):
            left[0] -= 1
            if left[0] < 0:
                raise PermissionError("locked")
            return real(*args)

        with mock.patch.object(metrics, "append_event", locked):
            self.assertEqual(retro.main(), 1)
        self.assertIn("Failed: locked", (self.data / "retro.log").read_text(encoding="utf-8"))
        self.calls.clear()
        self.assertEqual((retro.main(), self.calls), (0, []))
        self.assertEqual((len(self.events()), len({e["id"] for e in self.events()}), len(self.events("retro_run"))), (6, 6, 1))

    def test_a_second_run_at_the_same_time_does_nothing(self):
        self.assertTrue(retro.take_lock())
        self.assertEqual((retro.main(), self.calls), (1, []))
        with mock.patch.object(retro.time, "time", lambda: 1e11):  # a lock that a dead run left behind
            self.assertEqual(retro.main(), 0)
        self.assertFalse((self.data / retro.LOCK_NAME).exists())

    def test_the_cost_of_a_failed_agent_counts(self):
        good = self.ask

        def expensive(prompt, schema, *rest):
            if self.broken and schema is retro.WRITER_SCHEMA and "Rules of retro " in prompt:
                raise retro.AgentError("over budget", 5.0)
            return good(prompt, schema, *rest)

        self.broken = "x"
        with mock.patch.object(retro, "ask", expensive):
            self.assertEqual(retro.main(), 1)
            self.broken = ""
            self.assertEqual(retro.main(), 0)
        self.assertEqual(self.events("retro_run")[0]["cost"], 8.4)

    def test_a_failed_friction_update_does_not_stop_the_run(self):
        with mock.patch.object(retro.friction, "update", side_effect=ValueError("bad log")):
            self.assertEqual(retro.main(), 0)
        self.assertIn("Friction was not updated: ValueError: bad log", (self.data / "retro.log").read_text(encoding="utf-8"))

    def test_threads_keep_every_log_line(self):
        with retro.ThreadPoolExecutor(3) as pool:
            list(pool.map(retro.log, [f"line {n}" for n in range(90)]))
        self.assertEqual(len((self.data / "retro.log").read_text(encoding="utf-8").splitlines()), 90)

    def test_the_order_ignores_unknown_ids_and_keeps_forgotten_ones(self):
        rows = [{"id": key, "suggestion": key} for key in "abcd"]
        answer = {"ranking": ["c", "x", "c", "a"], "dropped": [{"id": "b", "reason": "weak"}, {"id": "a", "reason": "?"}]}
        self.assertEqual([row["id"] for row in retro.in_order(rows, answer)], ["c", "a", "d"])
        many = [{"id": str(n), "suggestion": "x"} for n in range(12)]
        self.assertEqual(len(retro.in_order(many, {"ranking": [], "dropped": []})), retro.TOP)

    def test_a_dry_run_starts_no_agent_and_saves_nothing(self):
        self.assertEqual((retro.main(dry=True), self.calls), (0, []))
        self.assertFalse((self.data / "retro-state.json").exists())


class AskTests(unittest.TestCase):
    def ask(self, code=0, **result):
        done = subprocess.CompletedProcess([], code, json.dumps(result), "")
        with mock.patch.object(retro.subprocess, "run", return_value=done) as run:
            return retro.ask("prompt", retro.RANKER_SCHEMA, "", 1, "1"), run

    def test_returns_the_structured_answer_and_the_cost(self):
        (answer, cost), run = self.ask(structured_output={"ranking": []}, total_cost_usd=0.2)
        self.assertEqual((answer, cost), ({"ranking": []}, 0.2))
        self.assertNotIn("--allowedTools", run.call_args.args[0])

    def test_an_error_or_an_answer_without_structure_fails(self):
        for code, result in ((1, {}), (0, {"is_error": True, "structured_output": {}}), (0, {"result": "text"})):
            with self.assertRaises(RuntimeError):
                self.ask(code, **result)


if __name__ == "__main__":
    unittest.main()
