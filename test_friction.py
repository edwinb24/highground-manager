"""Tests for friction.py. They use made-up session logs in temporary folders."""
import json
import os
import tempfile
import unittest
from pathlib import Path

import testing_settings  # noqa: F401 - must come first
import collect
import friction


def row(kind, minute, content, **extra):
    return {"type": kind, "timestamp": f"2026-12-14T10:{minute:02}:00.000Z", "message": {"content": content}, **extra}


def call(minute, name="Bash", key="a", **given):
    return row("assistant", minute, [{"type": "tool_use", "id": key, "name": name, "input": given}])


def answer(minute, text, key="a", error=False):
    return row("user", minute, [{"type": "tool_result", "tool_use_id": key, "content": text, "is_error": error}])


class FrictionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.logs, self.data = Path(folder.name) / "logs", Path(folder.name) / "data"
        (self.logs / "project").mkdir(parents=True)
        self.data.mkdir()

    def write(self, rows, name="s1", changed=1_000_000):
        path = self.logs / "project" / f"{name}.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        os.utime(path, (changed, changed))
        return path

    def read(self, rows):
        return friction.session_friction(self.write(rows), collect.redact)

    def test_an_interruption_keeps_the_next_message_and_its_line(self):
        found = self.read([row("user", 1, "Do it"), row("user", 2, [{"type": "text", "text": "[Request interrupted by user]"}]),
                           row("user", 3, "note", isMeta=True), row("user", 4, "No, only the header")])
        self.assertEqual([(i["line"], i["next"]) for i in found["interruptions"]], [(2, "No, only the header")])

    def test_failed_and_denied_calls_are_apart(self):
        found = self.read([call(1, command="yarn lint"), answer(2, "Exit code 1\nchecking\n\nerror: no config", error=True),
                           call(3, command="git branch"), answer(4, "Permission to use Bash with command git branch has been denied.", error=True),
                           call(5, command="ls"), answer(6, "fine")])
        self.assertEqual([(i["tool"], i["subject"], i["error"]) for i in found["failed"]], [("Bash", "yarn lint", "Exit code 1: error: no config")])
        self.assertEqual([i["subject"] for i in found["denied"]], ["git branch"])

    def test_a_failure_that_mentions_a_permission_is_not_a_denial(self):
        found = self.read([call(1, command="cat x"), answer(2, "Exit code 1\ncat: x: Permission denied", error=True)])
        self.assertEqual((len(found["failed"]), len(found["denied"])), (1, 0))

    def test_a_call_that_the_user_stopped_counts_once(self):
        found = self.read([call(1, command="x"), answer(2, "The user doesn't want to proceed with this tool use.", error=True),
                           row("user", 2, "[Request interrupted by user for tool use]")])
        self.assertEqual((len(found["failed"]), len(found["denied"]), len(found["interruptions"])), (0, 0, 1))

    def test_expensive_steps(self):
        reads = [call(n, "Read", f"r{n}", file_path="a.py") for n in range(4)] + [call(9, "Read", "z", file_path="b.py")]
        found = self.read([*reads, call(10, command="cat all"), answer(11, "x" * friction.LARGE_RESULT)])
        self.assertEqual([(f["file"], f["times"]) for f in found["reread"]], [("a.py", 4)])
        self.assertEqual([(i["subject"], i["characters"]) for i in found["large"]], [("cat all", friction.LARGE_RESULT)])

    def test_secrets_are_removed_and_bad_lines_skipped(self):
        path = self.write([call(1, command="curl -H token=abc123"), answer(2, "bad token=abc123", error=True)])
        path.write_text("not json\n[1]\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
        text = json.dumps(friction.session_friction(path, collect.redact))
        self.assertNotIn("abc123", text)
        self.assertIn('"line": 4', text)

    def test_half_an_emoji_can_be_saved(self):
        self.write([call(1, command="echo \ud83d"), answer(2, "bad \ud83d", error=True)])
        self.assertEqual(friction.update(self.logs, self.data, 1_000_100, collect.redact), 1)
        self.assertEqual(friction.load(self.data)["s1"]["failed"][0]["error"], "bad \ud83d")

    def test_update_reads_only_changed_sessions_and_forgets_old_ones(self):
        self.write([call(1, command="x"), answer(2, "no", error=True)])
        update = lambda now: friction.update(self.logs, self.data, now, collect.redact)  # noqa: E731
        self.assertEqual((update(1_000_100), update(1_000_200)), (1, 0))
        self.write([row("user", 1, "hi")], changed=1_000_300)
        self.assertEqual(update(1_000_400), 1)
        update(1_000_300 + friction.KEEP_DAYS * 86400 + 1)
        self.assertEqual(friction.load(self.data), {})

    def test_worst_counts_only_the_period(self):
        failed = [call(1, command="x"), answer(2, "no", error=True)]
        self.write(failed * 2, "two")
        self.write([row("user", 1, "[Request interrupted by user]"), *failed], "stopped")
        self.write([row("user", 1, "hi")], "calm")
        friction.update(self.logs, self.data, 1_000_100, collect.redact)
        names = [Path(s["path"]).stem for s in friction.worst(self.data, "2026-12-14T00:00:00+00:00", 5)]
        self.assertEqual(names, ["stopped", "two"])
        self.assertEqual(friction.worst(self.data, "2026-12-15T00:00:00+00:00", 5), [])


if __name__ == "__main__":
    unittest.main()
