"""Tests for settings.py, and for a new user who has no settings. Run: python -m unittest test_settings"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import settings

HERE = Path(__file__).resolve().parent


class LoadTests(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            if text is not None:
                path.write_text(text, encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                return settings.load(path), err.getvalue()

    def test_no_file_gives_the_defaults_and_a_person_reviews_every_size(self):
        out, warning = self.load(None)
        self.assertEqual((out, warning), (settings.DEFAULTS, ""))
        self.assertEqual(set(out["reviewerBySize"].values()), {"human"})

    def test_own_values_replace_the_defaults(self):
        out, warning = self.load(json.dumps({"owner": "me", "repos": ["a"], "reviewerBySize": {"tiny": "robot"}}))
        self.assertEqual((out["owner"], out["repos"], warning), ("me", ["a"], ""))
        self.assertEqual(out["reviewerBySize"], {"tiny": "robot", "small": "human", "medium": "human", "large": "human"})
        self.assertEqual(settings.DEFAULTS["reviewerBySize"]["tiny"], "human")

    def test_a_bad_file_or_value_warns_and_keeps_the_default(self):
        for text in ("{not json", "[1]", '{"repos": "a"}', '{"nope": 1}', '{"mergeRulesSince": "soon"}'):
            with self.subTest(text=text):
                out, warning = self.load(text)
                self.assertEqual(out, settings.DEFAULTS)
                self.assertIn("Highground settings:", warning)


class NewUserTests(unittest.TestCase):
    def test_metrics_work_without_settings_and_ask_github_nothing(self):
        code = """
import json, pathlib, sys, metrics
metrics.run_gh = lambda args: sys.exit("asked GitHub")
out = metrics.build_metrics({"tasks": []}, pathlib.Path(sys.argv[1]))
print(json.dumps([out["error"], [m["value"] for m in out["metrics"] if "failed" in m["detail"]], len(out["metrics"])]))
"""
        with tempfile.TemporaryDirectory() as folder:
            env = {**os.environ, "HIGHGROUND_SETTINGS": str(Path(folder) / "none.json"), "HIGHGROUND_REVIEWS_DIR": ""}
            done = subprocess.run([sys.executable, "-c", code, folder], cwd=HERE, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [None, [], 20])

    def test_releases_can_run_from_the_main_branch(self):
        code = """
import datetime as dt, metrics
now = dt.datetime.now(dt.timezone.utc)
run = {"status": "completed", "conclusion": "success", "createdAt": now.isoformat(), "headBranch": "main", "workflowName": "Deploy"}
ctx = {"now": now, "windowDays": 90, "github": {"r": {"runs": [run, {**run, "headBranch": "task"}]}}}
print(len(metrics.deploy_runs(ctx, "r")))
"""
        with tempfile.TemporaryDirectory() as folder:
            env = {**os.environ, "HIGHGROUND_SETTINGS": str(Path(folder) / "none.json")}
            done = subprocess.run([sys.executable, "-c", code], cwd=HERE, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout.strip(), "1", done.stderr)


if __name__ == "__main__":
    unittest.main()
