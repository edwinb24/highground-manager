"""Tests for server.py: status history, /api/metrics and /api/events.

Run: python -m unittest test_server
Uses a temporary data folder and a stub metrics module, never the real data.
"""
import datetime as dt
import json
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import testing_settings  # noqa: F401 - must come first
import server


def make_stub(calls):
    stub = types.ModuleType("metrics")

    def build_metrics(board, data_dir, force=False):
        calls.append({"force": force, "locked": server.lock.locked(), "tasks": len(board["tasks"]), "dir": Path(data_dir)})
        return {"metrics": [], "stale": False}

    def append_event(data_dir, event):
        if "kind" not in event:
            raise ValueError("kind is required")
        return {**event, "at": "2026-12-02T00:00:00+00:00"}

    stub.build_metrics = build_metrics
    stub.append_event = append_event
    return stub


class ServerCase(unittest.TestCase):
    stub = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        data = Path(self.tmp.name)
        self.data = data
        self.calls = []
        patches = [
            mock.patch.object(server, "DATA_DIR", data),
            mock.patch.object(server, "DATA_FILE", data / "board.json"),
        ]
        if self.stub:
            patches.append(mock.patch.dict(sys.modules, {"metrics": make_stub(self.calls)}))
        else:
            patches.append(mock.patch.dict(sys.modules, {"metrics": None}))  # import raises ImportError
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def call(self, method, path, body=None, headers=None, raw=None):
        h = {"Content-Type": "application/json"} if body is not None or raw is not None else {}
        h.update(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def history(self):
        f = self.data / server.HISTORY_NAME
        if not f.exists():
            return []
        return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]


class ReviewerAndChecklistTests(ServerCase):
    def create(self, **fields):
        return self.call("POST", "/api/tasks", {"title": "A", **fields})[1]

    def patch(self, task, **fields):
        return self.call("PATCH", f"/api/tasks/{task['id']}", fields)

    def test_reviewer_follows_the_size_at_creation(self):
        for size, reviewer in {"tiny": "robot", "small": "robot", "medium": "human", "large": "human", "": ""}.items():
            self.assertEqual(self.create(size=size)["reviewedBy"], reviewer, size)

    def test_new_size_changes_only_a_default_reviewer(self):
        task = self.create(size="small")
        self.assertEqual(self.patch(task, size="medium")[1]["reviewedBy"], "human")
        decided = self.create(size="tiny")
        self.patch(decided, reviewedBy="human")  # an agent asked for a human
        self.assertEqual(self.patch(decided, size="small")[1]["reviewedBy"], "human")

    def test_a_reviewer_sent_with_the_size_stays(self):
        task = self.create(size="medium")
        self.assertEqual(self.patch(task, size="small", reviewedBy="human")[1]["reviewedBy"], "human")
        self.assertEqual(self.create(size="medium", reviewedBy="robot")["reviewedBy"], "robot")
        self.assertEqual(self.patch(self.create(), size="medium", reviewedBy="")[1]["reviewedBy"], "human")

    def test_a_robot_does_not_pass_through_no_size_to_medium(self):
        task = self.create(size="small")
        self.patch(task, size="")
        self.assertEqual(self.patch(task, size="medium")[1]["reviewedBy"], "human")
        asked = self.create(reviewedBy="human")
        self.assertEqual(self.patch(asked, size="small")[1]["reviewedBy"], "human")

    def test_reviewer_values(self):
        task = self.create(size="small")
        self.assertEqual(self.patch(task, reviewedBy="\U0001F9D1")[1]["reviewedBy"], "human")
        self.assertEqual(self.patch(task, reviewedBy="\U0001F916")[1]["reviewedBy"], "robot")
        self.assertEqual(self.patch(task, reviewedBy="cat")[0], 400)

    def test_criteria_become_a_checklist_for_small_medium_and_large(self):
        text = "- One\n  more on one\n2. Two\nThree\n\n- [x] Four"
        expected = "- [ ] One\n  more on one\n- [ ] Two\n- [ ] Three\n\n- [x] Four"
        for size in ("small", "medium", "large"):
            self.assertEqual(self.create(size=size, successCriteria=text)["successCriteria"], expected, size)
        for size in ("tiny", ""):
            self.assertEqual(self.create(size=size, successCriteria=text)["successCriteria"], text, size)

    def test_ticks_stay_and_unchanged_text_is_left_alone(self):
        task = self.create(size="small", successCriteria="One\nTwo")
        self.assertEqual(self.patch(task, successCriteria="- [x] One\n- [ ] Two")[1]["successCriteria"], "- [x] One\n- [ ] Two")
        board = json.loads(server.DATA_FILE.read_text(encoding="utf-8"))
        board["tasks"][0]["successCriteria"] = "- Old text"
        server.DATA_FILE.write_text(json.dumps(board), encoding="utf-8")
        self.assertEqual(self.patch(task, title="B", successCriteria="- Old text")[1]["successCriteria"], "- Old text")


