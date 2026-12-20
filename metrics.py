"""Highground Manager: the numbers behind the Metrics page.

Collects GitHub data with the `gh` CLI (GET-type reads only), reads the local
logs (status history, events, archived review issues) and calculates the 20
metrics. Python standard library only.

Fetching and calculating are separate: `fetch_repo` talks to `gh`, and
`compute_metrics` is pure (it only reads the `ctx` dict it receives).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from pathlib import Path

import settings

SETTINGS = settings.load()
OWNER = SETTINGS["owner"]
REPOS = tuple(SETTINGS["repos"])
WINDOW_DAYS = 90
CACHE_SECONDS = 300
FORCE_MIN_AGE = 60
GH_TIMEOUT = 90
PR_LIMIT = 100
COMMIT_PR_LIMIT = 30
RUN_LIMIT = 200
CACHE_NAME = "metrics-cache.json"
EVENTS_NAME = "events.jsonl"
HISTORY_NAME = "status-history.jsonl"
ARCHIVE_NAME = "issues-archive.jsonl"
WEEKLY_REPORT = "Weekly Code Review Report.md"
ALWAYS = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
MAIN = SETTINGS["mainBranch"]
# The branch that deploys. Without one, deploys run from the main branch.
RELEASE = SETTINGS["releaseBranch"]
# Deploys ran from the main branch until this date; from then on only the release branch deploys.
RELEASE_START = settings.since(SETTINGS["releaseBranchSince"]) or ALWAYS
POLICY_START = settings.since(SETTINGS["mergeRulesSince"]) or ALWAYS
CHECKS_WORKFLOW = SETTINGS["checksWorkflow"]
MERGER_NAMES = SETTINGS["accountNames"]
MODEL_ACCOUNT = SETTINGS["modelAccount"]
MODEL_NAME = MERGER_NAMES.get(MODEL_ACCOUNT) or MODEL_ACCOUNT or "the agent"
# Before this moment a person only had to merge large tasks.
HUMAN_REVIEW_START = settings.since(SETTINGS["humanReviewSince"]) or ALWAYS
HUMAN_SIZES = tuple(size for size, reviewer in SETTINGS["reviewerBySize"].items() if reviewer == "human")
STALE_DAYS = 7

_LOCK = threading.Lock()
_EVENT_LOCK = threading.Lock()

# ---- event validation ---------------------------------------------------------
PATTERNS = ("single", "builder_verifier", "parallel", "best_of_n", "council", "specialist_reviewers", "combined")
SIZES = ("tiny", "small", "medium", "large")
_STR, _INT, _NUM = "str", "int", "num"
EVENT_SPECS = {
    "review": {"repo": _STR, "pr": _INT, "sha": _STR, "taskId": _STR, "size": _STR, "round": _INT,
               "verdict": _STR, "reviewer": _STR, "findings": _INT},
    "gate": {"repo": _STR, "pr": _INT, "sha": _STR, "size": _STR, "decision": _STR, "reason": _STR},
    "run": {"taskId": _STR, "repo": _STR, "pr": _INT, "size": _STR, "model": _STR, "pattern": _STR,
            "agents": _INT, "tokens": _INT, "minutes": _NUM},
    "escape": {"repo": _STR, "causedByPr": _INT, "taskId": _STR, "stage": _STR},
    "fix": {"pattern": _STR, "level": _STR},
}
EVENT_REQUIRED = {
    "review": ("repo", "pr", "verdict", "round"),
    "gate": ("repo", "pr", "decision"),
    "run": ("repo", "tokens"),
    "escape": ("repo", "causedByPr"),
    "fix": ("pattern", "level"),
}
EVENT_ENUMS = {
    "verdict": ("approved", "changes_requested"),
    "decision": ("pass", "stop"),
    "pattern": PATTERNS,
    "level": ("architecture", "types_lint", "test", "rule"),
    "stage": ("user", "after_deploy"),
    "size": SIZES,
}


# ---- small helpers ------------------------------------------------------------
def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def parse_ts(value) -> dt.datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = dt.datetime.strptime(value[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def median(values):
    values = list(values)
    return statistics.median(values) if values else None


def pct(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)}%" if whole else "0%"


def fmt_seconds(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    seconds = max(0.0, seconds)
    if seconds < 3600:
        return f"{round(seconds / 60)} min"
    if seconds < 48 * 3600:
        hours = seconds / 3600
        return f"{hours:.1f} h".replace(".0 h", " h")
    return f"{seconds / 86400:.1f} d".replace(".0 d", " d")


def fmt_num(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1000:
        return f"{value / 1000:.1f}k"
    return str(round(value))


def read_jsonl(path: Path) -> list[dict]:
    """Read a JSON-lines file. Malformed lines and non-objects are skipped."""
    out: list[dict] = []
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def since_text(start: dt.datetime) -> str:
    return "" if start == ALWAYS else f" since {start.date()}"


def merger_name(login) -> str:
    return MERGER_NAMES.get(login or "", login or "unknown")


def is_sensitive_path(path: str) -> bool:
    path = path.replace("\\", "/")
    return any(fnmatchcase(path, pattern) for pattern in SETTINGS["sensitivePaths"])


# ---- events, issues -----------------------------------------------------------
def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_event(event) -> dict:
    """Return a clean copy of the event or raise ValueError."""
    if not isinstance(event, dict):
        raise ValueError("event must be a JSON object")
    kind = event.get("kind")
    if kind not in EVENT_SPECS:
        raise ValueError(f"kind must be one of {tuple(EVENT_SPECS)}")
    spec = EVENT_SPECS[kind]
    unknown = [k for k in event if k not in spec and k not in ("kind", "at")]
    if unknown:
        raise ValueError(f"unknown keys for {kind}: {sorted(unknown)}")
    clean: dict = {"kind": kind}
    for key, value in event.items():
        if key == "kind" or value is None:
            continue
        if key == "at":
            if parse_ts(value) is None or not isinstance(value, str):
                raise ValueError("at must be an ISO date-time")
            clean["at"] = value
            continue
        want = spec[key]
        if want == _STR:
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            value = value.strip()
        elif want == _INT:
            if not _is_int(value):
                raise ValueError(f"{key} must be an integer")
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            raise ValueError(f"{key} must be a number")
        enums = {} if (kind, key) == ("fix", "pattern") else EVENT_ENUMS  # a fix names its own pattern
        if key in enums and value not in EVENT_ENUMS[key] and not (key == "size" and value == ""):
            raise ValueError(f"{key} must be one of {EVENT_ENUMS[key]}")
        if key in ("round",) and value < 1:
            raise ValueError("round must be 1 or more")
        if want in (_INT, _NUM) and value < 0:
            raise ValueError(f"{key} must not be negative")
        clean[key] = value
    for key in EVENT_REQUIRED[kind]:
        if key not in clean or clean[key] == "":
            raise ValueError(f"{key} is required for {kind}")
    if kind == "run" and "taskId" not in clean and "pr" not in clean:
        raise ValueError("run needs taskId or pr")
    return clean


def append_event(data_dir: Path, event: dict) -> dict:
    """Validate an event, add `at` and append it to events.jsonl."""
    clean = validate_event(event)
    clean.setdefault("at", iso(now_utc()))
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps(clean, ensure_ascii=False) + "\n"
    with _EVENT_LOCK:
        with open(data_dir / EVENTS_NAME, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
    return clean


def reviews_dir_default() -> Path | None:
    """The folder of the weekly review logs, or None when the user has none."""
    folder = os.environ.get("HIGHGROUND_REVIEWS_DIR") or SETTINGS["reviewsDir"]
    return Path(folder).expanduser() if folder else None


def _line_hash(line: str) -> str:
    return hashlib.sha1(line.strip().encode("utf-8")).hexdigest()


def ingest_issues(data_dir: Path, reviews_dir: Path) -> int:
    """Copy new issue lines to the archive (the weekly script deletes the sources). Returns lines added."""
    data_dir, reviews_dir = Path(data_dir), Path(reviews_dir)
    archive = data_dir / ARCHIVE_NAME
    with _EVENT_LOCK:
        seen: set[str] = set()
        if archive.exists():
            for line in archive.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip():
                    seen.add(_line_hash(line))
        fresh: list[str] = []
        for name in ("issues.jsonl", "batch.jsonl"):
            try:
                text = (reviews_dir / name).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                digest = _line_hash(line)
                if digest in seen:
                    continue
                seen.add(digest)
                fresh.append(line)
        if fresh:
            data_dir.mkdir(parents=True, exist_ok=True)
            with open(archive, "a", encoding="utf-8", newline="\n") as handle:
                handle.write("\n".join(fresh) + "\n")
    return len(fresh)


# ---- fetching from GitHub -----------------------------------------------------
GH_LOGIN_MISSING = "gh is not logged in for the account that runs the server. See \"GitHub login\" in README.md."


def run_gh(args: list[str]) -> str:
    """Run `gh` with an argument list (no shell). Raises RuntimeError on any failure."""
    exe = shutil.which("gh")
    if not exe:
        raise RuntimeError("the gh CLI is not installed")
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "GH_PAGER": ""}
    try:
        done = subprocess.run([exe, *args], capture_output=True, timeout=GH_TIMEOUT, env=env,
                              stdin=subprocess.DEVNULL, **kwargs)
    except subprocess.TimeoutExpired:
        raise RuntimeError("gh timed out") from None
    except OSError as err:
        raise RuntimeError(f"gh could not start: {err}") from None
    if done.returncode != 0:
        stderr = done.stderr.decode("utf-8", errors="replace")
        if "gh auth login" in stderr or "GH_TOKEN environment variable" in stderr:
            raise RuntimeError(GH_LOGIN_MISSING)
        message = stderr.strip().splitlines()
        raise RuntimeError(f"gh failed: {message[-1] if message else done.returncode}"[:200])
    return done.stdout.decode("utf-8", errors="replace")


def normalize_pr(raw: dict, repo: str) -> dict:
    """Keep only the fields the calculations need (the raw `commits` list is large)."""
    commits = raw.get("commits") or []
    dates = [c.get("authoredDate") or c.get("committedDate") for c in commits]
    dates = [d for d in dates if d]
    merge_commit = raw.get("mergeCommit") or {}
    return {
        "repo": repo,
        "number": raw.get("number"),
        "title": raw.get("title") or "",
        "url": raw.get("url") or f"https://github.com/{OWNER}/{repo}/pull/{raw.get('number')}",
        "base": raw.get("baseRefName") or "",
        "head": raw.get("headRefName") or "",
        "headSha": raw.get("headRefOid") or "",
        "state": raw.get("state") or "",
        "author": (raw.get("author") or {}).get("login"),
        "mergedBy": (raw.get("mergedBy") or {}).get("login"),
        "createdAt": raw.get("createdAt"),
        "mergedAt": raw.get("mergedAt"),
        "closedAt": raw.get("closedAt"),
        "files": [f.get("path", "") for f in raw.get("files") or []],
        "firstCommitAt": min(dates) if dates else None,
        "commitOids": [c.get("oid") for c in commits if c.get("oid")],
        "mergeOid": merge_commit.get("oid"),
    }


def normalize_run(raw: dict) -> dict:
    keys = ("databaseId", "workflowName", "event", "headBranch", "headSha", "status", "conclusion",
            "createdAt", "updatedAt")
    return {k: raw.get(k) for k in keys}


def normalize_compare(raw: dict) -> dict:
    commits = raw.get("commits") or []
    dates = [((c.get("commit") or {}).get("committer") or {}).get("date") for c in commits]
    return {"ahead": raw.get("ahead_by", 0), "behind": raw.get("behind_by", 0),
            "dates": [d for d in dates if d]}


def fetch_part(repo: str, part: str):
    slug = f"{OWNER}/{repo}"
    if part == "prs":
        out = run_gh(["pr", "list", "-R", slug, "--state", "all", "--limit", str(PR_LIMIT), "--json",
                      "number,title,url,baseRefName,headRefName,headRefOid,state,author,mergedBy,createdAt,"
                      "mergedAt,closedAt,files,mergeCommit"])
        prs = [normalize_pr(p, repo) for p in json.loads(out)]
        # `commits` makes GitHub's GraphQL node limit fail for 100 PRs, so ask for it on the newest only.
        out = run_gh(["pr", "list", "-R", slug, "--state", "all", "--limit", str(COMMIT_PR_LIMIT), "--json",
                      "number,commits"])
        extra = {p["number"]: normalize_pr(p, repo) for p in json.loads(out)}
        for pr in prs:
            if pr["number"] in extra:
                pr["firstCommitAt"] = extra[pr["number"]]["firstCommitAt"]
                pr["commitOids"] = extra[pr["number"]]["commitOids"]
        return prs
    if part == "runs":
        out = run_gh(["run", "list", "-R", slug, "--limit", str(RUN_LIMIT), "--json",
                      "databaseId,workflowName,event,headBranch,headSha,status,conclusion,createdAt,updatedAt"])
        return [normalize_run(r) for r in json.loads(out)]
    if part == "compare":
        out = run_gh(["api", f"repos/{slug}/compare/{RELEASE}...{MAIN}"])
        return normalize_compare(json.loads(out))
    raise ValueError(part)


def fetch_all(repos=REPOS) -> tuple[dict, list[str]]:
    """Fetch every repo/part in parallel. Returns ({repo: {part: data}}, [errors])."""
    jobs = [(repo, part) for repo in repos for part in ("prs", "runs", *(("compare",) if RELEASE else ()))]
    results: dict = {}
    errors: list[str] = []

    def work(job):
        repo, part = job
        try:
            return job, fetch_part(repo, part), None
        except Exception as err:  # noqa: BLE001 - any failure must degrade to stale data
            return job, None, f"{repo} {part}: {err}"

    with ThreadPoolExecutor(max_workers=6) as pool:
        for (repo, part), data, err in pool.map(work, jobs):
            if err:
                errors.append(err)
            else:
                results.setdefault(repo, {})[part] = data
    return results, errors


def _read_cache(path: Path) -> dict:
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
        return cache if isinstance(cache, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cache(path: Path, cache: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_github(data_dir: Path, force: bool, now: dt.datetime) -> tuple[dict, str | None, str | None]:
    """Return (github data, githubAt, error). Uses the cache for 5 minutes; never raises."""
    path = Path(data_dir) / CACHE_NAME
    cache = _read_cache(path)
    fetched = cache.get("fetchedAt")
    age = (now.timestamp() - fetched) if isinstance(fetched, (int, float)) else None
    fresh = age is not None and (age < FORCE_MIN_AGE or (age < CACHE_SECONDS and not force))
    if fresh and cache.get("repos"):
        return cache["repos"], cache.get("githubAt"), cache.get("error")
    try:
        fetched_repos, errors = fetch_all()
    except Exception as err:  # noqa: BLE001
        fetched_repos, errors = {}, [f"fetch failed: {err}"]
    merged = {repo: dict(parts) for repo, parts in (cache.get("repos") or {}).items()}
    for repo, parts in fetched_repos.items():
        merged.setdefault(repo, {}).update(parts)
    causes = {e.split(": ", 1)[-1] for e in errors}
    if len(errors) > 1 and len(causes) == 1:  # one cause, such as no gh login, said once
        error = f"{causes.pop()} ({len(errors)} GitHub requests failed)"[:400]
    else:
        error = "; ".join(errors)[:400] if errors else None
    github_at = cache.get("githubAt") if errors else iso(now)
    try:
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        _write_cache(path, {"fetchedAt": now.timestamp(), "githubAt": github_at, "error": error, "repos": merged})
    except OSError:
        pass
    return merged, github_at, error


# ---- calculations (pure) ------------------------------------------------------
def pr_number_from_link(link: str):
    match = re.search(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)", link or "")
    return (match.group(2), int(match.group(3))) if match else None


def board_sizes(board: dict) -> dict:
    """{(repo, pr number): size} from the board's prLink; {('task', id): size} for task ids."""
    sizes: dict = {}
    for task in board.get("tasks", []):
        size = task.get("size") or ""
        if not size:
            continue
        key = pr_number_from_link(task.get("prLink", ""))
        if key:
            sizes[key] = size
        sizes[("task", task.get("id"))] = size
    return sizes


