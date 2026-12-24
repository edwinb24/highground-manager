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

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 16, 12, 0, tzinfo=UTC)  # a Wednesday
THIS, LAST = "2026-12-14", "2026-12-07"  # the Mondays of this week and the week before
RECORDED = {kind: LAST for kind in ("review", "test", "check", "escape", "gate", "change", "retro")}


def ts(days_ago: float = 0, hours_ago: float = 0) -> str:
    return (NOW - dt.timedelta(days=days_ago, hours=hours_ago)).isoformat(timespec="seconds")


def pr(number, title="Task", state="MERGED", **extra):
    return {"number": number, "title": title, "url": f"https://x/{number}", "head": f"b{number}", "state": state, **extra}


def task(number, days_ago=1, repo="r1", size="small", reviewer="robot", **extra):
    return {"id": f"t{number}", "code": f"T{number}", "title": f"Task {number}", "repo": repo, "size": size, "status": "done",
            "reviewedBy": reviewer, "doneAt": ts(days_ago), "prLink": f"https://github.com/octo/{repo}/pull/{number}", **extra}


def event(kind, pr=1, days_ago=1, repo="r1", **fields):
    return {"kind": kind, "repo": repo, "pr": pr, "at": ts(days_ago), **fields}


def issue(text, days_ago=1, severity="must-fix", repo="r1", **extra):
    return {"date": ts(days_ago)[:10], "repo": repo, "severity": severity, "issue": text, "source": "review", **extra}


def report(week=THIS, tab=None, **over):
    ctx = {"now": NOW, "zone": UTC, "board": {"tasks": over.pop("tasks", [])}, "github": {}, "repos": ("r1", "r2"),
           "events": [], "issues": [], "recordedFrom": RECORDED, **over}
    out = metrics.compute_report(ctx)
    return out["reports"][week][tab] if tab else out


class ErrorTests(unittest.TestCase):
    def test_every_type_counts_and_small_findings_do_not(self):
        github = {"r1": {"prs": [pr(1), pr(2)], "checks": [{"createdAt": ts(1), "branch": "b1", "url": "https://x/run", "step": "Lint"}]}}
        tab = report(tab="errors", github=github,
                     issues=[issue("a"), issue("b", severity="blocker"), issue("c", severity="suggestion"), issue("d", severity="minor"),
                             issue("e", severity="", source="test")],
                     events=[event("change", reason="Wrong colour", category="design"),
                             {"kind": "escape", "repo": "r1", "causedByPr": 2, "at": ts(1)}])
        self.assertEqual([t["count"] for t in tab["types"]], [2, 1, 1, 1, 1])
        self.assertEqual(tab["errors"], 6)

    def test_a_type_that_was_not_recorded_is_none_and_not_zero(self):
        starts = {**RECORDED, "change": THIS}
        old, new = (report(week, "errors", recordedFrom=starts, issues=[issue("a", 8)]) for week in (LAST, THIS))
        self.assertEqual([t["count"] for t in old["types"]], [1, 0, 0, None, 0])
        self.assertEqual([t["count"] for t in new["types"]], [0, 0, 0, 0, 0])

    def test_list_puts_the_most_frequent_first_then_the_most_important(self):
        tab = report(tab="errors", issues=[
            issue("Rename x", file="a.ts"), issue("Blocked", severity="blocker"),
            issue("No label", pattern="Missing label", file="b.ts"), issue("No label here", pattern="missing label", repo="r2", why="Readers get lost.")],
            events=[event("change", reason="Wrong colour", category="design")])
        self.assertEqual([(e["count"], e["title"]) for e in tab["list"]],
                         [(2, "No label here"), (1, "Wrong colour"), (1, "Blocked"), (1, "Rename x")])
        self.assertEqual(tab["list"][0]["why"], "Readers get lost.")
        self.assertEqual(sorted(tab["list"][0]["where"]), ["r1 · b.ts", "r2"])
        self.assertTrue(all(e["why"] for e in tab["list"]))

    def test_errors_per_commit_this_week_last_week_and_average(self):
        github = {"r1": {"commits": [ts(1)] * 4 + [ts(8)] * 2}, "r2": {"commits": [ts(1), ts(30)]}}
        out = report(github=github, issues=[issue("a"), issue("b", 8), issue("c", 8)], tasks=[task(1), task(2), task(3, 8), task(4, 30)])
        trend = {week["week"]: week for week in out["trend"]}
        self.assertEqual((trend[THIS]["perCommit"], trend[LAST]["perCommit"], out["averagePerCommit"]), (0.2, 1.0, round(3 / 7, 3)))
        self.assertEqual((trend[THIS]["tasks"], trend[THIS]["errors"], trend[THIS]["perTask"]), (2, 1, 0.5))
        first = out["trend"][0]
        self.assertEqual((first["tasks"], first["errors"], first["perTask"], first["perCommit"]), (1, None, None, None))
        self.assertEqual(out["reports"][THIS]["errors"]["repos"],
                         [{"label": "r1", "errors": 1, "commits": 4}, {"label": "r2", "errors": 0, "commits": 1}])

    def test_a_week_without_tasks_or_commits_has_no_ratio(self):
        week = report(issues=[issue("a")])["trend"][-1]
        self.assertEqual((week["errors"], week["perTask"], week["perCommit"]), (1, None, None))