class DoneByTests(ServerCase):
    def create(self, **fields):
        return self.call("POST", "/api/tasks", {"title": "T", **fields})

    def test_an_agent_does_a_new_task(self):
        self.assertEqual(self.create()[1]["doneBy"], "agent")

    def test_values(self):
        task = self.create(doneBy="human")[1]
        self.assertEqual(task["doneBy"], "human")
        path = f"/api/tasks/{task['id']}"
        for sent, saved in (("agent", "agent"), ("\U0001F9D1", "human"), ("robot", "agent"), ("Person", "human"), ("", "agent")):
            self.assertEqual(self.call("PATCH", path, {"doneBy": sent})[1]["doneBy"], saved, sent)
        self.assertEqual(self.call("PATCH", path, {"doneBy": "cat"})[0], 400)
        self.assertEqual(self.create(doneBy="cat")[0], 400)

    def test_another_change_keeps_it(self):
        task = self.create(doneBy="human")[1]
        self.assertEqual(self.call("PATCH", f"/api/tasks/{task['id']}", {"size": "tiny", "status": "done"})[1]["doneBy"], "human")

    def test_old_task_without_the_field_reads_as_agent(self):
        task = self.create()[1]
        board = json.loads(server.DATA_FILE.read_text(encoding="utf-8"))
        del board["tasks"][0]["doneBy"]
        server.DATA_FILE.write_text(json.dumps(board), encoding="utf-8")
        self.assertEqual(self.call("GET", f"/api/tasks/{task['id']}")[1]["doneBy"], "agent")
        self.assertEqual(self.call("GET", "/api/board")[1]["tasks"][0]["doneBy"], "agent")