def board_human_prs(board: dict) -> set:
    """(repo, pr number) of each task whose "Reviewed by" is human."""
    keys = {pr_number_from_link(t.get("prLink", "")) for t in board.get("tasks", []) if t.get("reviewedBy") == "human"}
    return keys - {None}


def pr_size(pr: dict, sizes: dict) -> str:
    size = sizes.get((pr["repo"], pr["number"]))
    if size:
        return size
    title = pr.get("title") or ""
    return next((size for size in ("tiny", "small") if title.startswith(f"{size.upper()} - ")), "")


def is_sensitive_pr(pr: dict) -> bool:
    return any(is_sensitive_path(p) for p in pr.get("files") or [])


def all_prs(ctx: dict) -> list[dict]:
    out = []
    for repo in ctx["repos"]:
        out.extend(ctx["github"].get(repo, {}).get("prs") or [])
    return out


def merged_task_prs(ctx: dict) -> list[dict]:
    """Merged PRs that are not release PRs, inside the window."""
    cutoff = ctx["now"] - dt.timedelta(days=ctx["windowDays"])
    out = []
    for pr in all_prs(ctx):
        merged = parse_ts(pr.get("mergedAt"))
        if merged and merged >= cutoff and pr.get("base") != RELEASE:
            out.append(pr)
    return out