class MergeTests(unittest.TestCase):
    def test_pie_and_list_of_stopped_pull_requests(self):
        tab = report(tab="merge", github={"r1": {"prs": [pr(2, "TINY - [Docs] Add a package", state="OPEN")]}}, events=[
            event("gate", 1, marked="auto", decision="pass"),
            event("gate", 2, marked="auto", decision="not_ready"),
            event("gate", 2, marked="auto", decision="stop", reason="It adds a package"),
            event("gate", 3, marked="human", decision="stop"),
            event("gate", 4, marked="auto", decision="not_ready"),
            event("gate", 5, days_ago=8, marked="auto", decision="pass")])
        self.assertEqual((tab["merged"], tab["stopped"]), (1, 1))
        self.assertEqual([(p["pr"], p["title"], p["state"], p["reason"]) for p in tab["list"]],
                         [(2, "Add a package", "open", "It adds a package")])

    def test_old_events_without_marked_use_the_decision_and_the_size(self):
        tab = report(tab="merge", events=[event("gate", 1, decision="pass"), event("gate", 2, decision="stop", size="tiny"),
                                          event("gate", 3, decision="stop", size="medium")])
        self.assertEqual((tab["merged"], tab["stopped"]), (1, 1))

    def test_percentages_per_repo(self):
        tab = report(tab="merge",
                     tasks=[task(1, reviewer="human"), task(2, reviewer="human"), task(3), task(4, repo="r2", reviewer="human")],
                     events=[event("change", 1, reason="x", category="bug"), event("gate", 3, marked="auto", decision="pass")])
        self.assertEqual(tab["repos"], [{"label": "r1", "marked": 1, "merged": 1, "human": 2, "changed": 1},
                                        {"label": "r2", "marked": 0, "merged": 0, "human": 1, "changed": 0}])

    def test_week_before_the_first_record(self):
        tab = report(LAST, "merge", recordedFrom={"gate": THIS, "change": THIS}, tasks=[task(1, 8)])
        self.assertFalse(tab["recorded"] or tab["changesRecorded"])