class StatusHistoryTests(ServerCase):
    def test_create_records_null_from(self):
        _, task = self.call("POST", "/api/tasks", {"title": "A"})
        rows = self.history()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["taskId"], rows[0]["from"], rows[0]["to"]), (task["id"], None, "backlog"))
        self.assertIn("at", rows[0])

    def test_create_with_status(self):
        _, task = self.call("POST", "/api/tasks", {"title": "A", "status": "todo"})
        self.assertEqual(self.history()[0]["to"], "todo")

    def test_patch_status_change_only(self):
        _, task = self.call("POST", "/api/tasks", {"title": "A"})
        self.call("PATCH", f"/api/tasks/{task['id']}", {"status": "in_progress"})
        self.call("PATCH", f"/api/tasks/{task['id']}", {"status": "development"})  # no change
        self.call("PATCH", f"/api/tasks/{task['id']}", {"title": "B"})  # no status
        rows = self.history()
        self.assertEqual([(r["from"], r["to"]) for r in rows], [(None, "backlog"), ("backlog", "development")])

    def test_canceled_sets_and_clears_canceled_at(self):
        _, task = self.call("POST", "/api/tasks", {"title": "A", "status": "done"})
        _, got = self.call("PATCH", f"/api/tasks/{task['id']}", {"status": "canceled"})
        self.assertEqual((got["status"], got["doneAt"]), ("canceled", None))
        self.assertTrue(got["canceledAt"])
        self.assertEqual((self.history()[-1]["from"], self.history()[-1]["to"]), ("done", "canceled"))
        _, got = self.call("PATCH", f"/api/tasks/{task['id']}", {"status": "backlog"})
        self.assertNotIn("canceledAt", got)

    def test_a_canceled_task_is_not_archived(self):
        _, task = self.call("POST", "/api/tasks", {"title": "A", "status": "canceled"})
        board = json.loads((self.data / "board.json").read_text(encoding="utf-8"))
        board["tasks"][0]["canceledAt"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)).isoformat()
        (self.data / "board.json").write_text(json.dumps(board), encoding="utf-8")
        _, got = self.call("GET", "/api/board")
        self.assertEqual(got["tasks"][0]["status"], "canceled")

    def test_done_and_canceled_tasks_share_one_order(self):
        for title, status in (("A", "done"), ("B", "todo"), ("C", "done")):
            self.call("POST", "/api/tasks", {"title": title, "status": status})
        _, board = self.call("GET", "/api/board")
        self.call("PATCH", f"/api/tasks/{board['tasks'][1]['id']}", {"status": "canceled"})
        self.call("POST", "/api/tasks", {"title": "D", "status": "done"})
        _, board = self.call("GET", "/api/board")
        self.assertEqual([t["title"] for t in sorted(board["tasks"], key=lambda t: t["order"])], ["A", "C", "B", "D"])

    def test_a_new_order_keeps_a_canceled_task_canceled(self):
        _, task = self.call("POST", "/api/tasks", {"title": "A", "status": "canceled"})
        _, got = self.call("PATCH", f"/api/tasks/{task['id']}", {"order": 0.5})
        self.assertEqual((got["status"], got["canceledAt"], got["order"]), ("canceled", task["canceledAt"], 0.5))

    def test_auto_archive_records_history(self):
        _, task = self.call("POST", "/api/tasks", {"title": "A", "status": "done"})
        board = json.loads((self.data / "board.json").read_text(encoding="utf-8"))
        board["tasks"][0]["doneAt"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)).isoformat()
        (self.data / "board.json").write_text(json.dumps(board), encoding="utf-8")
        _, got = self.call("GET", "/api/board")
        self.assertEqual(got["tasks"][0]["status"], "archived")
        self.assertEqual((self.history()[-1]["from"], self.history()[-1]["to"]), ("done", "archived"))
        self.call("GET", "/api/board")  # second load adds nothing
        self.assertEqual(len(self.history()), 2)

    def test_history_failure_does_not_lose_save(self):
        (self.data / server.HISTORY_NAME).mkdir()  # opening it for append fails
        status, task = self.call("POST", "/api/tasks", {"title": "A"})
        self.assertEqual(status, 201)
        _, board = self.call("GET", "/api/board")
        self.assertEqual([t["id"] for t in board["tasks"]], [task["id"]])
        status, _ = self.call("PATCH", f"/api/tasks/{task['id']}", {"status": "todo"})
        self.assertEqual(status, 200)

    def test_existing_behaviour(self):
        status, task = self.call("POST", "/api/tasks", {"title": ""})
        self.assertEqual(status, 400)
        status, task = self.call("POST", "/api/tasks", {"title": "A", "size": "m"})
        self.assertEqual((status, task["size"]), (201, "medium"))
        self.assertEqual(self.call("PATCH", f"/api/tasks/{task['id']}", {"status": "bogus"})[0], 400)
        self.assertEqual(self.call("DELETE", f"/api/tasks/{task['id']}")[0], 200)