def deploy_runs(ctx: dict, repo: str) -> list[dict]:
    """Finished deploy runs for a repo, oldest first. Skipped and cancelled runs are left out."""
    cutoff = ctx["now"] - dt.timedelta(days=ctx["windowDays"])
    out = []
    for run in ctx["github"].get(repo, {}).get("runs") or []:
        if run.get("workflowName") == CHECKS_WORKFLOW or run.get("status") != "completed":
            continue
        if run.get("conclusion") not in ("success", "failure", "timed_out", "startup_failure"):
            continue
        created = parse_ts(run.get("createdAt"))
        if not created or created < cutoff:
            continue
        branch = run.get("headBranch")
        if branch == (RELEASE or MAIN) or (branch == MAIN and created < RELEASE_START):
            out.append(run)
    return sorted(out, key=lambda r: r["createdAt"])


def row(label, value, href=None) -> dict:
    out = {"label": label, "value": str(value)}
    if href:
        out["href"] = href
    return out


def short(text: str, length: int = 60) -> str:
    return text if len(text) <= length else text[: length - 1].rstrip() + "…"


META = {
    1: ("prs-waiting", "PRs that wait for you", "Delivery",
        "Open pull requests that a person must merge: releases, sensitive files, and tasks with Reviewed by human or a size that a person reviews.",
        "Shows what blocks delivery on you, oldest first."),
    2: ("deploy-failure", "Deploy failure rate", "Delivery",
        "Failed deploy runs divided by failed plus successful deploy runs, per repo. Skipped runs and pull request checks are left out.",
        "A rising rate says releases are fragile."),
    3: ("measurement-health", "Measurement health", "Quality",
        "Merged PRs that have a logged review, the last logged issue and the last weekly report.",
        "Tells you whether the other metrics have the data they need."),
    4: ("escaped-defects", "Escaped defects", "Quality",
        "Merged PRs that later caused an escape, split by who merged them.",
        "Shows if bugs get past review, and under which merge route."),
    5: ("policy-compliance", "Policy compliance", "Quality",
        "Times the agent's account merged a PR that a person must merge: a release, sensitive files, or a task with Reviewed by human or a size that a person reviews.",
        "Checks that the merge rules hold."),
    6: ("lead-time", "Lead time to production", "Delivery",
        "Median time from the first commit to the first successful deploy after the release that carried the PR.",
        "Shows how long finished work waits before users get it."),
    7: ("unreleased", "Unreleased work", "Delivery",
        "Commits on the main branch that are not on the release branch yet, and the age of the oldest.",
        "Shows work that is done but not shipped."),
    8: ("recovery-time", "Recovery time", "Delivery",
        "Time from the first failed deploy in a streak to the next successful deploy.",
        "Shows how fast a broken deploy gets fixed."),
    9: ("reviewer-gaps", "Reviewer gaps", "Quality",
        "Test failures found on a PR or branch that the reviewer had already approved, by rule.",
        "Shows which rules the reviewer misses."),
    10: ("recurring-patterns", "Recurring patterns", "Quality",
         "Issues grouped by pattern (or rule when no pattern): count, weeks seen and repos.",
         "Shows the problems that keep coming back."),
    11: ("fix-effectiveness", "Fix effectiveness", "Quality",
         "Issues per 10 merged PRs before and after each logged fix.",
         "Shows whether a fix reduced the problem."),
    12: ("first-pass-checks", "First-pass checks", "Review and gate",
         "Share of PRs whose first run of the checks workflow succeeded.",
         "Shows how often work reaches review already clean."),
    13: ("review-rounds", "Review rounds", "Review and gate",
         "Median review rounds per PR and the share approved in round 1.",
         "Shows the cost of review."),
    14: ("gate-decisions", "Gate decisions", "Review and gate",
         "Passes and stops with reasons. A wrong pass has a later escape. A needless stop was merged with the same head.",
         "Shows if the gate is too loose or too strict."),
    15: ("cycle-time", "PR cycle time", "Delivery",
         "Median time from PR open to merge, for each account.",
         "Shows how fast review and merge go."),
    16: ("column-time", "Time per column", "Delivery",
         "Median hours a task stays in each status (finished stays only).",
         "Shows where tasks wait."),
    17: ("wip", "Work in progress", "Delivery",
         "Board tasks in todo, development or review, and how many have not changed for over 7 days.",
         "Shows overload and stuck work."),
    18: ("cost-per-task", "Cost per task", "Agents and cost",
         "Tokens and minutes per task, by size and model.",
         "Shows what each kind of task costs."),
    19: ("pattern-results", "Pattern results", "Agents and cost",
         "Per agent pattern: tasks, median tokens and minutes.",
         "Compares agent patterns on cost."),
    20: ("catch-stage", "Where defects are caught", "Quality",
         "Counts of defects caught by lint, test, review, user and after deploy.",
         "The earlier a defect is caught, the cheaper it is."),
}


def make(number: int, status: str, value, detail: str, n: int = 0, needs: str = "", rows=None, chart=None) -> dict:
    mid, title, group, measures, useful = META[number]
    return {"number": number, "id": mid, "title": title, "group": group, "status": status,
            "value": value if status != "no_data" else None, "detail": detail, "n": n,
            "measures": measures, "useful": useful, "needs": needs, "rows": (rows or [])[:8], "chart": chart or empty_chart(number)}


def no_data(number: int, needs: str, detail: str = "No data yet.") -> dict:
    return make(number, "no_data", None, detail, 0, needs)


