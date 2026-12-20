"""Tests for metrics.py. Run: python -m unittest test_metrics

Fixtures live in temporary folders and `gh` is replaced by a stub: no network."""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing_settings  # noqa: F401 - must come first
import metrics

NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)


def ts(days_ago: float = 0, hours_ago: float = 0) -> str:
    return (NOW - dt.timedelta(days=days_ago, hours=hours_ago)).isoformat(timespec="seconds")


def pr(number, repo="r1", base="main", state="MERGED", merged_by="octo-agent", created_h=10, merged_h=9,
       title="Task", files=None, head=None, **extra):
    out = {"repo": repo, "number": number, "title": title, "url": f"https://x/{repo}/{number}", "base": base,
           "head": head or f"b{number}", "headSha": f"sha{number}", "state": state, "author": "octo",
           "mergedBy": merged_by if state == "MERGED" else None, "createdAt": ts(hours_ago=created_h),
           "mergedAt": ts(hours_ago=merged_h) if state == "MERGED" else None, "closedAt": None,
           "files": files or [], "firstCommitAt": ts(hours_ago=created_h), "commitOids": [], "mergeOid": f"m{number}"}
    out.update(extra)
    return out


def run(conclusion, branch="prod", hours_ago=5, workflow="Deploy to production", event="push"):
    return {"databaseId": 1, "workflowName": workflow, "event": event, "headBranch": branch, "headSha": "s",
            "status": "completed", "conclusion": conclusion, "createdAt": ts(hours_ago=hours_ago),
            "updatedAt": ts(hours_ago=hours_ago - 0.1)}


def make_ctx(**over):
    ctx = {"now": NOW, "board": {"tasks": []}, "github": {}, "repos": ("r1", "r2"), "windowDays": 90,
           "events": [], "issues": [], "history": [], "weeklyReport": None}
    ctx.update(over)
    return ctx


def by_id(items, mid):
    return next(i for i in items if i["id"] == mid)