class BlockedByTests(ServerCase):
    def create(self, **fields):
        status, task = self.call("POST", "/api/tasks", {"title": "A", **fields})
        self.assertEqual(status, 201, task)
        return task

    def patch(self, task, **fields):
        return self.call("PATCH", f"/api/tasks/{task['id']}", fields)

    def deps(self):
        f = self.data / server.DEPENDENCY_HISTORY_NAME
        if not f.exists():
            return []
        return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]

    def test_new_task_has_no_blockers(self):
        task = self.create()
        self.assertEqual((task["blockedBy"], task["blocked"]), ([], False))
        self.assertEqual(self.deps(), [])

    def test_old_task_without_the_field_reads_as_not_blocked(self):
        task = self.create()
        board = json.loads(server.DATA_FILE.read_text(encoding="utf-8"))
        del board["tasks"][0]["blockedBy"]
        server.DATA_FILE.write_text(json.dumps(board), encoding="utf-8")
        _, got = self.call("GET", f"/api/tasks/{task['id']}")
        self.assertEqual((got["blockedBy"], got["blocked"]), ([], False))

    def test_blocked_until_every_blocker_is_done(self):
        a, b = self.create(), self.create()
        c = self.create(blockedBy=[a["id"], b["id"], a["id"]])  # the duplicate is dropped
        self.assertEqual((c["blockedBy"], c["blocked"]), ([a["id"], b["id"]], True))
        self.patch(a, status="done")
        self.assertTrue(self.call("GET", f"/api/tasks/{c['id']}")[1]["blocked"])
        self.patch(b, status="archived")
        self.assertFalse(self.call("GET", f"/api/tasks/{c['id']}")[1]["blocked"])
        _, board = self.call("GET", "/api/board")
        self.assertFalse(next(t for t in board["tasks"] if t["id"] == c["id"])["blocked"])

    def test_a_canceled_blocker_no_longer_blocks(self):
        a = self.create()
        c = self.create(blockedBy=[a["id"]])
        self.patch(a, status="cancelled")  # the British spelling is accepted
        self.assertFalse(self.call("GET", f"/api/tasks/{c['id']}")[1]["blocked"])

    def test_a_string_of_ids_is_accepted(self):
        a, b = self.create(), self.create()
        self.assertEqual(self.create(blockedBy=f"{a['id']}, {b['id']}")["blockedBy"], [a["id"], b["id"]])

    def test_bad_blockers_are_rejected(self):
        a = self.create()
        self.assertEqual(self.call("POST", "/api/tasks", {"title": "B", "blockedBy": ["nope"]})[0], 400)
        self.assertEqual(self.patch(a, blockedBy=[a["id"]])[0], 400)
        self.assertEqual(self.patch(a, blockedBy=5)[0], 400)
        b = self.create(blockedBy=[a["id"]])
        c = self.create(blockedBy=[b["id"]])
        status, body = self.patch(a, blockedBy=[c["id"]])  # a -> c -> b -> a
        self.assertEqual(status, 400)
        self.assertIn("loop", body["error"])
        self.assertEqual(self.call("GET", f"/api/tasks/{a['id']}")[1]["blockedBy"], [])

    def test_changes_are_recorded(self):
        a, b, c = self.create(), self.create(), self.create()
        d = self.create(blockedBy=[a["id"]])
        self.patch(d, blockedBy=[a["id"], b["id"]])
        self.patch(d, blockedBy=[a["id"], b["id"]])  # no change, no line
        self.patch(d, title="New title")  # blockers not sent, no line
        self.patch(d, blockedBy=[c["id"]])
        rows = self.deps()
        self.assertEqual([(r["taskId"], r["added"], r["removed"], r["blockedBy"], r["reason"]) for r in rows], [
            (d["id"], [a["id"]], [], [a["id"]], "create"),
            (d["id"], [b["id"]], [], [a["id"], b["id"]], "edit"),
            (d["id"], [c["id"]], [a["id"], b["id"]], [c["id"]], "edit"),
        ])
        self.assertTrue(all("at" in r for r in rows))

    def test_deleting_a_blocker_removes_and_records_it(self):
        a, b = self.create(), self.create()
        c = self.create(blockedBy=[a["id"], b["id"]])
        self.assertEqual(self.call("DELETE", f"/api/tasks/{a['id']}")[0], 200)
        got = self.call("GET", f"/api/tasks/{c['id']}")[1]
        self.assertEqual(got["blockedBy"], [b["id"]])
        last = self.deps()[-1]
        self.assertEqual((last["taskId"], last["removed"], last["reason"]), (c["id"], [a["id"]], "blocker deleted"))

    def test_task_history_endpoint(self):
        a = self.create()
        b = self.create(blockedBy=[a["id"]])
        self.patch(b, status="todo")
        status, body = self.call("GET", f"/api/tasks/{b['id']}/history")
        self.assertEqual(status, 200)
        self.assertEqual([(r["from"], r["to"]) for r in body["status"]], [(None, "backlog"), ("backlog", "todo")])
        self.assertEqual([r["added"] for r in body["dependencies"]], [[a["id"]]])
        self.assertEqual(self.call("GET", "/api/tasks/nope/history")[0], 404)

    def test_dependency_history_failure_does_not_lose_save(self):
        (self.data / server.DEPENDENCY_HISTORY_NAME).mkdir()  # opening it for append fails
        a = self.create()
        b = self.create(blockedBy=[a["id"]])
        self.assertEqual(self.call("GET", f"/api/tasks/{b['id']}")[1]["blockedBy"], [a["id"]])