# ---- charts: static/charts.js draws these ---------------------------------------
# bars: rows of {label, href, note, parts: [{series, value, tip}]}; parts are stacked.
#   With share=True every bar is 100% wide, and the total stands beside it.
# dots: rows of {label, note, median, points: [{value, tip, href}]}.
# timeline: rows of {label, points: [{at, series, tip, href}]}.
# dumbbell: rows of {label, note, before, after}.
# A series is {label, tone}; the tone is main, second, third or bad.
MAX_BARS = 12
MEDIAN_MIN = 3
STATUS_LABELS = {"backlog": "Backlog", "todo": "To do", "development": "In development", "review": "In review"}
EMPTY_CHARTS = {
    2: ("timeline", "date", REPOS), 4: ("bars", "count", tuple(MERGER_NAMES.values())), 6: ("bars", "seconds", ()),
    8: ("dots", "seconds", REPOS), 11: ("dumbbell", "rate", ()),
    13: ("bars", "count", ("1 round", "2 rounds", "3 or more")), 14: ("bars", "count", ("Pass", "Stop")),
    15: ("dots", "seconds", tuple(MERGER_NAMES.values())), 16: ("dots", "seconds", tuple(STATUS_LABELS.values())),
    18: ("dots", "tokens", SIZES), 19: ("dots", "tokens", ()),
    20: ("bars", "count", ("Lint", "Test", "Review", "User", "After deploy")),
}
EMPTY_SERIES = {
    4: (("No known escape", "main"), ("Caused an escape", "bad")),
    11: (("Before the fix", "second"), ("After the fix", "main")),
    14: (("No known problem", "main"), ("Needless stop", "second"), ("Wrong pass", "bad")),
}


def chart_of(kind: str, unit: str, question: str, rows: list, few: bool = False, **extra) -> dict:
    return {"type": kind, "unit": unit, "question": question, "rows": rows, "few": few, **extra}


def series(*pairs) -> list[dict]:
    return [{"label": label, "tone": tone} for label, tone in pairs]


def empty_chart(number: int) -> dict:
    kind, unit, labels = EMPTY_CHARTS.get(number, ("bars", "count", ()))
    return chart_of(kind, unit, "", [{"label": label} for label in labels], series=series(*EMPTY_SERIES.get(number, ())))


def bar(label, values, href=None, note="", tip="") -> dict:
    return {"label": str(label), "href": href, "note": note,
            "parts": [{"series": i, "value": v, "tip": tip} for i, v in enumerate(values)]}


def dots(label, points, note="") -> dict:
    """points: (value, tip, href). A median needs at least 3 items."""
    values = [p[0] for p in points]
    return {"label": str(label), "note": note or f"n = {len(points)}",
            "median": median(values) if len(values) >= MEDIAN_MIN else None,
            "points": [{"value": v, "tip": tip, "href": href} for v, tip, href in points]}


def run_url(repo: str, run: dict) -> str:
    return f"https://github.com/{OWNER}/{repo}/actions/runs/{run['databaseId']}"


def pr_name(pr: dict) -> str:
    return f"{pr['repo']} #{pr['number']}"


def sample_status(n: int, minimum: int) -> str:
    return "ok" if n >= minimum else "partial"


def m_prs_waiting(ctx):
    sizes = board_sizes(ctx["board"])
    human = board_human_prs(ctx["board"])
    waiting = []
    for pr in all_prs(ctx):
        if pr.get("state") != "OPEN":
            continue
        reasons = []
        if RELEASE and pr.get("base") == RELEASE:
            reasons.append(f"into {RELEASE}")
        size = pr_size(pr, sizes)
        if size in HUMAN_SIZES:
            reasons.append(size)
        elif (pr["repo"], pr["number"]) in human:
            reasons.append("reviewed by human")
        if is_sensitive_pr(pr):
            reasons.append("sensitive files")
        if reasons:
            created = parse_ts(pr.get("createdAt")) or ctx["now"]
            waiting.append((created, pr, reasons))
    waiting.sort(key=lambda item: item[0])
    rows = [row(f"{p['repo']} #{p['number']} {short(p['title'], 40)} ({', '.join(r)})",
                fmt_seconds((ctx["now"] - c).total_seconds()), p["url"]) for c, p, r in waiting]
    if not waiting:
        return make(1, "ok", "0", "No open PR waits for you.", 0)
    oldest = fmt_seconds((ctx["now"] - waiting[0][0]).total_seconds())
    return make(1, "ok", str(len(waiting)), f"Oldest has waited {oldest}.", len(waiting), rows=rows,
                chart=chart_of("bars", "seconds", "How long has each PR waited?",
                               [bar(pr_name(p), [(ctx["now"] - c).total_seconds()], p["url"], tip=f"{short(p['title'])} ({', '.join(why)})")
                                for c, p, why in waiting[:MAX_BARS]], line={"value": 86400, "label": "1 day"}))


def _deploy_counts(ctx):
    per_repo = {}
    for repo in ctx["repos"]:
        runs = deploy_runs(ctx, repo)
        failed = sum(1 for r in runs if r["conclusion"] != "success")
        per_repo[repo] = (failed, len(runs))
    return per_repo


def m_deploy_failure(ctx):
    per_repo = _deploy_counts(ctx)
    failed = sum(f for f, _ in per_repo.values())
    total = sum(t for _, t in per_repo.values())
    if not total:
        return no_data(2, "At least one finished deploy run in the last 90 days.")
    rows = [row(repo, f"{pct(f, t)} ({f} of {t})") for repo, (f, t) in per_repo.items() if t]
    lanes = [{"label": repo, "points": [
        {"at": run["createdAt"], "series": 0 if run["conclusion"] == "success" else 1, "href": run_url(repo, run),
         "tip": f"{repo}: {run['conclusion']}"} for run in deploy_runs(ctx, repo)]} for repo in ctx["repos"]]
    chart = chart_of("timeline", "date", "When did deploys fail, and do the failures cluster?", lanes,
                     series=series(("Succeeded", "main"), ("Failed", "bad")), until=iso(ctx["now"]))
    return make(2, "ok", pct(failed, total), f"{failed} of {total} deploy runs failed.", total, rows=rows, chart=chart)


def m_measurement_health(ctx):
    merged = merged_task_prs(ctx)
    reviewed = {(e.get("repo"), e.get("pr")) for e in ctx["events"] if e.get("kind") == "review"}
    with_review = sum(1 for p in merged if (p["repo"], p["number"]) in reviewed)
    issues = [parse_ts(i.get("date")) for i in ctx["issues"]]
    issues = [d for d in issues if d]
    last_issue = max(issues).date().isoformat() if issues else "none logged"
    report = ctx.get("weeklyReport") or "no report yet"
    rows = [row("Last logged issue", last_issue), row("Last weekly report", report)]
    if not merged:
        return no_data(3, "Merged PRs in the last 90 days.")
    needs = "" if reviewed else "Review events (kind=review) posted to /api/events after each review."
    detail = f"{with_review} of {len(merged)} merged PRs have a review event."
    bars = []
    for repo in ctx["repos"]:
        mine = [p for p in merged if p["repo"] == repo]
        done = sum(1 for p in mine if (repo, p["number"]) in reviewed)
        bars.append(bar(repo, [done, len(mine) - done], note=f"{done} of {len(mine)}"))
    chart = chart_of("bars", "count", "How many merged PRs have review data?", bars,
                     series=series(("With a review event", "main"), ("Without", "second")))
    return make(3, "partial" if needs else "ok", pct(with_review, len(merged)), detail, len(merged), needs, rows, chart)