class ReviewTests(unittest.TestCase):
    def test_tasks_with_requested_changes(self):
        tab = report(tab="reviews", tasks=[task(1, reviewer="human"), task(2, reviewer="human"), task(3), task(4, prLink="")],
                     events=[event("change", 1, reason="Old name", category="repo_rule"),
                             event("change", 9, taskId="t4", reason="No test", category="missing_test")])
        self.assertEqual((tab["tasks"], tab["changed"], tab["clean"], tab["unseen"]), (4, 2, 1, 1))
        self.assertEqual({(p["pr"], p["reason"], p["category"]) for p in tab["list"]},
                         {(1, "Old name", "repo_rule"), (9, "No test", "missing_test")})

    def test_github_reviews_count_once_and_not_from_the_model_account(self):
        def asked(by, text=""):
            return {"by": by, "at": ts(1), "text": text}
        github = {"r1": {"prs": [pr(1, changeRequests=[asked("octo", "Logged too")]), pr(2, changeRequests=[asked("octo", "\nFix it\nmore")]),
                                 pr(3, changeRequests=[asked("octo-agent", "robot")])]}}
        tab = report(tab="reviews", github=github, events=[event("change", 1, reason="Logged", category="bug")])
        self.assertEqual(sorted(p["reason"] for p in tab["list"]), ["Fix it", "Logged"])

    def test_loops(self):
        tab = report(tab="reviews", github={"r1": {"prs": [pr(3), pr(5)]}}, issues=[issue("a", branch="b3"), issue("b", branch="b5", severity="minor")],
                     events=[event("review", 1, round=1, verdict="approved"),
                             event("review", 2, round=1, verdict="changes_requested"), event("review", 2, round=2, verdict="approved"),
                             event("change", 2, reason="x", category="bug"),
                             event("gate", 3, decision="pass"), event("gate", 5, decision="pass"),
                             event("review", 4, round=1, verdict="changes_requested")])
        self.assertEqual({p["pr"]: p["loops"] for p in tab["loops"]["list"]}, {1: 1, 2: 3, 3: 2, 5: 1})
        self.assertEqual(tab["loops"]["average"], 1.8)
        self.assertIsNone(report(tab="reviews")["loops"]["average"])


