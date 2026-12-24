"""Highground Manager: the numbers behind the Metrics page.

Collects GitHub data with the `gh` CLI (GET-type reads only), reads the local
logs (events and archived review issues) and calculates one report per week.
Python standard library only.

Fetching and calculating are separate: `fetch_part` talks to `gh`, and
`compute_report` is pure (it only reads the `ctx` dict it receives).

Three words have one meaning on the whole page:
- An error is a blocker or must-fix review finding, a failed test, a failed pull
  request check, a change that a person requests, or a bug found after the merge.
- A commit is a commit on the main branch that is not a merge commit.
- A week starts on Monday, in the time zone of this computer.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import settings

SETTINGS = settings.load()
OWNER = SETTINGS["owner"]
REPOS = tuple(SETTINGS["repos"])
MAX_WEEKS = 26
CACHE_SECONDS = 300
FORCE_MIN_AGE = 60
CACHE_VERSION = 2
GH_TIMEOUT = 90
PR_LIMIT = 100
RUN_LIMIT = 100
CACHE_NAME = "metrics-cache.json"
EVENTS_NAME = "events.jsonl"
ARCHIVE_NAME = "issues-archive.jsonl"
MAIN = SETTINGS["mainBranch"]
# The branch that deploys, when it isn't the main branch.
RELEASE = SETTINGS["releaseBranch"]
CHECKS_WORKFLOW = SETTINGS["checksWorkflow"]
MODEL_ACCOUNT = SETTINGS["modelAccount"]
AUTO_SIZES = tuple(size for size, reviewer in SETTINGS["reviewerBySize"].items() if reviewer == "robot")
_LOCK = threading.Lock()
_EVENT_LOCK = threading.Lock()

# ---- event validation ---------------------------------------------------------
PATTERNS = ("single", "builder_verifier", "parallel", "best_of_n", "council", "specialist_reviewers", "combined")
SIZES = ("tiny", "small", "medium", "large")
LEVELS = ("architecture", "types_lint", "test", "rule")
RETRO_LISTS = ("conversation", "went_wrong", "retro")
RETRO_STATUSES = ("open", "accepted", "rejected", "done")
CATEGORIES = ("bug", "missed_requirement", "design", "repo_rule", "security", "performance", "missing_test",
              "documentation", "out_of_scope")
_STR, _INT, _NUM = "str", "int", "num"
EVENT_SPECS = {
    "review": {"repo": _STR, "pr": _INT, "sha": _STR, "taskId": _STR, "size": _STR, "round": _INT,
               "verdict": _STR, "reviewer": _STR, "findings": _INT},
    "gate": {"repo": _STR, "pr": _INT, "sha": _STR, "taskId": _STR, "size": _STR, "marked": _STR,
             "decision": _STR, "reason": _STR},
    "change": {"repo": _STR, "pr": _INT, "taskId": _STR, "size": _STR, "reason": _STR, "category": _STR,
               "file": _STR, "pattern": _STR, "why": _STR},
    "run": {"taskId": _STR, "repo": _STR, "pr": _INT, "size": _STR, "model": _STR, "pattern": _STR,
            "agents": _INT, "tokens": _INT, "minutes": _NUM, "cost": _NUM},
    "escape": {"repo": _STR, "causedByPr": _INT, "taskId": _STR, "stage": _STR, "issue": _STR, "category": _STR,
               "file": _STR, "pattern": _STR, "why": _STR},
    "retro": {"id": _STR, "suggestion": _STR, "why": _STR, "evidence": _STR, "fix": _STR, "level": _STR, "repo": _STR,
              "list": _STR, "rank": _INT, "top": _INT},
    "retro_status": {"id": _STR, "status": _STR},
    "retro_run": {"since": _STR, "cost": _NUM},
    "fix": {"pattern": _STR, "level": _STR},
}
EVENT_REQUIRED = {
    "review": ("repo", "pr", "verdict", "round"),
    "gate": ("repo", "pr", "decision"),
    "change": ("repo", "pr", "reason", "category"),
    "run": ("repo", "tokens"),
    "escape": ("repo", "causedByPr"),
    "retro": ("suggestion",),
    "retro_status": ("id", "status"),
    "retro_run": ("since",),
    "fix": ("pattern", "level"),
}
EVENT_ENUMS = {
    "verdict": ("approved", "changes_requested"),
    "decision": ("pass", "stop", "not_ready"),
    "marked": ("auto", "human"),
    "category": CATEGORIES,
    "level": LEVELS,
    "stage": ("user", "after_deploy"),
    "size": SIZES,
    "list": RETRO_LISTS,
    "status": RETRO_STATUSES,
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
        # A run has a fixed list of agent patterns. Everywhere else, `pattern` names a kind of error.
        allowed = PATTERNS if (kind, key) == ("run", "pattern") else EVENT_ENUMS.get(key)
        if allowed and value not in allowed and not (key == "size" and value == ""):
            raise ValueError(f"{key} must be one of {allowed}")
        if key in ("round", "rank", "top") and value < 1:
            raise ValueError(f"{key} must be 1 or more")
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
    """Validate an event, add `at` and append it to events.jsonl. A suggestion also gets an `id`, for the user's decision."""
    clean = validate_event(event)
    if clean["kind"] == "retro":
        clean.setdefault("id", uuid.uuid4().hex[:10])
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
    """Keep only the fields the calculations need."""
    asked = [r for r in raw.get("reviews") or [] if r.get("state") == "CHANGES_REQUESTED"]
    return {
        "repo": repo,
        "number": raw.get("number"),
        "title": raw.get("title") or "",
        "url": raw.get("url") or f"https://github.com/{OWNER}/{repo}/pull/{raw.get('number')}",
        "head": raw.get("headRefName") or "",
        "state": raw.get("state") or "",
        "changeRequests": [{"by": (r.get("author") or {}).get("login"), "at": r.get("submittedAt"),
                            "text": (r.get("body") or "").strip()[:400]} for r in asked],
    }