def m_escaped_defects(ctx):
    escapes = [e for e in ctx["events"] if e.get("kind") == "escape"]
    if not escapes:
        return no_data(4, "Escape events (kind=escape) with repo and causedByPr when a defect reaches the user or production.")
    merged = merged_task_prs(ctx)
    by_key = {(p["repo"], p["number"]): p for p in merged}
    caused = {(e.get("repo"), e.get("causedByPr")) for e in escapes}
    totals: dict = {}
    escaped: dict = {}
    for pr in merged:
        name = merger_name(pr.get("mergedBy"))
        totals[name] = totals.get(name, 0) + 1
        if (pr["repo"], pr["number"]) in caused:
            escaped[name] = escaped.get(name, 0) + 1
    hits = sum(escaped.values())
    unknown = sum(1 for k in caused if k not in by_key)
    rows = [row(name, f"{pct(escaped.get(name, 0), t)} ({escaped.get(name, 0)} of {t})") for name, t in totals.items()]
    detail = f"{hits} of {len(merged)} merged PRs caused an escape."
    if unknown:
        detail += f" {unknown} escape(s) point to a PR outside the window."
    chart = chart_of("bars", "count", "Under which merge route do bugs get through?",
                     [bar(name, [t - escaped.get(name, 0), escaped.get(name, 0)], note=f"{escaped.get(name, 0)} of {t}")
                      for name, t in totals.items()], series=series(*EMPTY_SERIES[4]))
    return make(4, "ok", pct(hits, len(merged)), detail, len(merged), rows=rows, chart=chart)


def m_policy_compliance(ctx):
    if not MODEL_ACCOUNT:
        return no_data(5, "The setting modelAccount: the GitHub account that your agent merges with.")
    sizes = board_sizes(ctx["board"])
    human = board_human_prs(ctx["board"])
    bad = []
    seen = 0
    for pr in all_prs(ctx):
        merged = parse_ts(pr.get("mergedAt"))
        if not merged or merged < POLICY_START or pr.get("mergedBy") != MODEL_ACCOUNT:
            continue
        seen += 1
        reasons = []
        if RELEASE and pr.get("base") == RELEASE:
            reasons.append(RELEASE)
        size = pr_size(pr, sizes)
        new_rules = merged >= HUMAN_REVIEW_START
        if size == "large" or (new_rules and size in HUMAN_SIZES):
            reasons.append(size)
        elif new_rules and (pr["repo"], pr["number"]) in human:
            reasons.append("reviewed by human")
        if is_sensitive_pr(pr):
            reasons.append("sensitive files")
        if reasons:
            bad.append((pr, reasons))
    rows = [row(f"{p['repo']} #{p['number']} ({', '.join(r)})", p["mergedAt"][:10], p["url"]) for p, r in bad]
    needs = "Approval and ruleset bypass data are not visible; size is unknown for PRs without a board task."
    return make(5, "partial", str(len(bad)), f"{len(bad)} violation(s) in {seen} merges by {MODEL_NAME}{since_text(POLICY_START)}.", seen, needs, rows,
                chart_of("bars", "count", f"How many merges by {MODEL_NAME} broke a merge rule?",
                         [bar(f"Merges by {MODEL_NAME}", [seen - len(bad), len(bad)], note=f"{len(bad)} of {seen}")],
                         series=series(("Within the rules", "main"), ("Violation", "bad"))))


def release_for(pr: dict, releases: list[dict]):
    """The release PR that carried a PR of the main branch, or None."""
    for rel in releases:
        if pr.get("mergeOid") and pr["mergeOid"] in rel.get("commitOids", []):
            return rel
    merged = parse_ts(pr.get("mergedAt"))
    later = [r for r in releases if parse_ts(r.get("mergedAt")) and parse_ts(r["mergedAt"]) >= merged]
    return min(later, key=lambda r: r["mergedAt"]) if later else None


def lead_time_samples(ctx: dict) -> list[dict]:
    samples = []
    for repo in ctx["repos"]:
        data = ctx["github"].get(repo, {})
        prs = data.get("prs") or []
        releases = [p for p in prs if RELEASE and p.get("base") == RELEASE and p.get("mergedAt")]
        deploys = [r for r in deploy_runs(ctx, repo) if r["conclusion"] == "success" and r["headBranch"] == RELEASE]
        for pr in prs:
            merged = parse_ts(pr.get("mergedAt"))
            if pr.get("base") != MAIN or not merged or merged < RELEASE_START:
                continue
            start = parse_ts(pr.get("firstCommitAt")) or parse_ts(pr.get("createdAt"))
            rel = release_for(pr, releases)
            rel_at = parse_ts(rel["mergedAt"]) if rel else None
            if not rel_at:
                continue
            after = [d for d in deploys if parse_ts(d["createdAt"]) >= rel_at - dt.timedelta(seconds=60)]
            if not after:
                continue
            done = parse_ts(after[0]["updatedAt"])
            samples.append({"repo": repo, "pr": pr, "total": (done - start).total_seconds(),
                            "open": (merged - start).total_seconds(),
                            "wait": max(0.0, (rel_at - merged).total_seconds()),
                            "deploy": max(0.0, (done - rel_at).total_seconds())})
    return samples


def m_lead_time(ctx):
    samples = lead_time_samples(ctx)
    if not samples:
        return no_data(6, f"The setting releaseBranch, and a PR merged into {MAIN}{since_text(RELEASE_START)} that a release PR and a successful deploy shipped.")
    rows = [row("PR open (first commit to merge)", fmt_seconds(median(s["open"] for s in samples))),
            row("Wait for release (merge to release merge)", fmt_seconds(median(s["wait"] for s in samples))),
            row("Deploy (release merge to deploy done)", fmt_seconds(median(s["deploy"] for s in samples)))]
    rows += [row(f"{s['repo']} #{s['pr']['number']}", fmt_seconds(s["total"]), s["pr"]["url"])
             for s in sorted(samples, key=lambda s: -s["total"])[:5]]
    return make(6, sample_status(len(samples), 5), fmt_seconds(median(s["total"] for s in samples)),
                f"Median of {len(samples)} PRs merged to {MAIN}{since_text(RELEASE_START)}.", len(samples),
                "" if len(samples) >= 5 else "At least 5 released PRs for a stable median.", rows,
                chart_of("bars", "seconds", "Which step takes the most time in each PR? Slowest PR first.",
                         [bar(pr_name(s["pr"]), [s["open"], s["wait"], s["deploy"]], s["pr"]["url"])
                          for s in sorted(samples, key=lambda s: -s["total"])[:MAX_BARS]], len(samples) < 5,
                         share=True, series=series(("PR open", "main"), ("Wait for release", "second"), ("Deploy", "third"))))


def m_unreleased(ctx):
    if not RELEASE:
        return no_data(7, "The setting releaseBranch: the branch that deploys.")
    rows, lanes = [], []
    total = 0
    oldest = None
    for repo in ctx["repos"]:
        comp = ctx["github"].get(repo, {}).get("compare")
        if comp is None:
            rows.append(row(repo, "unavailable"))
            lanes.append(dots(repo, [], "unavailable"))
            continue
        ahead = comp.get("ahead", 0)
        dates = sorted(d for d in (parse_ts(x) for x in comp.get("dates", [])) if d)
        total += ahead
        lanes.append({**dots(repo, [((ctx["now"] - d).total_seconds(), f"{repo}: commit of {d.date()}", None) for d in dates],
                             f"{ahead} commits"), "median": None})
        age = (ctx["now"] - dates[0]).total_seconds() if dates else None
        if dates and (oldest is None or dates[0] < oldest):
            oldest = dates[0]
        rows.append(row(repo, f"{ahead} commits, oldest {fmt_seconds(age)}" if ahead else "0 commits"))
    detail = f"Oldest unreleased commit is {fmt_seconds((ctx['now'] - oldest).total_seconds())} old." if oldest else f"Everything on {MAIN} is on {RELEASE}."
    return make(7, "ok", f"{total} commits", detail, total, rows=rows,
                chart=chart_of("dots", "seconds", "How old is each commit that is not live yet?", lanes))