class CostAndRetroTests(unittest.TestCase):
    def test_cost_by_size_adds_runs_and_leaves_out_tasks_without_a_cost(self):
        runs = [{"kind": "run", "repo": "r1", "taskId": "t1", "tokens": 10, "minutes": 4, "cost": 1.0, "at": ts(1)},
                {"kind": "run", "repo": "r1", "pr": 1, "tokens": 20, "minutes": 2, "cost": 2.0, "at": ts(1)},
                {"kind": "run", "repo": "r1", "taskId": "t2", "tokens": 99, "at": ts(1)}]
        tab = report(tab="cost", tasks=[task(1), task(2), task(3, size="large"), task(4, 8)], events=runs)
        self.assertEqual((tab["closed"], tab["measured"]), (3, 1))
        sizes = {size["label"]: size for size in tab["sizes"]}
        self.assertEqual((sizes["Small"]["minutes"], sizes["Small"]["cost"], sizes["Small"]["tokens"], sizes["Small"]["closed"]), (6, 3, 30, 2))
        self.assertIsNone(sizes["Large"]["cost"])
        self.assertNotIn("Not sized", sizes)

    def test_a_canceled_task_counts_as_closed_and_never_under_its_size(self):
        runs = [{"kind": "run", "repo": "r1", "taskId": "t2", "tokens": 5, "minutes": 3, "cost": 0.5, "at": ts(2)}]
        canceled = task(2, status="canceled", doneAt=None, canceledAt=ts(1))
        tab = report(tab="cost", tasks=[task(1), canceled], events=runs)
        self.assertEqual((tab["closed"], tab["canceled"], tab["measured"]), (2, 1, 1))
        self.assertEqual([(row["id"], row["size"], row["cost"]) for row in tab["list"]], [("t2", "canceled", 0.5)])
        sizes = {size["label"]: (size["closed"], size["measured"], size["totalCost"]) for size in tab["sizes"]}
        self.assertEqual((sizes["Small"], sizes["Canceled"]), ((1, 0, None), (1, 1, 0.5)))
        self.assertEqual(sum(closed for closed, _, _ in sizes.values()), tab["closed"])

    def test_the_canceled_group_shows_only_when_a_task_was_canceled(self):
        labels = [size["label"] for size in report(tab="cost", tasks=[task(1)])["sizes"]]
        self.assertEqual(labels, ["Tiny", "Small", "Medium", "Large"])
        unsized = [task(1, size=""), task(2, size="", status="canceled", canceledAt=ts(1))]
        labels = [size["label"] for size in report(tab="cost", tasks=unsized)["sizes"]]
        self.assertEqual(labels, ["Tiny", "Small", "Medium", "Large", "Canceled", "Not sized"])

    def test_a_canceled_task_is_a_review_group_of_its_own(self):
        stop = {"status": "canceled", "canceledAt": ts(1)}
        tasks = [task(1, reviewer="human"), task(2, reviewer="human", **stop), task(3, reviewer="human", **stop), task(4, **stop)]
        out = report(tasks=tasks, events=[event("change", 2, reason="x", category="bug")])["reports"][THIS]
        reviews = out["reviews"]
        self.assertEqual([reviews[key] for key in ("tasks", "changed", "clean", "unseen", "canceled")], [4, 0, 1, 0, 3])
        self.assertEqual(len(reviews["list"]), 1)  # the change that you requested still shows
        repo = out["merge"]["repos"][0]
        self.assertEqual((repo["human"], repo["changed"]), (1, 0))

    def test_a_canceled_task_closes_on_the_day_it_was_canceled(self):
        canceled = task(1, days_ago=8, status="canceled", canceledAt=ts(1))  # its old doneAt does not count
        out = report(tasks=[canceled, task(2, status="canceled", doneAt=None)])  # no canceledAt: not closed
        self.assertEqual([(week["week"], week["tasks"], week["canceled"]) for week in out["trend"]], [(THIS, 1, 1)])

    def suggestion(self, name, days_ago=1, **fields):
        return {"kind": "retro", "id": name, "suggestion": name, "at": ts(days_ago), **fields}

    def names(self, tab):
        return {key: [row["id"] for row in rows] for key, rows in tab["lists"].items()}

    def test_retro_lists_are_ranked_and_the_top_10_repeats_them(self):
        events = [self.suggestion("c2", list="conversation", rank=2), self.suggestion("c1", list="conversation", rank=1, top=2),
                  self.suggestion("w1", list="went_wrong", rank=1, top=1), self.suggestion("r1", list="retro", rank=1)]
        self.assertEqual(self.names(report(tab="retro", events=events)),
                         {"top": ["w1", "c1"], "conversation": ["c1", "c2"], "went_wrong": ["w1"], "retro": ["r1"]})

    def test_a_suggestion_that_retro_saved_by_hand_goes_last_in_its_list(self):
        events = [{"kind": "retro", "suggestion": "By hand", "level": "rule", "at": ts(1)}, self.suggestion("r1", list="retro", rank=1)]
        tab = report(tab="retro", events=events)
        self.assertEqual(self.names(tab)["retro"], ["r1", ""])
        self.assertEqual((tab["lists"]["retro"][1]["level"], tab["lists"]["retro"][1]["rank"], tab["lists"]["top"]), ("rule", None, []))

    def test_retro_shows_the_week_and_all_weeks_newest_first(self):
        events = [self.suggestion("old", 8, list="retro", rank=1), self.suggestion("new", list="retro", rank=2)]
        self.assertEqual(self.names(report(tab="retro", events=events))["retro"], ["new"])
        self.assertEqual(self.names(report("all", "retro", events=events, issues=[issue("a", 8)]))["retro"], ["new", "old"])

    def test_two_runs_on_one_day_keep_their_own_ranks(self):
        events = [self.suggestion(f"{name}{rank}", list="retro", rank=rank, at=ts(1, hours)) for name, hours in (("early", 2), ("late", 1)) for rank in (1, 2)]
        by_hand = {"kind": "retro", "id": "hand", "suggestion": "x", "at": ts(1)}
        self.assertEqual(self.names(report(tab="retro", events=[by_hand, *events]))["retro"], ["late1", "late2", "early1", "early2", "hand"])

    def test_retro_keeps_the_last_decision_and_the_last_run(self):
        events = [self.suggestion("a", list="retro", rank=1), self.suggestion("b", list="retro", rank=2),
                  {"kind": "retro_status", "id": "a", "status": "accepted", "at": ts(1)}, {"kind": "retro_status", "id": "a", "status": "done", "at": ts(0)},
                  {"kind": "retro_run", "since": ts(8), "cost": 5.5, "at": ts(1)}]
        tab = report(tab="retro", events=events)
        self.assertEqual([row["status"] for row in tab["lists"]["retro"]], ["done", "open"])
        self.assertEqual(tab["run"], {"at": ts(1), "since": ts(8), "cost": 5.5})
        self.assertIsNone(report(tab="retro")["run"])


