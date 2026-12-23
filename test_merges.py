"""Tests for merges.py and the server's check for merged tasks. They never call GitHub or use the real data folder.

Run: python -m unittest test_merges
"""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import testing_settings  # noqa: F401 - must come first
import merges
import metrics
import server

PR = "https://github.com/octo/weather-app/pull/8"
COMMIT = "https://github.com/octo/weather-app/commit/9f6c6d2e72546c5a4319991e524102330200524d"


def gh(answer):
    """Replace gh: `answer` is its output, or the error that it raises."""
    kind = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
    return mock.patch.object(metrics, "run_gh", **kind)


class IsMergedTests(unittest.TestCase):
    def test_pull_request(self):
        for state, base, expected in (("MERGED", "main", True), ("OPEN", "main", False),
                                      ("CLOSED", "main", False), ("MERGED", "prod", False)):
            with self.subTest(state=state, base=base), gh(json.dumps({"state": state, "baseRefName": base})) as run:
                self.assertIs(merges.is_merged(PR), expected)
                self.assertEqual(run.call_args.args[0][:5], ["pr", "view", "8", "-R", "octo/weather-app"])

    def test_commit(self):
        for status, expected in (("behind\n", True), ("identical\n", True), ("ahead\n", False), ("diverged\n", False)):
            with self.subTest(status=status), gh(status) as run:
                self.assertIs(merges.is_merged(COMMIT), expected)
                self.assertIn("repos/octo/weather-app/compare/main...9f6c6d2e72546c5a4319991e524102330200524d", run.call_args.args[0])

    def test_commit_that_is_not_pushed_is_not_merged(self):
        with gh(RuntimeError("gh failed: gh: Not Found (HTTP 404)")):
            self.assertFalse(merges.is_merged(COMMIT))

    def test_other_gh_failures_are_raised(self):
        for link in (PR, COMMIT):
            with self.subTest(link=link), gh(RuntimeError("gh timed out")), self.assertRaises(RuntimeError):
                merges.is_merged(link)

    def test_other_links_do_not_call_gh(self):
        with gh("") as run:
            for link in ("", None, "https://example.com/octo/weather-app/pull/8", "https://github.com/octo/weather-app",
                         "https://github.com/-R/weather-app/tree/x", "text " + PR):
                self.assertFalse(merges.is_merged(link))
            run.assert_not_called()

    def test_link_with_a_page_after_the_number(self):
        with gh('{"state": "MERGED", "baseRefName": "main"}'):
            self.assertTrue(merges.is_merged(PR + "/files"))


class FinishMergedTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        for name, value in (("DATA_DIR", self.data), ("DATA_FILE", self.data / "board.json")):
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def board(self, *tasks):
        rows = [{"id": f"t{n}", "title": "A", "status": "review", "prLink": PR, "order": 1, "doneAt": None,
                 "createdAt": server.now_iso(), **task} for n, task in enumerate(tasks)]
        server.save_board({**json.loads(json.dumps(server.DEFAULT_BOARD)), "tasks": rows})

    def tasks(self):
        return server.read_board()["tasks"]

    def test_merged_task_moves_to_done(self):
        self.board({}, {"status": "done", "order": 4})
        with mock.patch.object(merges, "is_merged", return_value=True):
            self.assertEqual(server.finish_merged_tasks(), [])
        task = self.tasks()[0]
        self.assertEqual((task["status"], task["order"]), ("done", 5))
        self.assertTrue(task["doneAt"])
        line = json.loads((self.data / server.HISTORY_NAME).read_text(encoding="utf-8"))
        self.assertEqual((line["taskId"], line["from"], line["to"]), ("t0", "review", "done"))

    def test_task_that_is_not_merged_stays(self):
        self.board({})
        before = (self.data / "board.json").read_bytes()
        with mock.patch.object(merges, "is_merged", return_value=False):
            server.finish_merged_tasks()
        self.assertEqual((self.data / "board.json").read_bytes(), before)

    def test_only_reviewing_tasks_with_a_link_are_checked(self):
        others = [{"status": s} for s in server.STATUSES if s != "review"]
        self.board(*others, {"prLink": ""})
        with mock.patch.object(merges, "is_merged", return_value=True) as asked:
            server.finish_merged_tasks()
        asked.assert_not_called()
        self.assertEqual([t["status"] for t in self.tasks()], [o["status"] for o in others] + ["review"])

    def test_change_during_the_check_is_kept(self):
        self.board({}, {}, {})

        def ask(link):  # an edit arrives while GitHub answers; the lock must be free
            self.assertFalse(server.lock.locked())
            board = server.load_board()
            board["tasks"][0]["status"] = "development"
            board["tasks"][1]["prLink"] = PR.replace("8", "9")
            board["tasks"][2]["title"] = "New title"
            server.save_board(board)
            return True

        with mock.patch.object(merges, "is_merged", side_effect=ask):
            server.finish_merged_tasks()
        self.assertEqual([(t["status"], t["title"]) for t in self.tasks()],
                         [("development", "A"), ("review", "A"), ("done", "New title")])

    def test_one_failure_does_not_stop_the_other_tasks(self):
        self.board({}, {"prLink": COMMIT})
        with mock.patch.object(merges, "is_merged", side_effect=[RuntimeError("gh timed out"), True]):
            errors = server.finish_merged_tasks()
        self.assertEqual(errors, [f"{PR}: gh timed out"])
        self.assertEqual([t["status"] for t in self.tasks()], ["review", "done"])

    def test_watcher_continues_after_a_failure_and_prints_it_once(self):
        stop, runs = threading.Event(), []

        def check():
            runs.append(1)
            if len(runs) == 3:
                stop.set()
            raise ValueError("bad board")

        with mock.patch.object(server, "finish_merged_tasks", check), mock.patch.object(server, "MERGE_CHECK_SECONDS", 0), \
                mock.patch("builtins.print") as printed:
            server.watch_merges(stop)
        self.assertEqual(len(runs), 3)
        printed.assert_called_once()


if __name__ == "__main__":
    unittest.main()