def recovery_samples(ctx: dict) -> tuple[list[tuple[str, float]], list[str]]:
    done, open_streaks = [], []
    for repo in ctx["repos"]:
        start = None
        for run in deploy_runs(ctx, repo):
            if run["conclusion"] != "success":
                start = start or parse_ts(run["createdAt"])
            elif start:
                done.append((repo, (parse_ts(run["updatedAt"]) - start).total_seconds()))
                start = None
        if start:
            open_streaks.append(repo)
    return done, open_streaks


def m_recovery_time(ctx):
    done, still_open = recovery_samples(ctx)
    runs = sum(len(deploy_runs(ctx, r)) for r in ctx["repos"])
    if not runs:
        return no_data(8, "At least one finished deploy run in the last 90 days.")
    if not done and not still_open:
        return make(8, "ok", "No failures", f"No failed deploy in {runs} runs.", runs)
    detail = f"{len(done)} recovered failure streak(s)."
    if still_open:
        detail += f" Still failing: {', '.join(still_open)}."
    if not done:
        return make(8, "partial", "Not recovered", detail, 0, "A successful deploy after a failure.")
    rows = [row("Median", fmt_seconds(median(s for _, s in done))),
            row("Worst", fmt_seconds(max(s for _, s in done)))]
    for repo in ctx["repos"]:
        mine = [s for r, s in done if r == repo]
        if mine:
            rows.append(row(repo, f"median {fmt_seconds(median(mine))} ({len(mine)})"))
    return make(8, sample_status(len(done), 3), fmt_seconds(median(s for _, s in done)), detail, len(done),
                "" if len(done) >= 3 else "At least 3 recovered failures for a stable median.", rows,
                chart_of("dots", "seconds", "How long did each broken deploy stay broken?",
                         [dots(repo, [(s, f"{repo}: one failure streak", None) for name, s in done if name == repo],
                               "still failing" if repo in still_open else "") for repo in ctx["repos"]], len(done) < 3))


def approved_prs(ctx: dict) -> set:
    return {(e.get("repo"), e.get("pr")) for e in ctx["events"]
            if e.get("kind") == "review" and e.get("verdict") == "approved"}


def m_reviewer_gaps(ctx):
    tests = [i for i in ctx["issues"] if i.get("source") == "test"]
    approved = approved_prs(ctx)
    if not ctx["issues"] or not approved:
        return no_data(9, "Archived issues (issues.jsonl) plus review events with verdict approved.")
    branch_to_pr = {(p["repo"], p["head"]): p["number"] for p in all_prs(ctx)}
    by_rule: dict = {}
    hits = 0
    for issue in tests:
        repo = issue.get("repo")
        number = issue.get("pr")
        if not _is_int(number):
            number = branch_to_pr.get((repo, issue.get("branch")))
        if (repo, number) in approved:
            hits += 1
            rule = issue.get("rule") or "no rule"
            by_rule[rule] = by_rule.get(rule, 0) + 1
    rows = [row(rule, count) for rule, count in sorted(by_rule.items(), key=lambda kv: -kv[1])]
    return make(9, "ok", str(hits), f"{hits} of {len(tests)} test failures hit an approved PR.", len(tests), rows=rows,
                chart=chart_of("bars", "count", "Which rules does the reviewer miss?",
                               [bar(short(rule), [count]) for rule, count in sorted(by_rule.items(), key=lambda kv: -kv[1])[:MAX_BARS]]))