class TaskCodeTests(ServerCase):
    def create(self, **fields):
        status, task = self.call("POST", "/api/tasks", {"title": "A", **fields})
        self.assertEqual(status, 201, task)
        return task

    def test_codes_count_up_per_repo_letter(self):
        codes = [self.create(repo=r)["code"] for r in
                 ("blog_front_end", "blog_front_end", "weather-app", "", "a, b", "bravo")]
        # "bravo" shares the letter B, so it takes the next B number: codes never repeat.
        self.assertEqual(codes, ["B1", "B2", "W1", "1", "2", "B3"])

    def test_a_deleted_code_is_not_given_again(self):
        b1 = self.create(repo="blog")
        self.create(repo="blog")
        self.call("DELETE", f"/api/tasks/{b1['id']}")
        self.assertEqual(self.create(repo="blog")["code"], "B3")

    def test_a_new_repo_letter_gives_the_next_code_of_that_letter(self):
        task = self.create()
        self.assertEqual(task["code"], "1")
        self.create(repo="weather")
        _, got = self.call("PATCH", f"/api/tasks/{task['id']}", {"repo": "weather-app"})
        self.assertEqual(got["code"], "W2")
        _, got = self.call("PATCH", f"/api/tasks/{task['id']}", {"repo": "west", "title": "B"})  # same letter: code stays
        self.assertEqual(got["code"], "W2")
        _, got = self.call("PATCH", f"/api/tasks/{task['id']}", {"code": "Z9"})  # not a field the API takes
        self.assertEqual(got["code"], "W2")

    def test_old_tasks_get_codes_oldest_first_and_they_are_saved(self):
        old = [{"id": f"t{i}", "title": "A", "repo": "digital", "status": "backlog", "createdAt": f"2026-01-0{9 - i}T00:00:00+00:00"}
               for i in range(3)]
        server.DATA_FILE.write_text(json.dumps({"tasks": old}), encoding="utf-8")
        _, board = self.call("GET", "/api/board")
        self.assertEqual({t["id"]: t["code"] for t in board["tasks"]}, {"t2": "D1", "t1": "D2", "t0": "D3"})
        saved = json.loads(server.DATA_FILE.read_text(encoding="utf-8"))
        self.assertEqual((saved["tasks"][0]["code"], saved["codeCounters"]), ("D3", {"D": 3}))
        self.assertEqual(self.create(repo="digital")["code"], "D4")


class MetricsEndpointTests(ServerCase):
    def test_metrics_ok_and_lock_free(self):
        self.call("POST", "/api/tasks", {"title": "A"})
        status, body = self.call("GET", "/api/metrics")
        self.assertEqual(status, 200)
        self.assertEqual(body["metrics"], [])
        self.assertFalse(self.calls[0]["locked"])
        self.assertFalse(self.calls[0]["force"])
        self.assertEqual(self.calls[0]["tasks"], 1)
        self.assertEqual(self.calls[0]["dir"], self.data)

    def test_force_flag(self):
        self.call("GET", "/api/metrics?force=1")
        self.assertTrue(self.calls[0]["force"])

    def test_metrics_exception_gives_500(self):
        sys.modules["metrics"].build_metrics = mock.Mock(side_effect=RuntimeError("boom"))
        status, body = self.call("GET", "/api/metrics")
        self.assertEqual(status, 500)
        self.assertIn("boom", body["error"])
        self.assertEqual(self.call("GET", "/api/board")[0], 200)