class OverviewTests(unittest.TestCase):
    def text(self, week=THIS, **over):
        return report(week, "overview", **over)["text"]

    def test_compares_the_week_with_the_week_before(self):
        text = self.text(
            github={"r1": {"commits": [ts(1)] * 10 + [ts(8)] * 10}}, tasks=[task(1), task(2, size="large"), task(3), task(4, 8)],
            issues=[issue("No label.", pattern="label"), issue("No label here", pattern="label", why="x"), issue("b", 8)],
            events=[event("gate", 1, marked="auto", decision="stop"), event("gate", 2, marked="auto", decision="pass"),
                    event("gate", 4, days_ago=8, marked="auto", decision="pass")])
        self.assertIn("3 tasks were closed, 2 more than the week before (1).", text)
        self.assertIn("There were 2 errors in 10 commits, or 0.20 per commit, up from 0.10.", text)
        self.assertIn("The most frequent one occurred 2 times: No label here.", text)
        self.assertIn("The tripwire stopped 1 of 2 PRs marked for auto-merge (50%, up from 0%).", text)
        self.assertIn("Small tasks were 67% of the total, down from 100%.", text)

    def test_says_how_many_closed_tasks_were_canceled(self):
        tasks = [task(1), task(2, status="canceled", doneAt=None, canceledAt=ts(1)), task(3, 8)]
        self.assertIn("2 tasks were closed (1 canceled), 1 more than the week before (1).", self.text(tasks=tasks))
        self.assertIn("3 tasks were closed (1 canceled).", self.text("all", tasks=tasks))
        self.assertNotIn("canceled", self.text(LAST, tasks=tasks))

    def test_the_size_sentence_names_canceled_tasks_apart(self):
        tasks = [task(1), *(task(n, status="canceled", canceledAt=ts(1)) for n in (2, 3))]
        self.assertIn("Canceled tasks were 67% of the total.", self.text(tasks=tasks))

    def test_a_long_title_is_shortened(self):
        text = self.text(issues=[issue("word " * 60)])
        self.assertIn("The most important one: word word", text)
        self.assertIn("word… ", text)
        self.assertLess(len(text), 400)

    def test_a_quiet_week(self):
        text = self.text(LAST, tasks=[task(1, 15)])
        self.assertEqual(text, "No tasks were closed, 1 fewer than the week before (1). There were no errors and no commits, and the week before has no record of errors.")

    def test_only_the_running_week_says_that_it_is_not_over(self):
        tasks = [task(1), task(2, 8)]
        self.assertIn("not over yet", self.text(tasks=tasks))
        for week in (LAST, "all"):
            self.assertNotIn("not over yet", self.text(week, tasks=tasks))

    def test_the_first_week_and_all_weeks_compare_nothing(self):
        for week in (LAST, "all"):
            text = self.text(week, tasks=[task(1), task(2, 8)], issues=[issue("a", 8)])
            for word in ("before", "up from", "down from"):
                self.assertNotIn(word, text)

    def test_names_only_the_three_results_that_changed_most(self):
        runs = [{"kind": "run", "repo": "r1", "taskId": f"t{n}", "tokens": 1, "cost": cost, "at": ts(1)} for n, cost in ((1, 9.0), (2, 1.0))]
        data = dict(tasks=[task(1, reviewer="human"), task(2, 8, reviewer="human")], events=[
            *runs, event("change", 1, reason="x", category="bug"),
            *(event("gate", n, days_ago=day, marked="auto", decision="pass") for n, day in ((1, 1), (2, 8)))])
        text = self.text(**data)
        self.assertIn("A task cost $9.00 on average, up from $1.00 (1 of 1 measured).", text)
        self.assertIn("You asked for changes in 1 of 1 task that you reviewed (100%, up from 0%).", text)
        self.assertIn("A PR needed 2.0 review loops on average, up from 1.0.", text)
        self.assertNotIn("tripwire", text)

    def test_a_failed_tab_does_not_stop_the_page(self):
        with mock.patch.dict(metrics.TABS, {"cost": mock.Mock(side_effect=KeyError("boom")), "errors": mock.Mock(side_effect=KeyError("boom"))}):
            self.assertIn("1 task was closed", self.text(tasks=[task(1)]))


