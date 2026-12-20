"""Tests for collect.py. They never call Haiku, GitHub or the real data folder."""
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


def message(kind, content, at="2026-12-02T10:00:00Z", **extra):
    return {"type": kind, "timestamp": at, "message": {"content": content, **extra}}


def pr_call(number, call_id):
    return [message("assistant", [{"type": "tool_use", "id": call_id, "input": {"command": "git push -u origin x && gh pr create --base main"}}],
                    id=call_id, model="m", usage={"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 99}),
            message("user", [{"type": "tool_result", "tool_use_id": call_id, "content": f"https://github.com/octo/{REPO}/pull/{number}"}],
                    at="2026-12-02T10:01:00Z")]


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

    def test_run_needs_exactly_one_pr(self):
        event = collect.run_event(pr_call(8, "a"), [])
        self.assertEqual((event["pr"], event["tokens"], event["minutes"], event["pattern"]), (8, 3, 1.0, "single"))
        metrics.validate_event(event)
        self.assertIsNone(collect.run_event(pr_call(8, "a") + pr_call(9, "b"), []))
        self.assertIsNone(collect.run_event([], []))


if __name__ == "__main__":
    unittest.main()