def failed_step(repo: str, run_id: int) -> str:
    """The name of the step that failed in a run, or "" when GitHub no longer has it."""
    try:
        out = run_gh(["api", f"repos/{OWNER}/{repo}/actions/runs/{run_id}/jobs", "--jq",
                      '[.jobs[] | .steps[]? | select(.conclusion == "failure") | .name][0] // ""'])
    except RuntimeError:
        return ""
    return out.strip()


def fetch_checks(repo: str) -> list[dict]:
    """The failed runs of the pull request checks. A repo without that workflow has none."""
    try:
        out = run_gh(["run", "list", "-R", f"{OWNER}/{repo}", "--workflow", CHECKS_WORKFLOW, "--status", "failure",
                      "--limit", str(RUN_LIMIT), "--json", "databaseId,event,headBranch,createdAt"])
    except RuntimeError as err:
        if "could not find any workflows" in str(err):
            return []
        raise
    runs = [r for r in json.loads(out) if r.get("event") == "pull_request"]
    return [{"branch": r.get("headBranch") or "", "createdAt": r.get("createdAt"),
             "url": f"https://github.com/{OWNER}/{repo}/actions/runs/{r['databaseId']}",
             "step": failed_step(repo, r["databaseId"])} for r in runs]


def fetch_part(repo: str, part: str):
    slug = f"{OWNER}/{repo}"
    if part == "prs":
        out = run_gh(["pr", "list", "-R", slug, "--state", "all", "--limit", str(PR_LIMIT), "--json",
                      "number,title,url,headRefName,state,reviews"])
        return [normalize_pr(p, repo) for p in json.loads(out)]
    if part == "checks":
        return fetch_checks(repo)
    if part == "commits":
        since = iso(now_utc() - dt.timedelta(weeks=MAX_WEEKS))[:10]
        out = run_gh(["api", "--paginate", f"repos/{slug}/commits?sha={MAIN}&since={since}T00:00:00Z&per_page=100", "--jq",
                      ".[] | select((.parents | length) < 2) | .commit.committer.date"])
        return out.split()
    raise ValueError(part)


def fetch_all(repos=REPOS) -> tuple[dict, list[str]]:
    """Fetch every repo/part in parallel. Returns ({repo: {part: data}}, [errors])."""
    jobs = [(repo, part) for repo in repos for part in ("prs", "commits", *(("checks",) if CHECKS_WORKFLOW else ()))]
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


def cached_branches(data_dir: Path) -> dict:
    """{(repo, number): branch} of the pull requests in the cache."""
    repos = _read_cache(Path(data_dir) / CACHE_NAME).get("repos") or {}
    return {(repo, pr["number"]): pr.get("head") or "" for repo, parts in repos.items() for pr in parts.get("prs") or []}