class ReportTests(unittest.TestCase):
    def test_opens_on_the_current_week_even_without_data(self):
        out = report(tasks=[task(1, 8)])
        self.assertEqual((out["weeks"], out["defaultWeek"]), ([LAST, THIS], THIS))

    def test_weeks_start_on_monday_and_dates_do_not_move(self):
        zone = dt.timezone(dt.timedelta(hours=-6))
        self.assertEqual(metrics.local_day("2026-12-14", zone), dt.date(2026, 12, 14))
        self.assertEqual(metrics.local_day("2026-12-14T03:00:00Z", zone), dt.date(2026, 12, 13))
        self.assertEqual(metrics.week_of(dt.date(2026, 12, 13)).isoformat(), LAST)

    def test_number_of_weeks_is_limited(self):
        self.assertEqual(len(report(tasks=[task(1, 2000)])["weeks"]), metrics.MAX_WEEKS)

    def test_a_broken_tab_does_not_hide_the_others(self):
        with mock.patch.dict(metrics.TABS, {"cost": mock.Mock(side_effect=KeyError("boom"))}):
            out = report()["reports"][THIS]
        self.assertIn("boom", out["cost"]["failed"])
        self.assertIn("types", out["errors"])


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
               {"kind": "change", "repo": "r", "pr": 1, "reason": "x", "category": "nope"}, {"kind": "change", "repo": "r", "pr": 1, "reason": "x"},
               {"kind": "gate", "repo": "r", "pr": 1, "decision": "pass", "marked": "robot"}, {"kind": "retro", "why": "x"},
               {"kind": "retro", "suggestion": "x", "list": "top"}, {"kind": "retro", "suggestion": "x", "rank": 0},
               {"kind": "retro_status", "id": "x", "status": "maybe"}, {"kind": "retro_status", "status": "done"},
               {"kind": "run", "repo": "r", "pr": 1, "tokens": 5, "pattern": "naming-rules.md"}, "text"]
        for event in bad:
            with self.assertRaises(ValueError, msg=str(event)):
                metrics.append_event(self.dir, event)
        self.assertFalse((self.dir / "events.jsonl").exists())

    def test_valid_kinds(self):
        for event in ({"kind": "gate", "repo": "r", "pr": 1, "decision": "stop", "reason": "x"},
                      {"kind": "run", "repo": "r", "taskId": "t", "tokens": 5, "minutes": 1.5, "pattern": "council"},
                      {"kind": "escape", "repo": "r", "causedByPr": 2, "stage": "user"},
                      {"kind": "gate", "repo": "r", "pr": 1, "taskId": "t", "decision": "not_ready", "marked": "auto"},
                      {"kind": "change", "repo": "r", "pr": 1, "reason": "x", "category": "bug", "why": "y"},
                      {"kind": "retro", "suggestion": "x", "level": "rule"},
                      {"kind": "retro", "id": "a", "suggestion": "x", "list": "went_wrong", "rank": 1, "top": 3, "fix": "y", "evidence": "z"},
                      {"kind": "retro_status", "id": "a", "status": "rejected"},
                      {"kind": "retro_run", "since": "2026-12-14T08:00:00+00:00", "cost": 5.2},
                      {"kind": "fix", "pattern": "naming-rules.md", "level": "test"}):
            metrics.append_event(self.dir, event)
        saved = metrics.read_jsonl(self.dir / "events.jsonl")
        self.assertEqual(len(saved), 10)
        self.assertTrue(next(e for e in saved if e["kind"] == "retro")["id"])  # a suggestion without an id gets one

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
            review = {"author": {"login": "octo"}, "state": "CHANGES_REQUESTED", "submittedAt": metrics.iso(metrics.now_utc()), "body": "Fix it"}
            return json.dumps([{"number": 1, "title": "SMALL - x", "headRefName": "h", "state": "OPEN", "url": "https://x/1",
                                "reviews": [review, {**review, "state": "APPROVED"}]}])
        if args[0] == "run":
            return json.dumps([{"event": event, "headBranch": "h", "createdAt": metrics.iso(metrics.now_utc()), "databaseId": 7}
                               for event in ("pull_request", "push")])
        if "/jobs" in args[1]:
            return "Run the tests\n"
        return f"{metrics.iso(metrics.now_utc())}\n" * 2

    def build(self, force=False):
        with mock.patch.object(metrics, "run_gh", self.fake_gh):
            return metrics.build_metrics({"tasks": []}, self.dir, force=force)

    def test_payload_shape_and_only_reads(self):
        payload = self.build()
        self.assertEqual(set(payload), {"generatedAt", "githubAt", "stale", "error", "weeks", "defaultWeek", "recordedFrom",
                                        "averagePerCommit", "trend", "reports"})
        self.assertFalse(payload["stale"])
        errors = payload["reports"]["all"]["errors"]
        self.assertEqual(errors["commits"], 0)  # no week has a recorded review or test yet
        self.assertEqual([p["reason"] for p in payload["reports"]["all"]["reviews"]["list"]], ["Fix it"] * 4)
        for call in self.calls:
            self.assertIn(call[:2] if call[0] != "api" else call[0], (["pr", "list"], ["run", "list"], "api"))
            self.assertFalse({"-X", "--method", "-f", "-F", "--field", "--input"} & set(call))
        self.assertEqual(len(self.calls), 4 * 4)  # pull requests, commits, failed checks and the step that failed

    def test_failed_checks_name_the_step(self):
        (self.reviews / "issues.jsonl").write_text(json.dumps({"source": "test", "date": ts()[:10], "issue": "x"}), encoding="utf-8")
        with mock.patch.object(metrics, "now_utc", return_value=NOW):
            errors = self.build()["reports"]["all"]["errors"]
        self.assertEqual({e["title"]: e["count"] for e in errors["list"]}, {"Fix it": 4, "Run the tests failed": 4, "x": 1})
        self.assertEqual(errors["commits"], 8)

    def test_a_repo_without_the_checks_workflow_has_no_failed_checks(self):
        with mock.patch.object(metrics, "run_gh", side_effect=RuntimeError("gh failed: could not find any workflows named x")):
            self.assertEqual(metrics.fetch_checks("r"), [])

    def test_a_cache_of_the_old_version_is_not_used(self):
        (self.dir / "metrics-cache.json").write_text(
            json.dumps({"fetchedAt": metrics.now_utc().timestamp(), "repos": {"weather-app": {"prs": [{"old": 1}]}}}), encoding="utf-8")
        self.assertIsNone(self.build()["error"])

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
        self.assertEqual(len(payload["reports"]["all"]["reviews"]["list"]), 4)

    def test_failure_without_cache_does_not_raise(self):
        self.offline = True
        payload = self.build()
        self.assertTrue(payload["stale"])
        self.assertIsNone(payload["githubAt"])
        self.assertFalse([tab for tab in payload["reports"]["all"].values() if "failed" in tab])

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