def m_recurring_patterns(ctx):
    if not ctx["issues"]:
        return no_data(10, "Archived issues (issues.jsonl from the weekly code review).")
    groups: dict = {}
    for issue in ctx["issues"]:
        key = issue.get("pattern") or issue.get("rule") or "no rule"
        g = groups.setdefault(key, {"count": 0, "weeks": set(), "repos": set()})
        g["count"] += 1
        date = parse_ts(issue.get("date"))
        if date:
            year, week, _ = date.isocalendar()
            g["weeks"].add((year, week))
        if issue.get("repo"):
            g["repos"].add(issue["repo"])
    ordered = sorted(groups.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    rows = [row(short(k), f"{g['count']}x, {len(g['weeks'])} week(s), {len(g['repos'])} repo(s)") for k, g in ordered]
    top = ordered[0]
    return make(10, "ok", str(len(groups)), f"{len(ctx['issues'])} issues in {len(groups)} groups. Top: {short(top[0], 40)} ({top[1]['count']}x).",
                len(ctx["issues"]), rows=rows,
                chart=chart_of("bars", "count", "Which problem repeats most?",
                               [bar(short(k), [g["count"]], tip=f"{len(g['weeks'])} week(s), {len(g['repos'])} repo(s)")
                                for k, g in ordered[:MAX_BARS]]))


def m_fix_effectiveness(ctx):
    fixes = [e for e in ctx["events"] if e.get("kind") == "fix"]
    if not fixes:
        return no_data(11, "Fix events (kind=fix) with pattern and level whenever a fix is made.")
    merged = [parse_ts(p["mergedAt"]) for p in merged_task_prs(ctx)]
    rows, pairs, small = [], [], False
    for fix in fixes:
        at = parse_ts(fix.get("at"))
        if not at:
            continue
        matching = [parse_ts(i.get("date")) for i in ctx["issues"]
                    if (i.get("pattern") or i.get("rule")) == fix.get("pattern")]
        matching = [d for d in matching if d]
        before_i, after_i = sum(1 for d in matching if d < at), sum(1 for d in matching if d >= at)
        before_p, after_p = sum(1 for d in merged if d < at), sum(1 for d in merged if d >= at)
        if after_p < 10:
            small = True

        def rate(count, prs):
            return f"{10 * count / prs:.1f}" if prs else "n/a"

        pairs.append({"label": short(str(fix.get("pattern"))), "note": f"{after_p} PRs after",
                      "before": 10 * before_i / before_p if before_p else None,
                      "after": 10 * after_i / after_p if after_p else None})
        rows.append(row(f"{fix.get('pattern')} ({fix.get('level')}), {at.date()}",
                        f"{rate(before_i, before_p)} -> {rate(after_i, after_p)} ({after_p} PRs after)"))
    needs = "At least 10 merged PRs after a fix for a fair comparison." if small else ""
    return make(11, "partial" if small else "ok", str(len(fixes)), f"{len(fixes)} fix(es). Values are issues per 10 merged PRs, before -> after.",
                len(fixes), needs, rows,
                chart_of("dumbbell", "rate", "Did issues per 10 merged PRs go down after the fix?", pairs[:MAX_BARS], small,
                         series=series(*EMPTY_SERIES[11])))


def first_checks(ctx: dict) -> list[tuple[dict, str]]:
    out = []
    for repo in ctx["repos"]:
        data = ctx["github"].get(repo, {})
        runs = [r for r in data.get("runs") or [] if r.get("workflowName") == CHECKS_WORKFLOW
                and r.get("event") == "pull_request" and r.get("status") == "completed"]
        for pr in data.get("prs") or []:
            opened = parse_ts(pr.get("createdAt"))
            mine = [r for r in runs if r.get("headBranch") == pr.get("head") and opened
                    and parse_ts(r["createdAt"]) >= opened - dt.timedelta(minutes=10)]
            if mine:
                first = min(mine, key=lambda r: r["createdAt"])
                if first.get("conclusion") in ("success", "failure", "timed_out"):
                    out.append((pr, first["conclusion"]))
    return out


def m_first_pass_checks(ctx):
    firsts = first_checks(ctx)
    if not firsts:
        return no_data(12, "The setting checksWorkflow: the name of the workflow that checks your PRs, and a finished run of it.")
    ok = sum(1 for _, c in firsts if c == "success")
    rows, bars = [], []
    for repo in ctx["repos"]:
        mine = [c for p, c in firsts if p["repo"] == repo]
        passed = mine.count("success")
        bars.append(bar(repo, [passed, len(mine) - passed], note=f"{passed} of {len(mine)}" if mine else "no runs"))
        if mine:
            good = sum(1 for c in mine if c == "success")
            rows.append(row(repo, f"{pct(good, len(mine))} ({good} of {len(mine)})"))
    return make(12, sample_status(len(firsts), 5), pct(ok, len(firsts)), f"{ok} of {len(firsts)} first check runs passed.",
                len(firsts), "" if len(firsts) >= 5 else "At least 5 PRs with a check run.", rows,
                chart_of("bars", "count", "How many PRs passed their first check run?", bars, len(firsts) < 5,
                         series=series(("Passed", "main"), ("Failed", "bad"))))


def review_rounds(ctx: dict) -> dict:
    prs: dict = {}
    for e in ctx["events"]:
        if e.get("kind") == "review":
            prs.setdefault((e["repo"], e["pr"]), []).append(e)
    return prs


def m_review_rounds(ctx):
    prs = review_rounds(ctx)
    if not prs:
        return no_data(13, "Review events (kind=review) with repo, pr, round and verdict after each review.")
    rounds = [max(e.get("round", 1) for e in evs) for evs in prs.values()]
    first_ok = sum(1 for evs in prs.values()
                   if any(e.get("round") == 1 and e.get("verdict") == "approved" for e in evs))
    med = median(rounds)
    rows = [row("PRs reviewed", len(prs)), row("Most rounds on one PR", max(rounds))]
    return make(13, sample_status(len(prs), 5), f"{med:g} rounds", f"{first_ok} of {len(prs)} PRs approved in round 1 ({pct(first_ok, len(prs))}).",
                len(prs), "" if len(prs) >= 5 else "At least 5 reviewed PRs.", rows,
                chart_of("bars", "count", "How many review rounds did each PR need so far?",
                         [bar("1 round", [sum(1 for x in rounds if x == 1)]), bar("2 rounds", [sum(1 for x in rounds if x == 2)]),
                          bar("3 or more", [sum(1 for x in rounds if x >= 3)])], len(prs) < 5))


def m_gate_decisions(ctx):
    gates = [e for e in ctx["events"] if e.get("kind") == "gate"]
    if not gates:
        return no_data(14, "Gate events (kind=gate) with repo, pr, decision and reason at every gate.")
    sizes = board_sizes(ctx["board"])
    by_key = {(p["repo"], p["number"]): p for p in all_prs(ctx)}
    caused = {(e.get("repo"), e.get("causedByPr")) for e in ctx["events"] if e.get("kind") == "escape"}
    passes = [g for g in gates if g.get("decision") == "pass"]
    stops = [g for g in gates if g.get("decision") == "stop"]
    wrong = sum(1 for g in passes if (g["repo"], g["pr"]) in caused)
    needless_normal = needless_large = 0
    for g in stops:
        pr = by_key.get((g["repo"], g["pr"]))
        if pr and pr.get("mergedAt") and g.get("sha") and g["sha"] == pr.get("headSha"):
            special = (g.get("size") or pr_size(pr, sizes)) in HUMAN_SIZES or is_sensitive_pr(pr)
            if special:
                needless_large += 1
            else:
                needless_normal += 1
    reasons: dict = {}
    for g in gates:
        key = f"{g['decision']}: {g.get('reason') or 'no reason'}"
        reasons[key] = reasons.get(key, 0) + 1
    rows = [row("Wrong passes (later escape)", f"{wrong} of {len(passes)}"),
            row("Needless stops", f"{needless_normal} of {len(stops)}"),
            row("Needless stops (sensitive, or a size that a person reviews)", f"{needless_large} of {len(stops)}")]
    rows += [row(short(k), c) for k, c in sorted(reasons.items(), key=lambda kv: -kv[1])]
    return make(14, "ok", f"{len(passes)} pass / {len(stops)} stop", f"{len(gates)} gate decisions.", len(gates), rows=rows,
                chart=chart_of("bars", "count", "Is the gate too loose or too strict?",
                               [bar("Pass", [len(passes) - wrong, 0, wrong], note=str(len(passes))),
                                bar("Stop", [len(stops) - needless_normal, needless_normal, 0], note=str(len(stops)))],
                               series=series(*EMPTY_SERIES[14])))


def m_cycle_time(ctx):
    groups: dict = {}
    points: dict = {}
    for pr in merged_task_prs(ctx):
        opened, merged = parse_ts(pr.get("createdAt")), parse_ts(pr.get("mergedAt"))
        if opened and merged and merged >= opened:
            seconds = (merged - opened).total_seconds()
            groups.setdefault(merger_name(pr.get("mergedBy")), []).append(seconds)
            points.setdefault(merger_name(pr.get("mergedBy")), []).append((seconds, pr_name(pr), pr.get("url")))
    allv = [v for vs in groups.values() for v in vs]
    if not allv:
        return no_data(15, "Merged PRs in the last 90 days.")
    rows = [row(name, f"{fmt_seconds(median(vs))} median ({len(vs)} PRs)") for name, vs in groups.items()]
    return make(15, sample_status(len(allv), 5), fmt_seconds(median(allv)), f"Median of {len(allv)} merged PRs (not release PRs).",
                len(allv), "" if len(allv) >= 5 else "At least 5 merged PRs.", rows,
                chart_of("dots", "seconds", "How long was each PR open before its merge?",
                         [dots(name, found) for name, found in points.items()], len(allv) < 5))


def column_durations(history: list[dict], now: dt.datetime) -> dict:
    """{status: [seconds, ...]} for stays that ended with a later status change."""
    by_task: dict = {}
    for ev in history:
        if parse_ts(ev.get("at")) and ev.get("taskId"):
            by_task.setdefault(ev["taskId"], []).append(ev)
    out: dict = {}
    for events in by_task.values():
        events.sort(key=lambda e: parse_ts(e["at"]))
        for current, nxt in zip(events, events[1:]):
            status = current.get("to")
            if status in ("done", "archived", None):
                continue
            seconds = (parse_ts(nxt["at"]) - parse_ts(current["at"])).total_seconds()
            if seconds >= 0:
                out.setdefault(status, []).append(seconds)
    return out


def m_column_time(ctx):
    durations = column_durations(ctx["history"], ctx["now"])
    if not durations:
        return no_data(16, "status-history.jsonl, written by the server on every status change (starts now; needs finished stays).")
    order = ["backlog", "todo", "development", "review"]
    names = [s for s in order if s in durations] + [s for s in durations if s not in order]
    rows = [row(s, f"{fmt_seconds(median(durations[s]))} ({len(durations[s])} stays)") for s in names]
    longest = max(names, key=lambda s: median(durations[s]))
    n = sum(len(v) for v in durations.values())
    return make(16, sample_status(n, 10), f"{longest}: {fmt_seconds(median(durations[longest]))}",
                f"Longest median stay. {n} finished stays.", n, "" if n >= 10 else "At least 10 finished stays.", rows,
                chart_of("dots", "seconds", "In which column do tasks wait longest?",
                         [dots(STATUS_LABELS.get(s, s), [(v, "one finished stay", None) for v in durations[s]]) for s in names], n < 10))


def m_wip(ctx):
    active = [t for t in ctx["board"].get("tasks", []) if t.get("status") in ("todo", "development", "review")]
    cutoff = ctx["now"] - dt.timedelta(days=STALE_DAYS)
    per_repo: dict = {}
    per_status = {"todo": [0, 0], "development": [0, 0], "review": [0, 0]}
    stale_total = 0
    for task in active:
        repo = task.get("repo") or "no repo"
        entry = per_repo.setdefault(repo, [0, 0])
        entry[0] += 1
        updated = parse_ts(task.get("updatedAt"))
        stale = bool(updated and updated < cutoff)
        per_status[task["status"]][int(stale)] += 1
        if stale:
            entry[1] += 1
            stale_total += 1
    rows = [row(repo, f"{c} tasks, {s} stale") for repo, (c, s) in sorted(per_repo.items(), key=lambda kv: -kv[1][0])]
    return make(17, "ok", str(len(active)), f"{stale_total} stale (no change for over {STALE_DAYS} days).", len(active), rows=rows,
                chart=chart_of("bars", "count", "In which column does work pile up, and is it stale?",
                               [bar(STATUS_LABELS[s], counts, note=f"{sum(counts)}, {counts[1]} stale") for s, counts in per_status.items()],
                               series=series(("Active", "main"), (f"Stale (over {STALE_DAYS} days)", "second"))))


def run_groups(ctx: dict) -> dict:
    """{task key: {tokens, minutes, size, model, pattern}} summed from run events."""
    sizes = board_sizes(ctx["board"])
    tasks: dict = {}
    for e in ctx["events"]:
        if e.get("kind") != "run":
            continue
        key = e.get("taskId") or (e.get("repo"), e.get("pr"))
        t = tasks.setdefault(key, {"tokens": 0, "minutes": 0.0, "size": "", "model": "", "pattern": ""})
        t["tokens"] += e.get("tokens") or 0
        t["minutes"] += e.get("minutes") or 0
        t["size"] = e.get("size") or t["size"] or sizes.get(("task", e.get("taskId")), "") or sizes.get((e.get("repo"), e.get("pr")), "")
        t["model"] = e.get("model") or t["model"]
        t["pattern"] = e.get("pattern") or t["pattern"]
    return tasks


def token_dots(tasks: dict, field: str) -> list[dict]:
    groups: dict = {}
    for key, t in tasks.items():
        name = key if isinstance(key, str) else f"{key[0]} #{key[1]}"
        if t[field] or field == "size":
            groups.setdefault(t[field] or "unknown", []).append(
                (t["tokens"], f"{name}, {t['minutes']:.0f} min, {t['model'] or 'unknown model'}", None))
    return [dots(name.replace("_", " "), points) for name, points in sorted(groups.items())]


def m_cost_per_task(ctx):
    tasks = run_groups(ctx)
    if not tasks:
        return no_data(18, "Run events (kind=run) with repo, tokens and taskId or pr, plus size, model and minutes.")
    rows = []
    for field in ("size", "model"):
        groups: dict = {}
        for t in tasks.values():
            groups.setdefault(t[field] or "unknown", []).append(t)
        for name, ts in sorted(groups.items()):
            rows.append(row(f"{field} {name}", f"{fmt_num(median(t['tokens'] for t in ts))} tokens, "
                                              f"{median(t['minutes'] for t in ts):.0f} min ({len(ts)} tasks)"))
    return make(18, sample_status(len(tasks), 10), f"{fmt_num(median(t['tokens'] for t in tasks.values()))} tokens",
                f"Median per task over {len(tasks)} tasks.", len(tasks),
                "" if len(tasks) >= 10 else "At least 10 tasks with run events.", rows,
                chart_of("dots", "tokens", "What did each task cost, by size?", token_dots(tasks, "size"), len(tasks) < 10))


def m_pattern_results(ctx):
    tasks = run_groups(ctx)
    groups: dict = {}
    for t in tasks.values():
        if t["pattern"]:
            groups.setdefault(t["pattern"], []).append(t)
    if not groups:
        return no_data(19, "Run events (kind=run) with a pattern value.")
    rows = [row(f"{p}{' (n<10)' if len(ts) < 10 else ''}",
                f"{len(ts)} tasks, {fmt_num(median(t['tokens'] for t in ts))} tokens, {median(t['minutes'] for t in ts):.0f} min")
            for p, ts in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    small = [p for p, ts in groups.items() if len(ts) < 10]
    n = sum(len(ts) for ts in groups.values())
    return make(19, "partial" if small else "ok", f"{len(groups)} patterns",
                f"{n} tasks. " + (f"Fewer than 10 tasks for: {', '.join(small)}." if small else "Every pattern has 10 or more tasks."),
                n, "More tasks per pattern (at least 10 each)." if small else "", rows,
                chart_of("dots", "tokens", "What did each task cost, by agent pattern?", token_dots(tasks, "pattern"), bool(small)))


def m_catch_stage(ctx):
    counts = {"lint": 0, "test": 0, "review": 0, "user": 0, "after_deploy": 0}
    for issue in ctx["issues"]:
        stage = issue.get("stage")
        if stage not in ("lint", "test", "review"):
            stage = "test" if issue.get("source") == "test" else "review" if issue.get("source") == "review" else None
        if stage:
            counts[stage] += 1
    for e in ctx["events"]:
        if e.get("kind") == "escape" and e.get("stage") in ("user", "after_deploy"):
            counts[e["stage"]] += 1
    total = sum(counts.values())
    if not total:
        return no_data(20, "Archived issues and escape events with a stage.")
    rows = [row(name.replace("_", " "), f"{c} ({pct(c, total)})") for name, c in counts.items()]
    needs = "" if counts["lint"] else "Issues with stage lint (lint failures are not logged yet)."
    return make(20, "partial" if needs else "ok", f"{pct(counts['user'] + counts['after_deploy'], total)} late",
                f"{counts['user'] + counts['after_deploy']} of {total} defects were caught by the user or after deploy.", total, needs, rows,
                chart_of("bars", "count", "How early are defects caught? Earlier is cheaper.",
                         [bar(name.replace("_", " ").capitalize(), [c], note="not logged yet" if name == "lint" and not c else "")
                          for name, c in counts.items()]))


CALCULATIONS = (m_prs_waiting, m_deploy_failure, m_measurement_health, m_escaped_defects, m_policy_compliance,
                m_lead_time, m_unreleased, m_recovery_time, m_reviewer_gaps, m_recurring_patterns,
                m_fix_effectiveness, m_first_pass_checks, m_review_rounds, m_gate_decisions, m_cycle_time,
                m_column_time, m_wip, m_cost_per_task, m_pattern_results, m_catch_stage)


def compute_metrics(ctx: dict) -> list[dict]:
    """Pure: the 20 metric items, in order, from a ctx dict (see build_metrics)."""
    items = []
    for number, func in enumerate(CALCULATIONS, start=1):
        try:
            items.append(func(ctx))
        except Exception as err:  # noqa: BLE001 - one broken metric must not hide the others
            items.append(no_data(number, "Fix the calculation.", f"The calculation failed: {err}"))
    return items


def weekly_report_text(reviews_dir: Path, now: dt.datetime) -> str | None:
    try:
        report = Path(reviews_dir) / WEEKLY_REPORT
        # The placeholder file written before the first report has no period line.
        if "**Period:**" not in report.read_text(encoding="utf-8", errors="replace"):
            return None
        stamp = report.stat().st_mtime
    except OSError:
        return None
    return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).date().isoformat()


def build_metrics(board: dict, data_dir: Path, force: bool = False) -> dict:
    """The payload for GET /api/metrics. Never raises for gh or network failure."""
    data_dir = Path(data_dir)
    now = now_utc()
    with _LOCK:
        reviews_dir = reviews_dir_default()
        try:
            if reviews_dir:
                ingest_issues(data_dir, reviews_dir)
        except OSError:
            pass
        github, github_at, error = load_github(data_dir, force, now)
        ctx = {
            "now": now, "board": board or {}, "github": github, "repos": REPOS, "windowDays": WINDOW_DAYS,
            "events": read_jsonl(data_dir / EVENTS_NAME), "issues": read_jsonl(data_dir / ARCHIVE_NAME),
            "history": read_jsonl(data_dir / HISTORY_NAME), "weeklyReport": weekly_report_text(reviews_dir, now) if reviews_dir else None,
        }
        metrics = compute_metrics(ctx)
    return {"generatedAt": iso(now), "githubAt": github_at, "stale": bool(error), "error": error,
            "windowDays": WINDOW_DAYS, "metrics": metrics}