class MetricsMissingTests(ServerCase):
    stub = False

    def test_missing_module_gives_500_and_board_works(self):
        status, body = self.call("GET", "/api/metrics")
        self.assertEqual(status, 500)
        self.assertIn("error", body)
        self.assertEqual(self.call("POST", "/api/tasks", {"title": "A"})[0], 201)
        self.assertEqual(self.call("GET", "/api/board")[0], 200)
        self.assertEqual(self.call("POST", "/api/events", {"kind": "fix"})[0], 500)


class EventsEndpointTests(ServerCase):
    def test_valid_event(self):
        status, body = self.call("POST", "/api/events", {"kind": "fix", "pattern": "p", "level": "test"})
        self.assertEqual(status, 201)
        self.assertEqual(body["kind"], "fix")

    def test_invalid_event_400(self):
        self.assertEqual(self.call("POST", "/api/events", {"x": 1})[0], 400)
        self.assertEqual(self.call("POST", "/api/events", raw=b"not json")[0], 400)
        self.assertEqual(self.call("POST", "/api/events", [1, 2])[0], 400)

    def test_content_type_required(self):
        status, _ = self.call("POST", "/api/events", raw=b'{"kind":"fix"}', headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

    def test_cross_origin_rejected(self):
        status, _ = self.call("POST", "/api/events", {"kind": "fix"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_same_origin_allowed(self):
        status, _ = self.call("POST", "/api/events", {"kind": "fix"}, headers={"Origin": self.base})
        self.assertEqual(status, 201)


class RequestCheckTests(ServerCase):
    """Every route refuses a request that another website could send."""

    def setUp(self):
        super().setUp()
        self.task = self.call("POST", "/api/tasks", {"title": "A", "repo": "r"})[1]
        self.port = self.httpd.server_address[1]
        self.writes = [
            ("POST", "/api/tasks", {"title": "planted"}),
            ("POST", "/api/projects/add", {"name": "planted"}),
            ("POST", "/api/events", {"kind": "fix"}),
            ("PATCH", f"/api/tasks/{self.task['id']}", {"title": "planted"}),
            ("DELETE", f"/api/tasks/{self.task['id']}", None),
            ("DELETE", "/api/repos/r", None),
        ]

    def refused(self, expected, headers, requests):
        before = (self.data / "board.json").read_bytes()
        for method, path, body in requests:
            with self.subTest(method=method, path=path, headers=headers):
                self.assertEqual(self.call(method, path, body, headers=headers)[0], expected)
        self.assertEqual((self.data / "board.json").read_bytes(), before)

    def test_other_origin_cannot_write(self):
        for origin in ("http://evil.example", "null", f"http://127.0.0.1:{self.port + 1}"):
            self.refused(403, {"Origin": origin}, self.writes)

    def test_write_needs_json_content_type(self):
        for content_type in ("text/plain", "application/x-www-form-urlencoded", ""):
            self.refused(415, {"Content-Type": content_type}, [w for w in self.writes if w[0] != "DELETE"])

    def test_foreign_host_cannot_read_or_write(self):
        reads = [("GET", p, None) for p in ("/", "/app.js", "/api/board", f"/api/tasks/{self.task['id']}", "/api/metrics")]
        for host in ("evil.example", f"evil.example:{self.port}", f"127.0.0.1:{self.port + 1}", f"127.0.0.1.evil.example:{self.port}"):
            self.refused(403, {"Host": host}, reads + self.writes)

    def test_own_page_can_write(self):
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            headers = {"Host": host, "Origin": f"http://{host}"}
            self.assertEqual(self.call("POST", "/api/tasks", {"title": "B"}, headers=headers)[0], 201)
            self.assertEqual(self.call("GET", "/api/board", headers={"Host": host})[0], 200)
        self.assertEqual(self.call("DELETE", f"/api/tasks/{self.task['id']}", headers=headers)[0], 200)


if __name__ == "__main__":
    unittest.main()
