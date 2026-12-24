"""Tests for collect.py. They never call Haiku, GitHub or the real data folder."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing_settings  # noqa: F401 - must come first
import collect
import metrics

REPO = "weather-app"
TASK = f"Review PR #8 in {REPO}, branch feature/x"
FINAL = "CHANGES REQUESTED\n- `a.ts:1`: bad name"
FINDING = {"severity": "must-fix", "rule": "made-up.md", "file": "a.ts:1", "issue": "Bad name", "fix": "Rename"}
ANSWER = {"is_review": True, "repo": REPO, "pr": 8, "branch": "feature/x",
          "verdict": "changes_requested", "findings": [FINDING]}


MODEL = "claude-opus-5-5"
START = dt.datetime(2026, 12, 2, 10, 0, tzinfo=dt.timezone.utc)


def at(minute):
    return (START + dt.timedelta(minutes=minute)).isoformat()


def typed(minute, text="Do it"):
    return {"type": "user", "timestamp": at(minute), "message": {"content": text}}


def call(minute, command, answer, output=1_000_000, model=MODEL, **usage):
    return {"type": "assistant", "timestamp": at(minute), "message": {
        "id": answer, "model": model, "usage": {"output_tokens": output, "cache_read_input_tokens": 0, **usage},
        "content": [{"type": "tool_use", "id": answer, "input": {"command": command}}]}}


def result(minute, answer, text="ok"):
    return {"type": "user", "timestamp": at(minute), "message": {"content": [{"type": "tool_result", "tool_use_id": answer, "content": text}]}}


def board_task(name, pr=None, **extra):
    return {"id": name, "repo": REPO, "size": "small", "prLink": f"https://github.com/octo/{REPO}/pull/{pr}" if pr else "", **extra}


def move(name):
    return f"curl -X PATCH localhost/api/tasks/{name} -d in_progress"


class CollectTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        (self.data / "board.json").write_text('{"tasks": []}', encoding="utf-8")
        patcher = mock.patch.object(collect, "DATA", self.data)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_values_missing_from_the_log_are_dropped(self):
        clean = collect.clean_review({**ANSWER, "pr": 99, "branch": "feature/y"}, TASK, FINAL)
        self.assertIsNone(clean["pr"])
        self.assertEqual(clean["branch"], "")
        self.assertEqual((clean["findings"][0]["rule"], clean["findings"][0]["file"]), ("", "a.ts:1"))

    def test_wrong_verdict_or_repo_is_no_review(self):
        for change in ({"verdict": "approved"}, {"repo": "other"}, {"repo": "event-theme"}):
            self.assertFalse(collect.clean_review({**ANSWER, **change}, TASK, FINAL)["is_review"])

    def test_redacts_secrets(self):
        text = collect.redact("ghp_" + "a" * 36 + " API_KEY=hunter2 Bearer abc.def")
        for secret in ("aaaa", "hunter2", "abc.def"):
            self.assertNotIn(secret, text)

    def test_rounds_count_up_and_live_events_win(self):
        state, review = {"written": []}, collect.clean_review(ANSWER, TASK, FINAL)
        collect.save_review(review, "2026-12-02T10:00:00Z", state, False)
        collect.save_review(review, "2026-12-02T11:00:00Z", state, False)
        events = metrics.read_jsonl(self.data / metrics.EVENTS_NAME)
        self.assertEqual([e["round"] for e in events], [1, 2])
        metrics.append_event(self.data, {"kind": "review", "repo": REPO, "pr": 8, "round": 3, "verdict": "approved"})
        collect.save_review(review, "2026-12-02T12:00:00Z", state, False)
        self.assertEqual(len(metrics.read_jsonl(self.data / metrics.EVENTS_NAME)), 3)
        self.assertEqual(len(metrics.read_jsonl(self.data / metrics.ARCHIVE_NAME)), 2)

    def runs(self, rows, tasks, agents=(), branches=None, counted=None):
        events = collect.task_runs(rows, agents, tasks, branches or {}, counted or {})
        for event in events:
            metrics.validate_event(event)
        return {event["taskId"]: event for event in events}

    def test_a_session_is_split_between_its_tasks(self):
        rows = [typed(0), call(1, "ls", "a"), call(2, move("task-one"), "b"), result(4, "b"),
                typed(60, "Next"), call(61, move("task-two"), "c", output=500_000), result(62, "c")]
        out = self.runs(rows, [board_task("task-one", 8), board_task("task-two"), board_task("task-other")])
        self.assertEqual(set(out), {"task-one", "task-two"})
        self.assertEqual((out["task-one"]["cost"], out["task-one"]["tokens"], out["task-one"]["pr"]), (40, 2_000_000, 8))
        self.assertEqual((out["task-two"]["cost"], out["task-two"]["minutes"]), (10, 2))

    def test_waiting_for_the_user_does_not_count(self):
        rows = [typed(0), call(1, move("task-one"), "a"), result(2, "a"), typed(4, "Looks good"), call(5, "ls", "b"), result(45, "b")]
        self.assertEqual(self.runs(rows, [board_task("task-one")])["task-one"]["minutes"], 3)

    def test_tasks_of_a_batch_get_equal_shares(self):
        rows = [typed(0), call(2, move("task-one") + "; " + move("task-two"), "a")]
        out = self.runs(rows, [board_task("task-one"), board_task("task-two")])
        self.assertEqual([(e["cost"], e["minutes"]) for e in out.values()], [(10, 1), (10, 1)])

    def test_agents_belong_to_the_task_that_they_name(self):
        rows = [typed(0), call(1, move("task-one"), "a", output=0), call(2, move("task-two"), "b", output=0)]
        agents = [[typed(3, "Review task-one"), call(4, "ls", "c")], [typed(3, "Look around"), call(4, "ls", "d", output=250_000)]]
        out = self.runs(rows, [board_task("task-one"), board_task("task-two")], agents)
        self.assertEqual((out["task-one"]["cost"], out["task-one"]["agents"]), (20, 2))
        self.assertEqual(out["task-two"]["cost"], 5)

    def test_rows_count_once_and_only_until_the_task_is_done(self):
        rows = [typed(0), call(1, move("task-one"), "a"), call(1, "ls", "a"), call(30, "ls", "b")]
        closed = [board_task("task-one", doneAt=at(5))]
        self.assertEqual(self.runs(rows, closed)["task-one"]["cost"], 20)
        self.assertEqual(self.runs(rows, closed, counted={"task-one": at(1)}), {})
        canceled = [board_task("task-one", canceledAt=at(5))]  # a canceled task stops counting the same way
        self.assertEqual(self.runs(rows, canceled)["task-one"]["cost"], 20)

    def test_a_mention_is_not_work(self):
        self.assertEqual(self.runs([typed(0), call(1, "curl localhost/api/tasks/task-one", "a")], [board_task("task-one")]), {})

    def test_prices(self):
        usage = {"input_tokens": 10_000, "output_tokens": 10_000, "cache_read_input_tokens": 10_000,
                 "cache_creation_input_tokens": 20_000, "cache_creation": {"ephemeral_1h_input_tokens": 10_000}}
        self.assertAlmostEqual(collect.price_of(usage, MODEL), 0.04 + 0.2 + 0.002 + 0.05 + 0.08)
        self.assertAlmostEqual(collect.price_of({**usage, "speed": "fast"}, MODEL), 2 * 0.372)
        self.assertAlmostEqual(collect.price_of({"output_tokens": 1_000_000}, "claude-haiku-4-5-20251001"), 5)
        self.assertAlmostEqual(collect.price_of(usage, "claude-opus-5-6"), 0.372)
        self.assertAlmostEqual(collect.price_of(usage, "claude-sonnet-5-6"), 0.186)
        self.assertIsNone(collect.price_of(usage, "claude-unknown-9"))

    def test_a_model_without_a_price_gives_no_cost(self):
        with mock.patch.object(collect, "log") as log:
            self.assertEqual(self.runs([typed(0), call(1, move("task-one"), "a", model="claude-unknown-9")], [board_task("task-one")]), {})
        self.assertIn("claude-unknown-9", log.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