class PureCalculationTests(unittest.TestCase):
    def test_twenty_items_in_order_with_contract_fields(self):
        items = metrics.compute_metrics(make_ctx())
        self.assertEqual([i["number"] for i in items], list(range(1, 21)))
        for item in items:
            self.assertIn(item["status"], ("ok", "partial", "no_data"))
            self.assertIn(item["group"], ("Delivery", "Quality", "Review and gate", "Agents and cost"))
            self.assertLessEqual(len(item["rows"]), 8)
            if item["status"] == "no_data":
                self.assertIsNone(item["value"])
                self.assertTrue(item["needs"])
            else:
                self.assertIsInstance(item["value"], str)

    def test_empty_data_gives_no_false_zero(self):
        items = metrics.compute_metrics(make_ctx())
        for mid in ("escaped-defects", "reviewer-gaps", "recurring-patterns", "fix-effectiveness", "review-rounds",
                    "gate-decisions", "column-time", "cost-per-task", "pattern-results", "catch-stage", "deploy-failure"):
            self.assertEqual(by_id(items, mid)["status"], "no_data", mid)

    def test_every_metric_has_a_chart(self):
        for item in metrics.compute_metrics(make_ctx()):
            self.assertIn(item["chart"]["type"], ("bars", "dots", "timeline", "dumbbell"), item["id"])
            if item["status"] == "no_data":
                for row in item["chart"]["rows"]:
                    self.assertEqual(list(row), ["label"], item["id"])

    def test_chart_values_match_the_metric(self):
        github = {"r1": {"prs": [pr(1), pr(2), pr(3, merged_by="octo")], "runs": [run("success"), run("failure", hours_ago=8)]}}
        events = [{"kind": "review", "repo": "r1", "pr": 1, "round": 1, "verdict": "approved"},
                  {"kind": "escape", "repo": "r1", "causedByPr": 1, "stage": "user"}]
        items = metrics.compute_metrics(make_ctx(github=github, events=events))

        def parts(mid, index=0):
            return [p["value"] for p in by_id(items, mid)["chart"]["rows"][index]["parts"]]

        self.assertEqual(parts("measurement-health"), [1, 2])
        self.assertEqual(parts("measurement-health", 1), [0, 0])
        self.assertEqual(parts("escaped-defects"), [1, 1])
        self.assertEqual([p["series"] for p in by_id(items, "deploy-failure")["chart"]["rows"][0]["points"]].count(1), 1)
        cycle = by_id(items, "cycle-time")["chart"]["rows"]
        self.assertEqual(sorted(len(r["points"]) for r in cycle), [1, 2])
        self.assertEqual([r["median"] for r in cycle], [None, None])

    def test_sensitive_paths(self):
        for path in (".github/workflows/a.yml", ".claude/settings.json", "Dockerfile", "app/Dockerfile", "cms/x/y.php"):
            self.assertTrue(metrics.is_sensitive_path(path), path)
        for path in ("README.md", "cms/readme.md", "src/github/a.ts"):
            self.assertFalse(metrics.is_sensitive_path(path), path)

    def test_prs_waiting_oldest_first(self):
        prs = [pr(1, state="OPEN", base="prod", created_h=5), pr(2, state="OPEN", created_h=50, files=[".github/a.yml"]),
               pr(3, state="OPEN", created_h=70), pr(4, state="OPEN", created_h=60, title="Big")]
        board = {"tasks": [{"id": "t", "size": "large", "prLink": "https://github.com/octo/r1/pull/4"}]}
        item = metrics.m_prs_waiting(make_ctx(github={"r1": {"prs": prs}}, board=board))
        self.assertEqual(item["value"], "3")
        self.assertEqual([r["href"] for r in item["rows"]], ["https://x/r1/4", "https://x/r1/2", "https://x/r1/1"])

    def test_prs_waiting_for_medium_and_human_review(self):
        prs = [pr(n, state="OPEN") for n in (1, 2, 3, 4)]
        link = "https://github.com/octo/r1/pull/"
        board = {"tasks": [{"id": "a", "size": "medium", "reviewedBy": "human", "prLink": link + "1"},
                           {"id": "b", "size": "small", "reviewedBy": "human", "prLink": link + "2"},
                           {"id": "c", "size": "small", "reviewedBy": "robot", "prLink": link + "3"}]}
        item = metrics.m_prs_waiting(make_ctx(github={"r1": {"prs": prs}}, board=board))
        self.assertEqual({r["href"] for r in item["rows"]}, {"https://x/r1/1", "https://x/r1/2"})

    def test_policy_compliance_counts_human_review_from_its_start(self):
        before, after = "2026-12-03T10:00:00+00:00", "2026-12-04T10:00:00+00:00"
        prs = [{**pr(1), "mergedAt": before}, {**pr(2), "mergedAt": after}, {**pr(3), "mergedAt": after}, {**pr(4), "mergedAt": after}]
        link = "https://github.com/octo/r1/pull/"
        board = {"tasks": [{"id": "a", "size": "medium", "reviewedBy": "human", "prLink": link + "1"},
                           {"id": "b", "size": "medium", "reviewedBy": "human", "prLink": link + "2"},
                           {"id": "c", "size": "tiny", "reviewedBy": "human", "prLink": link + "3"},
                           {"id": "d", "size": "tiny", "reviewedBy": "robot", "prLink": link + "4"}]}
        item = metrics.m_policy_compliance(make_ctx(github={"r1": {"prs": prs}}, board=board))
        self.assertEqual({r["href"] for r in item["rows"]}, {"https://x/r1/2", "https://x/r1/3"})

    def test_deploy_failure_rules(self):
        runs = [run("success"), run("failure"), run("skipped"), run("success", workflow="Pull request checks"),
                run("failure", branch="main", hours_ago=5),  # main after the cutover: not a deploy
                {**run("failure", branch="main"), "createdAt": "2026-11-20T00:00:00+00:00", "updatedAt": "2026-11-20T00:01:00+00:00"}]
        item = metrics.m_deploy_failure(make_ctx(github={"r1": {"runs": runs}}))
        self.assertEqual(item["value"], "67%")
        self.assertEqual(item["detail"], "2 of 3 deploy runs failed.")
        self.assertEqual(item["n"], 3)

    def test_recovery_time(self):
        runs = [run("failure", hours_ago=30), run("failure", hours_ago=29), run("success", hours_ago=26),
                run("failure", hours_ago=3)]
        item = metrics.m_recovery_time(make_ctx(github={"r1": {"runs": runs}}))
        self.assertIn("1 recovered", item["detail"])
        self.assertIn("Still failing: r1", item["detail"])
        self.assertEqual(item["value"], "4.1 h")

    def test_unreleased(self):
        github = {"r1": {"compare": {"ahead": 2, "behind": 0, "dates": [ts(hours_ago=48), ts(hours_ago=1)]}}}
        item = metrics.m_unreleased(make_ctx(github=github))
        self.assertEqual(item["value"], "2 commits")
        self.assertIn("2 d", item["detail"])
        self.assertEqual(item["rows"][1]["value"], "unavailable")

    def test_measurement_health_and_escapes_by_merger(self):
        prs = [pr(1, merged_by="octo"), pr(2), pr(3), pr(4, base="prod")]
        events = [{"kind": "review", "repo": "r1", "pr": 2, "round": 1, "verdict": "approved"},
                  {"kind": "escape", "repo": "r1", "causedByPr": 2, "stage": "user"}]
        ctx = make_ctx(github={"r1": {"prs": prs}}, events=events)
        health = metrics.m_measurement_health(ctx)
        self.assertEqual(health["detail"], "1 of 3 merged PRs have a review event.")
        self.assertEqual(health["status"], "ok")
        escaped = metrics.m_escaped_defects(ctx)
        self.assertEqual(escaped["detail"], "1 of 3 merged PRs caused an escape.")
        self.assertEqual({r["label"] for r in escaped["rows"]}, {"You", "Claude"})

    def test_policy_compliance_is_partial_and_counts_violations(self):
        prs = [pr(1, files=[".github/x.yml"], merged_h=2), pr(2, merged_h=2), pr(3, merged_by="octo", base="prod", merged_h=2),
               {**pr(4, base="prod"), "mergedAt": "2026-12-01T00:00:00+00:00"}, pr(5, base="prod", merged_h=2)]
        item = metrics.m_policy_compliance(make_ctx(github={"r1": {"prs": prs}}))
        self.assertEqual(item["status"], "partial")
        self.assertEqual(item["value"], "2")  # #1 sensitive, #5 into prod by Claude

    def test_lead_time_stages(self):
        feature = pr(1, created_h=10, merged_h=8, firstCommitAt=ts(hours_ago=10), mergeOid="abc")
        release = pr(2, base="prod", created_h=7, merged_h=6, commitOids=["abc"])
        deploy = {**run("success", hours_ago=6), "updatedAt": ts(hours_ago=5.5)}
        github = {"r1": {"prs": [feature, release], "runs": [deploy]}}
        samples = metrics.lead_time_samples(make_ctx(github=github))
        self.assertEqual(len(samples), 1)
        self.assertAlmostEqual(samples[0]["open"], 2 * 3600)
        self.assertAlmostEqual(samples[0]["wait"], 2 * 3600)
        self.assertAlmostEqual(samples[0]["deploy"], 0.5 * 3600)
        item = metrics.m_lead_time(make_ctx(github=github))
        self.assertEqual(item["value"], "4.5 h")
        self.assertEqual(item["status"], "partial")

    def test_lead_time_skips_unreleased(self):
        github = {"r1": {"prs": [pr(1)], "runs": []}}
        self.assertEqual(metrics.m_lead_time(make_ctx(github=github))["status"], "no_data")

    def test_first_pass_checks_uses_first_run_only(self):
        prs = [pr(1, created_h=10, head="a"), pr(2, created_h=10, head="b")]
        runs = [run("failure", branch="a", hours_ago=9, workflow="Pull request checks", event="pull_request"),
                run("success", branch="a", hours_ago=8, workflow="Pull request checks", event="pull_request"),
                run("success", branch="b", hours_ago=9, workflow="Pull request checks", event="pull_request")]
        item = metrics.m_first_pass_checks(make_ctx(github={"r1": {"prs": prs, "runs": runs}}))
        self.assertEqual(item["detail"], "1 of 2 first check runs passed.")

    def test_review_rounds(self):
        events = [{"kind": "review", "repo": "r1", "pr": 1, "round": 1, "verdict": "approved"},
                  {"kind": "review", "repo": "r1", "pr": 2, "round": 1, "verdict": "changes_requested"},
                  {"kind": "review", "repo": "r1", "pr": 2, "round": 2, "verdict": "approved"}]
        item = metrics.m_review_rounds(make_ctx(events=events))
        self.assertEqual(item["value"], "1.5 rounds")
        self.assertIn("1 of 2 PRs approved in round 1", item["detail"])

    def test_gate_decisions(self):
        prs = [pr(1, head="a"), pr(2), pr(3, files=[".github/x"])]
        events = [{"kind": "gate", "repo": "r1", "pr": 1, "decision": "pass", "reason": "clean"},
                  {"kind": "gate", "repo": "r1", "pr": 2, "decision": "stop", "reason": "tests", "sha": "sha2"},
                  {"kind": "gate", "repo": "r1", "pr": 3, "decision": "stop", "reason": "tests", "sha": "sha3"},
                  {"kind": "escape", "repo": "r1", "causedByPr": 1, "stage": "user"}]
        item = metrics.m_gate_decisions(make_ctx(github={"r1": {"prs": prs}}, events=events))
        self.assertEqual(item["value"], "1 pass / 2 stop")
        labels = {r["label"]: r["value"] for r in item["rows"]}
        self.assertEqual(labels["Wrong passes (later escape)"], "1 of 1")
        self.assertEqual(labels["Needless stops"], "1 of 2")
        self.assertEqual(labels["Needless stops (sensitive, or a size that a person reviews)"], "1 of 2")

    def test_cycle_time_by_merger(self):
        prs = [pr(1, merged_by="octo", created_h=4, merged_h=2), pr(2, created_h=1, merged_h=0.5)]
        item = metrics.m_cycle_time(make_ctx(github={"r1": {"prs": prs}}))
        self.assertEqual({r["label"] for r in item["rows"]}, {"You", "Claude"})
        self.assertEqual(item["n"], 2)

    def test_column_time_only_finished_stays(self):
        history = [{"at": ts(hours_ago=10), "taskId": "a", "from": None, "to": "todo"},
                   {"at": ts(hours_ago=8), "taskId": "a", "from": "todo", "to": "development"},
                   {"at": ts(hours_ago=4), "taskId": "a", "from": "development", "to": "done"},
                   {"at": ts(hours_ago=3), "taskId": "b", "from": None, "to": "todo"}]  # still open: ignored
        durations = metrics.column_durations(history, NOW)
        self.assertEqual(durations, {"todo": [2 * 3600.0], "development": [4 * 3600.0]})
        item = metrics.m_column_time(make_ctx(history=history))
        self.assertEqual(item["value"], "development: 4 h")

    def test_wip_and_stale(self):
        tasks = [{"status": "todo", "repo": "r1", "updatedAt": ts(days_ago=9)},
                 {"status": "review", "repo": "r1", "updatedAt": ts(days_ago=1)},
                 {"status": "backlog", "repo": "r1", "updatedAt": ts(days_ago=30)},
                 {"status": "development", "repo": "r2", "updatedAt": ts(days_ago=8)}]
        item = metrics.m_wip(make_ctx(board={"tasks": tasks}))
        self.assertEqual(item["value"], "3")
        self.assertIn("2 stale", item["detail"])
        self.assertEqual(item["rows"][0]["value"], "2 tasks, 1 stale")

    def test_cost_and_patterns(self):
        events = [{"kind": "run", "taskId": "t1", "repo": "r1", "tokens": 1000, "minutes": 5, "model": "m", "pattern": "single"},
                  {"kind": "run", "taskId": "t1", "repo": "r1", "tokens": 500, "minutes": 5, "pattern": "single"},
                  {"kind": "run", "pr": 7, "repo": "r1", "tokens": 3000, "minutes": 2, "size": "large", "pattern": "council"}]
        board = {"tasks": [{"id": "t1", "size": "small"}]}
        cost = metrics.m_cost_per_task(make_ctx(events=events, board=board))
        self.assertEqual(cost["n"], 2)
        self.assertTrue(any(r["label"] == "size small" and r["value"].startswith("1.5k tokens, 10 min") for r in cost["rows"]))
        results = metrics.m_pattern_results(make_ctx(events=events, board=board))
        self.assertEqual(results["status"], "partial")
        self.assertIn("(n<10)", results["rows"][0]["label"])

    def test_issue_metrics(self):
        issues = [{"date": "2026-11-23", "repo": "r1", "source": "test", "rule": "A", "pr": 1, "pattern": "p1"},
                  {"date": "2026-11-30", "repo": "r2", "source": "review", "rule": "A", "pattern": "p1"},
                  {"date": "2026-11-30", "repo": "r1", "source": "test", "rule": "B", "branch": "b2"},
                  {"date": "2026-11-30", "repo": "r1", "source": "test", "rule": "C", "stage": "lint"}]
        events = [{"kind": "review", "repo": "r1", "pr": 1, "round": 1, "verdict": "approved"},
                  {"kind": "review", "repo": "r1", "pr": 2, "round": 1, "verdict": "approved"},
                  {"kind": "escape", "repo": "r1", "causedByPr": 9, "stage": "after_deploy"}]
        ctx = make_ctx(issues=issues, events=events, github={"r1": {"prs": [pr(2, head="b2")]}})
        gaps = metrics.m_reviewer_gaps(ctx)
        self.assertEqual({r["label"]: r["value"] for r in gaps["rows"]}, {"A": "1", "B": "1"})
        patterns = metrics.m_recurring_patterns(ctx)
        self.assertEqual(patterns["rows"][0]["label"], "p1")
        self.assertIn("2x, 2 week(s), 2 repo(s)", patterns["rows"][0]["value"])
        stage = metrics.m_catch_stage(ctx)
        self.assertEqual(stage["status"], "ok")
        counts = {r["label"]: r["value"].split()[0] for r in stage["rows"]}
        self.assertEqual(counts, {"lint": "1", "test": "2", "review": "1", "user": "0", "after deploy": "1"})

    def test_fix_effectiveness(self):
        fix = {"kind": "fix", "pattern": "p1", "level": "rule", "at": ts(days_ago=2)}
        issues = [{"date": ts(days_ago=5)[:10], "pattern": "p1"}]
        prs = [pr(1, merged_h=24 * 5), pr(2, merged_h=24 * 4), pr(3, merged_h=1)]
        item = metrics.m_fix_effectiveness(make_ctx(events=[fix], issues=issues, github={"r1": {"prs": prs}}))
        self.assertEqual(item["status"], "partial")
        self.assertIn("5.0 -> 0.0 (1 PRs after)", item["rows"][0]["value"])

    def test_a_broken_metric_does_not_hide_the_others(self):
        ctx = make_ctx(events=[{"kind": "review", "repo": "r1"}])  # review without pr or round
        items = metrics.compute_metrics(ctx)
        self.assertEqual(len(items), 20)
        self.assertEqual(by_id(items, "review-rounds")["status"], "no_data")
        self.assertIn("failed", by_id(items, "review-rounds")["detail"])

    def test_formatting(self):
        self.assertEqual(metrics.fmt_seconds(90), "2 min")
        self.assertEqual(metrics.fmt_seconds(7200), "2 h")
        self.assertEqual(metrics.fmt_seconds(3 * 86400), "3 d")
        self.assertEqual(metrics.pct(9, 43), "21%")


class EventTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_event_is_stored_with_at(self):
        saved = metrics.append_event(self.dir, {"kind": "review", "repo": "r", "pr": 3, "verdict": "approved", "round": 1})
        self.assertIn("at", saved)
        lines = (self.dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0])["pr"], 3)

    def test_invalid_events(self):
        bad = [{"kind": "nope"}, {"kind": "review", "repo": "r", "pr": 1, "round": 0, "verdict": "approved"},
               {"kind": "review", "repo": "r", "pr": "1", "round": 1, "verdict": "approved"},
               {"kind": "review", "repo": "r", "pr": 1, "round": 1, "verdict": "maybe"},
               {"kind": "review", "repo": "r", "pr": 1, "round": 1, "verdict": "approved", "extra": 1},
               {"kind": "gate", "repo": "r", "decision": "pass"}, {"kind": "run", "repo": "r", "tokens": 5},
               {"kind": "run", "repo": "r", "tokens": True, "pr": 1}, {"kind": "escape", "repo": "r"},
               {"kind": "fix", "pattern": "single", "level": "bad"}, {"kind": "fix", "pattern": "x"},
               {"kind": "run", "repo": "r", "pr": 1, "tokens": 5, "pattern": "naming-rules.md"}, "text"]
        for event in bad:
            with self.assertRaises(ValueError, msg=str(event)):
                metrics.append_event(self.dir, event)
        self.assertFalse((self.dir / "events.jsonl").exists())

    def test_valid_kinds(self):
        for event in ({"kind": "gate", "repo": "r", "pr": 1, "decision": "stop", "reason": "x"},
                      {"kind": "run", "repo": "r", "taskId": "t", "tokens": 5, "minutes": 1.5, "pattern": "council"},
                      {"kind": "escape", "repo": "r", "causedByPr": 2, "stage": "user"},
                      {"kind": "fix", "pattern": "naming-rules.md", "level": "test"}):
            metrics.append_event(self.dir, event)
        self.assertEqual(len(metrics.read_jsonl(self.dir / "events.jsonl")), 4)

    def test_malformed_lines_are_skipped(self):
        path = self.dir / "events.jsonl"
        path.write_text('{"kind":"fix"}\nnot json\n[1]\n\n{"kind":"gate"}\n', encoding="utf-8")
        self.assertEqual([r["kind"] for r in metrics.read_jsonl(path)], ["fix", "gate"])

    def test_ingest_issues_dedupes(self):
        reviews = self.dir / "reviews"
        reviews.mkdir()
        (reviews / "issues.jsonl").write_text('{"rule":"a"}\n{"rule":"b"}\nbroken\n', encoding="utf-8")
        (reviews / "batch.jsonl").write_text('{"rule":"b"}\n{"rule":"c"}\n', encoding="utf-8")
        self.assertEqual(metrics.ingest_issues(self.dir, reviews), 3)
        self.assertEqual(metrics.ingest_issues(self.dir, reviews), 0)
        (reviews / "issues.jsonl").unlink()  # the weekly script deletes it
        self.assertEqual(metrics.ingest_issues(self.dir, reviews), 0)
        self.assertEqual(len(metrics.read_jsonl(self.dir / "issues-archive.jsonl")), 3)
        self.assertEqual(metrics.ingest_issues(self.dir, self.dir / "missing"), 0)


class BuildMetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.reviews = self.dir / "reviews"
        self.reviews.mkdir()
        (self.reviews / "Weekly Code Review Report.md").write_text("report", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"HIGHGROUND_REVIEWS_DIR": str(self.reviews)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []
        self.offline = False

    def tearDown(self):
        self.tmp.cleanup()

    def fake_gh(self, args):
        self.calls.append(list(args))
        if self.offline:
            raise RuntimeError("gh failed: offline")
        if args[0] == "pr":
            if "number,commits" in args:
                return "[]"
            return json.dumps([{"number": 1, "title": "SMALL - x", "baseRefName": "main", "headRefName": "h",
                                "headRefOid": "s", "state": "OPEN", "author": {"login": "octo"}, "mergedBy": None,
                                "createdAt": ts(hours_ago=3), "mergedAt": None, "closedAt": None,
                                "files": [{"path": ".github/a.yml"}], "mergeCommit": None, "url": "https://x/1"}])
        if args[0] == "run":
            return json.dumps([{"workflowName": "Deploy to production", "event": "push", "headBranch": "prod",
                                "headSha": "s", "status": "completed", "conclusion": "failure",
                                "createdAt": ts(hours_ago=3), "updatedAt": ts(hours_ago=2.9), "databaseId": 1}])
        return json.dumps({"ahead_by": 1, "behind_by": 0, "commits": [{"commit": {"committer": {"date": ts(hours_ago=2)}}}]})

    def build(self, force=False):
        with mock.patch.object(metrics, "run_gh", self.fake_gh):
            return metrics.build_metrics({"tasks": []}, self.dir, force=force)

    def test_payload_shape_and_only_reads(self):
        payload = self.build()
        self.assertEqual(set(payload), {"generatedAt", "githubAt", "stale", "error", "windowDays", "metrics"})
        self.assertFalse(payload["stale"])
        self.assertEqual(len(payload["metrics"]), 20)
        self.assertEqual(by_id(payload["metrics"], "prs-waiting")["value"], "4")
        for call in self.calls:
            self.assertIn(call[0], ("pr", "run", "api"))
            self.assertIn(call[1], ("list", "repos/octo/shop-website/compare/prod...main",
                                    "repos/octo/weather-app/compare/prod...main",
                                    "repos/octo/blog_front_end/compare/prod...main",
                                    "repos/octo/event-theme/compare/prod...main"))
        self.assertEqual(len(self.calls), 4 * 4)

    def test_cache_is_used_and_force_needs_an_old_cache(self):
        self.build()
        first = len(self.calls)
        self.build()
        self.build(force=True)  # cache is younger than 60 s: ignored
        self.assertEqual(len(self.calls), first)
        cache_path = self.dir / "metrics-cache.json"
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        cache["fetchedAt"] -= 120
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
        self.build()  # 2 minutes old: still fresh
        self.assertEqual(len(self.calls), first)
        self.build(force=True)
        self.assertEqual(len(self.calls), 2 * first)

    def test_cache_expires_after_five_minutes(self):
        self.build()
        first = len(self.calls)
        cache_path = self.dir / "metrics-cache.json"
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        cache["fetchedAt"] -= 400
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
        self.build()
        self.assertEqual(len(self.calls), 2 * first)

    def test_failure_uses_old_cache_and_sets_stale(self):
        self.build()
        cache_path = self.dir / "metrics-cache.json"
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        cache["fetchedAt"] -= 400
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
        self.offline = True
        payload = self.build()
        self.assertTrue(payload["stale"])
        self.assertIn("offline", payload["error"])
        self.assertIsNotNone(payload["githubAt"])
        self.assertEqual(by_id(payload["metrics"], "prs-waiting")["value"], "4")

    def test_failure_without_cache_does_not_raise(self):
        self.offline = True
        payload = self.build()
        self.assertTrue(payload["stale"])
        self.assertIsNone(payload["githubAt"])
        self.assertEqual(len(payload["metrics"]), 20)
        self.assertEqual(by_id(payload["metrics"], "deploy-failure")["status"], "no_data")

    def test_missing_gh_does_not_raise(self):
        with mock.patch.object(metrics.shutil, "which", return_value=None):
            payload = metrics.build_metrics({"tasks": []}, self.dir)
        self.assertTrue(payload["stale"])
        self.assertIn("not installed", payload["error"])

    def test_one_cause_is_said_once(self):
        self.offline = True
        error = self.build()["error"]
        self.assertEqual(error, "gh failed: offline (12 GitHub requests failed)")

    def test_no_gh_login_gives_a_clear_message(self):
        stderr = b"To get started with GitHub CLI, please run:  gh auth login\nAlternatively, populate the GH_TOKEN environment variable with a GitHub API authentication token."
        done = mock.Mock(returncode=4, stderr=stderr, stdout=b"")
        with mock.patch.object(metrics.shutil, "which", return_value="gh"), \
                mock.patch.object(metrics.subprocess, "run", return_value=done):
            payload = metrics.build_metrics({"tasks": []}, self.dir)
        self.assertEqual(payload["error"], f"{metrics.GH_LOGIN_MISSING} (12 GitHub requests failed)")


if __name__ == "__main__":
    unittest.main()