def _write_cache(path: Path, cache: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_github(data_dir: Path, force: bool, now: dt.datetime) -> tuple[dict, str | None, str | None]:
    """Return (github data, githubAt, error). Uses the cache for 5 minutes; never raises."""
    path = Path(data_dir) / CACHE_NAME
    cache = _read_cache(path)
    if cache.get("version") != CACHE_VERSION:  # an older version kept other data
        cache = {}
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
        _write_cache(path, {"version": CACHE_VERSION, "fetchedAt": now.timestamp(), "githubAt": github_at, "error": error, "repos": merged})
    except OSError:
        pass
    return merged, github_at, error


# ---- weeks --------------------------------------------------------------------
def local_day(value, zone=None) -> dt.date | None:
    """The calendar day of a date ("2026-12-03", already local) or of a moment, in the computer's time zone."""
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return dt.date.fromisoformat(value)
        except ValueError:
            return None
    moment = value if isinstance(value, dt.datetime) else parse_ts(value)
    return moment.astimezone(zone).date() if moment else None


def week_of(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


def in_weeks(items, weeks: set) -> list:
    """The items whose `day` is in one of the weeks."""
    return [item for item in items if item["day"] and week_of(item["day"]) in weeks]


# ---- records: the logs, the board and GitHub in one shape ----------------------
def pr_number_from_link(link: str):
    match = re.search(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)", link or "")
    return (match.group(2), int(match.group(3))) if match else None


def plain_title(title: str) -> str:
    """A pull request title without its size and tags: "TINY - [Documentation] Fix x" gives "Fix x"."""
    return re.sub(r"^(?:(?:TINY|SMALL) - )?(?:\[[^\]]*\]\s*)?", "", title or "")


def closed_at(task: dict) -> str | None:
    """When a task was closed: the time it reached Done, or the time it was canceled. None while it is open."""
    if task.get("status") in ("done", "archived"):
        return task.get("doneAt")
    if task.get("status") == "canceled":
        return task.get("canceledAt")
    return None


def closed_tasks(ctx: dict) -> list[dict]:
    """The tasks that are Done, archived or canceled, with the day they were closed.

    A canceled task counts in every total, so its errors, time and cost stay. "canceled" marks it, because
    a statistic that splits the tasks into groups puts it in a group of its own (see size_group and reviews_tab).
    """
    out = []
    for task in ctx["board"].get("tasks", []):
        at = closed_at(task)
        if at:
            out.append({**task, "day": local_day(at, ctx["zone"]), "key": pr_number_from_link(task.get("prLink", "")),
                        "canceled": task.get("status") == "canceled"})
    return out


def size_group(task: dict) -> str:
    """The group of a closed task in the statistics by size: "canceled" for a canceled task, whatever its size."""
    return "canceled" if task["canceled"] else task.get("size") or ""


def pr_index(ctx: dict) -> dict:
    """{(repo, number): pull request}."""
    return {(repo, pr["number"]): pr for repo in ctx["repos"] for pr in ctx["github"].get(repo, {}).get("prs") or []}


def pr_view(prs: dict, repo: str, number: int) -> dict:
    """What a list shows about a pull request. It also works for one that the GitHub data does not hold."""
    pr = prs.get((repo, number)) or {}
    return {"repo": repo, "pr": number, "title": plain_title(pr.get("title", "")), "state": (pr.get("state") or "").lower(),
            "href": pr.get("url") or (f"https://github.com/{OWNER}/{repo}/pull/{number}" if OWNER else "")}


def events_of(ctx: dict, kind: str) -> list[dict]:
    return [{**e, "day": local_day(e.get("at"), ctx["zone"])} for e in ctx["events"] if e.get("kind") == kind]


def change_requests(ctx: dict) -> list[dict]:
    """The changes that a person requested: the logged ones, and GitHub reviews on pull requests without a logged one."""
    out = events_of(ctx, "change")
    logged = {(e["repo"], e["pr"]) for e in out}
    for key, pr in pr_index(ctx).items():
        if key in logged:
            continue
        for review in pr.get("changeRequests") or []:
            if review["by"] != MODEL_ACCOUNT:
                first_line = next((line for line in review["text"].splitlines() if line.strip()), "")
                out.append({"repo": key[0], "pr": key[1], "at": review["at"], "day": local_day(review["at"], ctx["zone"]),
                            "reason": first_line or "Changes requested on GitHub, without a comment", "category": ""})
    return out


# ---- errors -------------------------------------------------------------------
ERROR_TYPES = (("review", "Review finding"), ("test", "Failed test"), ("check", "Failed PR check"),
               ("change", "Change you requested"), ("escape", "Bug found after the merge"))
# The rank of errors that occurred equally often, and why an error matters when nobody logged a reason.
IMPORTANCE = {
    "after_deploy": (0, "It was live in production."),
    "user": (1, "It passed every check before the merge."),
    "change": (2, "The checks and the reviewer missed it, so you had to find it."),
    "blocker": (3, "A blocker: the change could not merge with it."),
    "test": (4, "It broke behaviour that a test protects."),
    "check": (4, "The pull request could not merge until it was fixed."),
    "must-fix": (5, "The reviewer did not approve the change until it was fixed."),
}


def error_of(kind: str, day, title: str, *, repo="", file="", pattern="", why="", weight="", href="") -> dict:
    rank, reason = IMPORTANCE[weight or kind]
    return {"type": kind, "day": day, "title": title, "repo": repo, "where": " · ".join(filter(None, (repo, file))),
            "pattern": pattern, "why": why or reason, "reasoned": bool(why), "rank": rank, "href": href}


def all_errors(ctx: dict) -> list[dict]:
    """Every error, from the issue log, GitHub and the events. Suggestions and minor findings are left out."""
    prs = pr_index(ctx)
    out = []
    for issue in ctx["issues"]:
        kind = "test" if issue.get("source") == "test" else "review"
        severity = issue.get("severity")
        if kind == "review" and severity not in ("blocker", "must-fix"):
            continue
        out.append(error_of(kind, local_day(issue.get("date"), ctx["zone"]), issue.get("issue") or "No description",
                            repo=issue.get("repo") or "", file=issue.get("file") or "", pattern=issue.get("pattern") or "",
                            why=issue.get("why") or "", weight="" if kind == "test" else severity))
    for repo in ctx["repos"]:
        for run in ctx["github"].get(repo, {}).get("checks") or []:
            title = f"{run.get('step') or 'Pull request checks'} failed"
            out.append(error_of("check", local_day(run["createdAt"], ctx["zone"]), title, repo=repo,
                                file=run["branch"], pattern=title, href=run["url"]))
    for change in change_requests(ctx):
        view = pr_view(prs, change["repo"], change["pr"])
        out.append(error_of("change", change["day"], change["reason"], repo=change["repo"],
                            file=change.get("file") or f"PR {change['pr']}", pattern=change.get("pattern") or "",
                            why=change.get("why") or "", href=view["href"]))
    for escape in events_of(ctx, "escape"):
        view = pr_view(prs, escape["repo"], escape["causedByPr"])
        title = escape.get("issue") or f"A bug from PR {escape['causedByPr']}" + (f": {view['title']}" if view["title"] else "")
        out.append(error_of("escape", escape["day"], title, repo=escape["repo"],
                            file=escape.get("file") or f"PR {escape['causedByPr']}", pattern=escape.get("pattern") or "",
                            why=escape.get("why") or "", weight=escape.get("stage") or "user", href=view["href"]))
    return out


def ranked_errors(errors: list[dict]) -> list[dict]:
    """One line per kind of error: most occurrences first, then the most important, then the newest."""
    groups: dict = {}
    for error in errors:
        groups.setdefault((error["pattern"] or error["title"]).strip().casefold(), []).append(error)
    labels = dict(ERROR_TYPES)
    lines = []
    for group in groups.values():
        group.sort(key=lambda e: (e["rank"], not e["reasoned"], -e["day"].toordinal()))
        top = group[0]
        places = list(dict.fromkeys(e["where"] for e in group if e["where"]))
        lines.append({"count": len(group), "title": top["title"], "where": places[:3], "more": max(0, len(places) - 3),
                      "why": top["why"], "type": labels[top["type"]], "href": top["href"], "rank": top["rank"],
                      "newest": max(e["day"] for e in group).toordinal()})
    lines.sort(key=lambda line: (-line["count"], line["rank"], -line["newest"]))
    return [{k: v for k, v in line.items() if k not in ("rank", "newest")} for line in lines]


def recording_starts(ctx: dict, errors: list[dict]) -> dict:
    """The week from which each kind of record counts, so that a week before it shows "not recorded" and never 0.

    `recordedFrom` in the settings says it. Without that, it is the week of the first record.
    """
    days: dict = {}
    for error in errors:
        days.setdefault(error["type"], []).append(error["day"])
    days["gate"] = [e["day"] for e in events_of(ctx, "gate")]
    days["retro"] = [e["day"] for e in events_of(ctx, "retro")]
    starts = {}
    for kind in (*dict(ERROR_TYPES), "gate", "retro"):
        found = [day for day in days.get(kind, []) if day]
        first = local_day(ctx["recordedFrom"].get(kind)) or (min(found) if found else None)
        starts[kind] = week_of(first) if first else None
    # A week has an error total once reviews or tests are recorded.
    starts["errors"] = min((starts[k] for k in ("review", "test") if starts[k]), default=None)
    return starts


def recorded_weeks(weeks, start) -> set:
    return {week for week in weeks if start and week >= start}


def ratio(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


# ---- one report per period -----------------------------------------------------
def errors_tab(data: dict, weeks: set) -> dict:
    starts = data["starts"]
    counted = recorded_weeks(weeks, starts["errors"])
    errors, commits = in_weeks(data["errors"], counted), in_weeks(data["commits"], counted)
    types = Counter(e["type"] for e in errors)
    by_repo, commits_by_repo = Counter(e["repo"] for e in errors), Counter(c["repo"] for c in commits)
    others = sorted(set(by_repo) - set(data["repos"]) - {""})
    return {
        "recorded": bool(counted), "errors": len(errors), "commits": len(commits), "perCommit": ratio(len(errors), len(commits)),
        "list": ranked_errors(errors),
        "types": [{"label": label, "count": types[kind] if recorded_weeks(weeks, starts[kind]) else None} for kind, label in ERROR_TYPES],
        "repos": [{"label": repo, "errors": by_repo[repo], "commits": commits_by_repo[repo]} for repo in (*data["repos"], *others)],
    }


def auto_decisions(data: dict, weeks: set) -> dict:
    """{(repo, number): the decision} for the pull requests that were marked for auto-merge. A stop wins."""
    out: dict = {}
    for event in in_weeks(data["gates"], weeks):
        marked = event.get("marked") or ("auto" if event["decision"] == "pass" or event.get("size") in AUTO_SIZES else "human")
        if marked != "auto" or event["decision"] == "not_ready":
            continue
        key = (event["repo"], event["pr"])
        if key not in out or event["decision"] == "stop":
            out[key] = event
    return out


def merge_tab(data: dict, weeks: set) -> dict:
    decisions = auto_decisions(data, weeks)
    stopped = [e for e in decisions.values() if e["decision"] == "stop"]
    stopped.sort(key=lambda e: e["at"], reverse=True)
    reviewed = [t for t in in_weeks(data["closed"], recorded_weeks(weeks, data["starts"]["change"]))
                if t.get("reviewedBy") == "human" and not t["canceled"]]
    repos = []
    for repo in data["repos"]:
        marked = [e for key, e in decisions.items() if key[0] == repo]
        human = [t for t in reviewed if t.get("repo") == repo]
        repos.append({"label": repo, "marked": len(marked), "merged": sum(e["decision"] == "pass" for e in marked),
                      "human": len(human), "changed": sum(data["was_changed"](t) for t in human)})
    return {
        "recorded": bool(recorded_weeks(weeks, data["starts"]["gate"])),
        "changesRecorded": bool(recorded_weeks(weeks, data["starts"]["change"])),
        "merged": len(decisions) - len(stopped), "stopped": len(stopped),
        "list": [{**pr_view(data["prs"], e["repo"], e["pr"]), "reason": e.get("reason") or "No reason logged"} for e in stopped],
        "repos": repos,
    }


def rejected_branches(ctx: dict) -> set:
    """(repo, number) of each pull request whose branch has a finding that blocked the merge."""
    by_branch = {(repo, pr["head"]): number for (repo, number), pr in pr_index(ctx).items() if pr["head"]}
    found = {(i.get("repo"), i.get("branch")) for i in ctx["issues"]
             if i.get("source") != "test" and i.get("severity") in ("blocker", "must-fix")}
    return {(key[0], by_branch[key]) for key in found if key in by_branch}


def review_loops(data: dict, weeks: set) -> list[dict]:
    """Per pull request that passed its review: how many reviews it needed. Each rejection adds a loop.

    A blocking finding proves one rejection, also when nobody logged the verdict.
    """
    rejected: Counter = Counter((c["repo"], c["pr"]) for c in data["changes"])
    passed: dict = {}
    rounds: Counter = Counter()
    for event in data["reviews"] + data["gates"]:
        if not event["day"]:
            continue
        key = (event["repo"], event["pr"])
        outcome = event.get("verdict") or event.get("decision")
        if outcome in ("changes_requested", "not_ready"):
            rejected[key] += 1
        elif outcome in ("approved", "pass"):
            passed[key] = max(passed.get(key, event["day"]), event["day"])
            rounds[key] = max(rounds[key], event.get("round") or 1)
    for key in data["rejectedBranches"]:
        rejected[key] = max(rejected[key], 1)
    done = [{"key": key, "day": day} for key, day in passed.items()]
    return [{**pr_view(data["prs"], *item["key"]), "loops": max(1 + rejected[item["key"]], rounds[item["key"]])}
            for item in in_weeks(done, weeks)]


def reviews_tab(data: dict, weeks: set) -> dict:
    tasks = in_weeks(data["closed"], recorded_weeks(weeks, data["starts"]["change"]))
    finished = [t for t in tasks if not t["canceled"]]
    changed = sum(data["was_changed"](t) for t in finished)
    unseen = sum(t.get("reviewedBy") != "human" and not data["was_changed"](t) for t in finished)
    requests = sorted(in_weeks(data["changes"], weeks), key=lambda c: c["at"], reverse=True)
    loops = sorted(review_loops(data, weeks), key=lambda item: -item["loops"])
    return {
        "recorded": bool(recorded_weeks(weeks, data["starts"]["change"])),
        "tasks": len(tasks), "changed": changed, "unseen": unseen, "clean": len(finished) - changed - unseen,
        "canceled": len(tasks) - len(finished),
        "list": [{**pr_view(data["prs"], c["repo"], c["pr"]), "reason": c["reason"], "category": c.get("category") or ""} for c in requests],
        "loops": {"average": round(sum(i["loops"] for i in loops) / len(loops), 1) if loops else None, "list": loops},
    }


def task_costs(events: list[dict], tasks: list[dict]) -> dict:
    """{task id: {minutes, cost, tokens}}: the sum of the runs of each task. Only runs with a cost count."""
    by_pr = {t["key"]: t["id"] for t in tasks if t["key"]}
    out: dict = {}
    for event in events:
        if event.get("cost") is None:
            continue
        task_id = event.get("taskId") or by_pr.get((event["repo"], event.get("pr")))
        total = out.setdefault(task_id, {"minutes": 0.0, "cost": 0.0, "tokens": 0})
        for key in total:
            total[key] += event.get(key) or 0
    return out


def cost_tab(data: dict, weeks: set) -> dict:
    tasks = in_weeks(data["closed"], weeks)
    rows = [{"code": t.get("code") or "", "title": t.get("title") or "", "size": size_group(t), "id": t["id"],
             **data["costs"][t["id"]]} for t in tasks if t["id"] in data["costs"]]
    sizes = []
    for size in (*SIZES, "canceled", ""):
        mine = [r for r in rows if r["size"] == size]
        closed = sum(size_group(t) == size for t in tasks)
        if size not in SIZES and not closed:
            continue
        sizes.append({"label": size.capitalize() or "Not sized", "closed": closed, "measured": len(mine),
                      **{key: sum(r[key] for r in mine) / len(mine) if mine else None for key in ("minutes", "cost", "tokens")},
                      "totalCost": sum(r["cost"] for r in mine) if mine else None})
    return {"closed": len(tasks), "canceled": sum(t["canceled"] for t in tasks), "measured": len(rows), "sizes": sizes,
            "list": sorted(rows, key=lambda r: -r["cost"])}


def retro_statuses(events) -> dict:
    """{suggestion id: the last decision of the user}."""
    return {e["id"]: e for e in events if e.get("kind") == "retro_status" and e.get("id")}


def retro_tab(data: dict, weeks: set) -> dict:
    """The suggestions per list, newest run first and then by rank. The ones that /retro saved by hand have no rank: they form one group per day."""
    rows = []
    for e in in_weeks(data["retros"], weeks):
        row = {key: e.get(key) or "" for key in ("id", "suggestion", "why", "evidence", "fix", "level", "repo")}
        rows.append({**row, "list": e.get("list") or "retro", "rank": e.get("rank"), "top": e.get("top"), "group": e["at"] if e.get("rank") else e["day"].isoformat(),
                     "status": data["retroStatuses"].get(e.get("id"), {}).get("status", "open")})

    def ranked(found, key):
        found.sort(key=lambda row: row[key] or math.inf)
        return sorted(found, key=lambda row: row["group"], reverse=True)  # "2026-12-14T…" sorts above "2026-12-14"

    runs = sorted(in_weeks(data["retroRuns"], weeks), key=lambda e: e["at"])
    return {"lists": {"top": ranked([row for row in rows if row["top"]], "top"),
                      **{name: ranked([row for row in rows if row["list"] == name], "rank") for name in RETRO_LISTS}},
            "run": {key: runs[-1].get(key) for key in ("at", "since", "cost")} if runs else None}


TABS = {"errors": errors_tab, "merge": merge_tab, "reviews": reviews_tab, "cost": cost_tab, "retro": retro_tab}


# ---- the paragraph on top of the page -------------------------------------------
def percent(value: float) -> str:
    return f"{100 * value:.0f}%"


def moved(now: float, before: float | None, show) -> str:
    """", up from 45%": how a number moved. Nothing when there is no number before it."""
    if before is None:
        return ""
    if show(now) == show(before):
        return ", the same as the week before"
    return f", {'up' if now > before else 'down'} from {show(before)}"


def counted(number: int, one: str) -> str:
    return f"{number or 'no'} {one}{'' if number == 1 else 's'}"


def task_sentence(tasks: int, before: int | None, canceled: int = 0) -> str:
    text = f"{counted(tasks, 'task').capitalize()} {'was' if tasks == 1 else 'were'} closed"
    if canceled:
        text += f" ({canceled} canceled)"
    if before is None:
        return f"{text}."
    if tasks == before:
        return f"{text}, the same as the week before."
    return f"{text}, {abs(tasks - before)} {'more' if tasks > before else 'fewer'} than the week before ({before})."


def error_sentences(tab: dict, before: dict | None) -> list[str]:
    if not tab.get("recorded"):
        return ["Errors were not recorded."]
    errors = tab["errors"]
    text = f"There {'was' if errors == 1 else 'were'} {counted(errors, 'error')} {'in' if tab['commits'] else 'and'} {counted(tab['commits'], 'commit')}"
    if tab["perCommit"]:
        text += f", or {tab['perCommit']:.2f} per commit"
    if before is not None:
        if not before.get("recorded"):
            text += ", and the week before has no record of errors"
        elif tab["perCommit"] is not None and before["perCommit"] is not None:
            text += moved(tab["perCommit"], before["perCommit"], lambda value: f"{value:.2f}" if value else "0")
        else:
            text += f", compared with {counted(before['errors'], 'error')} the week before"
    out = [f"{text}."]
    if errors:
        top = tab["list"][0]
        title = textwrap.shorten(top["title"], 120, placeholder="…").rstrip(".")
        title += "" if title.endswith("…") else "."
        out.append(f"The most frequent one occurred {top['count']} times: {title}" if top["count"] > 1 else f"The most important one: {title}")
    return out


def other_sentences(report: dict, before: dict) -> list[tuple[float, str]]:
    """(how much it changed, sentence) for each other result that has data. Without a number to compare, the change is 0."""
    out = []

    def add(now, earlier, text, show, relative=False):
        change = 0.0 if earlier is None else abs(now - earlier) / (earlier if relative and earlier else 1)
        out.append((change, text.format(show(now), moved(now, earlier, show))))

    def share(tab, part, *whole):
        total = sum(tab.get(key) or 0 for key in whole)
        return tab[part] / total if tab.get("recorded") and total else None

    merge, reviews, cost = report["merge"], report["reviews"], report["cost"]
    stopped = share(merge, "stopped", "merged", "stopped")
    if stopped is not None:
        add(stopped, share(before.get("merge", {}), "stopped", "merged", "stopped"),
            f"The tripwire stopped {merge['stopped']} of {counted(merge['merged'] + merge['stopped'], 'PR')} marked for auto-merge ({{}}{{}}).", percent)
    changed = share(reviews, "changed", "changed", "clean")
    if changed is not None:
        add(changed, share(before.get("reviews", {}), "changed", "changed", "clean"),
            f"You asked for changes in {reviews['changed']} of {counted(reviews['changed'] + reviews['clean'], 'task')} that you reviewed ({{}}{{}}).", percent)
    loops = reviews.get("loops", {}).get("average")
    if loops:
        add(loops, before.get("reviews", {}).get("loops", {}).get("average"), "A PR needed {} review loops on average{}.", lambda value: f"{value:.1f}", True)

    def average_cost(tab):
        return sum(row["cost"] for row in tab["list"]) / tab["measured"] if tab.get("measured") else None

    if average_cost(cost) is not None:
        add(average_cost(cost), average_cost(before.get("cost", {})),
            f"A task cost {{}} on average{{}} ({cost['measured']} of {cost['closed']} measured).", lambda value: f"${value:.2f}", True)

    def sizes(tab):
        return {size["label"]: size["closed"] / tab["closed"] for size in tab["sizes"]} if tab.get("closed") else {}

    now, earlier = sizes(cost), sizes(before.get("cost", {}))
    if now:
        label = max(now, key=lambda name: abs(now[name] - earlier.get(name, 0)) if earlier else now[name])
        name = "Tasks without a size" if label == "Not sized" else f"{label} tasks"
        add(now[label], earlier.get(label, 0) if earlier else None, f"{name} were {{}} of the total{{}}.", percent)
    return out


def overview(report: dict, before: dict | None, tasks: int, tasks_before: int | None, running: bool, canceled: int = 0) -> str:
    """The most important results of a period in a few sentences: tasks, errors, and the three others that changed most."""
    others = sorted(other_sentences(report, before or {}), key=lambda item: -item[0])[:3]
    parts = [task_sentence(tasks, tasks_before, canceled), *error_sentences(report["errors"], before and before["errors"]), *(text for _, text in others)]
    return " ".join([*parts, *(["This week is not over yet."] if running else [])])


def report_for(data: dict, weeks: set) -> dict:
    """Every tab of one period. A tab that fails says so and leaves the others alone."""
    out = {}
    for name, build in TABS.items():
        try:
            out[name] = build(data, weeks)
        except Exception as err:  # noqa: BLE001 - one broken tab must not hide the others
            out[name] = {"failed": f"The calculation failed: {err}"}
    return out


def safe_overview(*args) -> dict:
    try:
        return {"text": overview(*args)}
    except Exception as err:  # noqa: BLE001 - the numbers below it must stay visible
        return {"failed": f"The summary failed: {err}"}


def week_range(ctx: dict, data: dict) -> list[dt.date]:
    """Every week from the first closed task or error to now, oldest first, and no more than MAX_WEEKS."""
    last = week_of(local_day(ctx["now"], ctx["zone"]))
    days = [item["day"] for name in ("closed", "errors") for item in data[name] if item["day"]]
    first = min([week_of(day) for day in days] or [last])
    first = min(last, max(first, last - dt.timedelta(weeks=MAX_WEEKS - 1)))
    return [first + dt.timedelta(weeks=n) for n in range((last - first).days // 7 + 1)]


def compute_report(ctx: dict) -> dict:
    """Pure: the weekly line, and one report per week plus "all", from a ctx dict (see build_metrics)."""
    errors = [e for e in all_errors(ctx) if e["day"]]
    closed = closed_tasks(ctx)
    changes = change_requests(ctx)
    changed_prs = {(c["repo"], c["pr"]) for c in changes}
    changed_ids = {c["taskId"] for c in changes if c.get("taskId")}
    data = {
        "repos": ctx["repos"], "prs": pr_index(ctx), "errors": errors, "closed": closed, "changes": changes,
        "commits": [{"repo": repo, "day": local_day(at, ctx["zone"])} for repo in ctx["repos"]
                    for at in ctx["github"].get(repo, {}).get("commits") or []],
        "gates": events_of(ctx, "gate"), "reviews": events_of(ctx, "review"), "retros": events_of(ctx, "retro"),
        "retroRuns": events_of(ctx, "retro_run"), "retroStatuses": retro_statuses(ctx["events"]),
        "rejectedBranches": rejected_branches(ctx), "costs": task_costs(events_of(ctx, "run"), closed), "starts": recording_starts(ctx, errors),
        "was_changed": lambda task: task["key"] in changed_prs or task["id"] in changed_ids,
    }
    weeks = week_range(ctx, data)
    reports = {week.isoformat(): report_for(data, {week}) for week in weeks}
    reports["all"] = report_for(data, set(weeks))
    totals = [len(in_weeks(closed, {week})) for week in weeks]
    canceled = [sum(bool(t["canceled"]) for t in in_weeks(closed, {week})) for week in weeks]
    for index, week in enumerate(weeks):
        before = reports[weeks[index - 1].isoformat()] if index else None
        reports[week.isoformat()]["overview"] = safe_overview(
            reports[week.isoformat()], before, totals[index], totals[index - 1] if index else None, week == weeks[-1], canceled[index])
    reports["all"]["overview"] = safe_overview(reports["all"], None, sum(totals), None, False, sum(canceled))
    trend = []
    for week in weeks:
        tab = reports[week.isoformat()]["errors"]
        tasks = len(in_weeks(closed, {week}))
        found = tab["errors"] if tab.get("recorded") else None
        trend.append({"week": week.isoformat(), "tasks": tasks, "canceled": sum(bool(t["canceled"]) for t in in_weeks(closed, {week})), "errors": found,
                      "perTask": None if found is None else ratio(found, tasks), "perCommit": tab.get("perCommit")})
    return {"weeks": [week.isoformat() for week in weeks], "defaultWeek": weeks[-1].isoformat(),
            "recordedFrom": {kind: start.isoformat() if start else None for kind, start in data["starts"].items()},
            "averagePerCommit": reports["all"]["errors"].get("perCommit"), "trend": trend, "reports": reports}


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
        report = compute_report({
            "now": now, "zone": None, "board": board or {}, "github": github, "repos": REPOS,
            "events": read_jsonl(data_dir / EVENTS_NAME), "issues": read_jsonl(data_dir / ARCHIVE_NAME),
            "recordedFrom": SETTINGS["recordedFrom"],
        })
    return {"generatedAt": iso(now), "githubAt": github_at, "stale": bool(error), "error": error, **report}
