"""Hourly collector for the Metrics page. Task Scheduler runs it; see README.md.

Code finds the new agent logs, splits each session between its tasks, adds up time and cost,
notes where Claude lost time (friction.py), and checks every value. Claude Haiku (no tools) only turns a review's text into fields.
Nothing new means no Haiku call.
"""
import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import friction
import metrics

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
LOGS = Path.home() / ".claude" / "projects"
STATE = DATA / "collector-state.json"
RUN_LOG = DATA / "collector.log"
MODEL = "claude-haiku-4-5"
MAX_CALLS = 10
BACKFILL_DAYS = 14
REVIEW_IDLE = 5 * 60
RUN_IDLE = 2 * 3600
ACTIVE_GAP = 5 * 60
AFTER_DONE = dt.timedelta(minutes=10)
TOKEN_KINDS = ("input_tokens", "cache_creation_input_tokens", "output_tokens")  # cache reads are left out
# US dollars per million tokens at API prices: input, output, cache read. A 5-minute cache write costs 1.25 times
# the input and a 1-hour write 2 times. Checked on 2026-12-24: https://platform.claude.com/docs/en/about-claude/pricing
PRICES = {
    "claude-fable-5-2": (8, 40, 0.20), "claude-fable-5-1": (10, 50, 0.25), "claude-fable-5": (10, 50, 1),
    "claude-opus-5-6": (4, 20, 0.20), "claude-sonnet-5-6": (2, 10, 0.10),
    "claude-opus-5-5": (4, 20, 0.20), "claude-opus-5": (5, 25, 0.50), "claude-opus-4-8": (5, 25, 0.50),
    "claude-sonnet-5-5": (2, 10, 0.10), "claude-sonnet-5": (2, 10, 0.20), "claude-sonnet-4-6": (3, 15, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01), "claude-haiku-4-5": (1, 5, 0.10),
}
LONG_PROMPT = {"claude-haiku-5-5": (0.50, 2.50, 0.05)}  # for prompts of more than 100,000 tokens
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
VERDICT = re.compile(r"\bAPPROVED\b|\bCHANGES[ _]REQUESTED\b", re.I)
PR_URL = re.compile(r"github\.com/" + re.escape(metrics.OWNER) + r"/([\w-]+)/pull/(\d+)")
SECRETS = re.compile(
    r"gh[pousr]_\w{20,}|github_pat_\w{20,}|sk-[\w-]{16,}|AKIA\w{16}|eyJ[\w-]{10,}\.[\w.-]+"
    r"|(?i:bearer\s+)\S+"
    r"|(?i:[\w-]*(?:token|secret|password|passwd|api[_-]?key)[\w-]*[\"']?\s*[=:]\s*)\S+"
    r"|-----BEGIN[^-]+PRIVATE KEY-----[\s\S]*?-----END[^-]+-----")
EMPTY = {"is_review": False}


def log(text):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {text}"
    if sys.stdout:
        print(line)
    lines = RUN_LOG.read_text(encoding="utf-8").splitlines()[-999:] if RUN_LOG.exists() else []
    RUN_LOG.write_text("\n".join(lines + [line]) + "\n", encoding="utf-8")


def redact(text):
    return SECRETS.sub("[redacted]", text)


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def review_candidate(rows):
    """Return (task, final message, time) when the agent's last message gives a verdict."""
    task = next((text_of(r["message"].get("content")) for r in rows
                 if r.get("type") == "user" and isinstance(r.get("message"), dict)), "")
    final, at = "", ""
    for row in reversed(rows):
        if row.get("type") == "assistant":
            final = text_of(row["message"].get("content"))
            if final.strip():
                at = row.get("timestamp", "")
                break
    return (task, final, at) if VERDICT.search(final) else None


def ask_haiku(task, final):
    claude = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude.exe")
    prompt = (HERE / "haiku-instructions.md").read_text(encoding="utf-8")
    prompt = prompt.replace("<repos>", ", ".join(f"`{repo}`" for repo in metrics.REPOS))
    prompt += f"\n\n<agent_task>\n{redact(task)[:6000]}\n</agent_task>\n<final_message>\n{redact(final)[:16000]}\n</final_message>\n"
    done = subprocess.run(
        [claude, "-p", "--model", MODEL, "--tools", "", "--strict-mcp-config",
         "--disable-slash-commands", "--no-session-persistence"],
        input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=180,
        cwd=DATA, creationflags=NO_WINDOW)
    if done.returncode:
        raise RuntimeError(f"claude exit {done.returncode}: {redact(done.stdout + done.stderr)[:200]}")
    start, end = done.stdout.find("{"), done.stdout.rfind("}")
    answer = json.loads(done.stdout[start:end + 1])
    if not isinstance(answer, dict):
        raise ValueError("Haiku did not return an object")
    return answer


def clean_review(answer, task, final):
    """Keep only the values that the log itself contains."""
    source = f"{task}\n{final}"
    if answer.get("is_review") is not True or answer.get("repo") not in metrics.REPOS:
        return EMPTY
    if answer["repo"] not in source:
        return EMPTY
    verdict = answer.get("verdict")
    words = {"approved": r"\bAPPROVED\b", "changes_requested": r"\bCHANGES[ _]REQUESTED\b"}
    if verdict not in words or not re.search(words[verdict], final, re.I):
        return EMPTY
    pr = answer.get("pr")
    if not (type(pr) is int and re.search(rf"(?:/pull/|#|\bPR\s+#?|pull request\s+#?){pr}\b", source, re.I)):
        pr = None
    branch = answer.get("branch")
    branch = branch if isinstance(branch, str) and branch not in ("", metrics.MAIN, metrics.RELEASE) and branch in source else ""
    findings = []
    for item in answer.get("findings") or []:
        if not isinstance(item, dict) or item.get("severity") not in ("blocker", "must-fix", "suggestion"):
            continue
        found = {k: redact(str(item.get(k) or ""))[:400] for k in ("severity", "rule", "file", "issue", "fix", "pattern", "why")}
        for key in ("rule", "file"):
            if found[key] and found[key].replace("`", "") not in final.replace("`", ""):
                found[key] = ""
        if found["issue"]:
            findings.append(found)
    return {"is_review": True, "repo": answer["repo"], "pr": pr, "branch": branch,
            "verdict": verdict, "findings": findings}


def pr_for_branch(repo, branch):
    done = subprocess.run(
        ["gh", "pr", "list", "-R", f"{metrics.OWNER}/{repo}", "--state", "all", "--head", branch, "--json", "number"],
        capture_output=True, text=True, encoding="utf-8", timeout=60, creationflags=NO_WINDOW)
    rows = json.loads(done.stdout) if done.returncode == 0 else []
    return rows[0]["number"] if len(rows) == 1 else None


def task_for_pr(repo, pr):
    """The board task of a PR, only when exactly one task links to it."""
    board = json.loads((DATA / "board.json").read_text(encoding="utf-8"))
    hits = [t for t in board["tasks"] if (t.get("prLink") or "").rstrip("/").endswith(f"/{repo}/pull/{pr}")]
    return {"taskId": hits[0]["id"], "size": hits[0].get("size") or ""} if len(hits) == 1 else {}


def own_key(event):
    return f"{event['kind']}|{event['repo']}|{event.get('pr')}|{event['at']}"


def save_review(review, at, state, dry):
    """Log the review and its findings, unless the workflow already logged that PR or branch itself."""
    repo, pr = review["repo"], review["pr"]
    if pr is None and review["branch"]:
        pr = pr_for_branch(repo, review["branch"])
    events = [e for e in metrics.read_jsonl(DATA / metrics.EVENTS_NAME)
              if e.get("kind") == "review" and e.get("repo") == repo and e.get("pr") == pr]
    live = any(own_key(e) not in state["written"] for e in events)
    if pr is not None and not live:
        event = {"kind": "review", "repo": repo, "pr": pr, "round": len(events) + 1, "verdict": review["verdict"],
                 "reviewer": "collector", "findings": len(review["findings"]), "at": at, **task_for_pr(repo, pr)}
        if dry:
            print("WOULD LOG", event)
        else:
            metrics.append_event(DATA, event)
            state["written"].append(own_key(event))
    archive = metrics.read_jsonl(DATA / metrics.ARCHIVE_NAME)
    logged = any(i.get("repo") == repo and review["branch"] and i.get("branch") == review["branch"]
                 and i.get("collector") is not True for i in archive)
    if live or logged:
        return
    for found in review["findings"]:
        issue = {"date": at[:10], "repo": repo, "branch": review["branch"], "source": "review", **found, "collector": True}
        if dry:
            print("WOULD ARCHIVE", issue)
        else:
            with open(DATA / metrics.ARCHIVE_NAME, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(issue, ensure_ascii=False) + "\n")


def blocks_of(row, kind):
    """The blocks of one type ("tool_use", "tool_result") in a log row."""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict) and b.get("type") == kind] if isinstance(content, list) else []


def is_prompt(row):
    """True for a message that the user typed, so the time before it is waiting time."""
    if row.get("type") != "user" or row.get("isMeta") or blocks_of(row, "tool_result"):
        return False
    return bool(text_of((row.get("message") or {}).get("content")).strip())


def created_prs(rows):
    """{tool call: (repo, number)} for the PRs that this session opened itself with `gh pr create`."""
    calls, prs = set(), {}
    for row in rows:
        for block in blocks_of(row, "tool_use"):
            if re.search(r"(?:^|&&|;|\n)\s*gh pr create\b", str((block.get("input") or {}).get("command", ""))):
                calls.add(block.get("id"))
        for block in blocks_of(row, "tool_result"):
            if block.get("tool_use_id") in calls:
                found = {(r, int(n)) for r, n in PR_URL.findall(json.dumps(block.get("content")))}
                if len(found) == 1:
                    prs[block["tool_use_id"]] = found.pop()
    return prs


def task_names(tasks, branches):
    """{task id: pattern} that finds a task in a tool call: its ID, its PR or its branch."""
    names = {}
    for task in tasks:
        words = [re.escape(task["id"])]
        key = metrics.pr_number_from_link(task.get("prLink", ""))
        if key:
            repo, number = re.escape(key[0]), key[1]
            words += [rf"{repo}/pulls?/{number}\b", rf"gh pr \w+ {number}\b[^\n;&|]*{repo}\b", rf"merge-task-pr\.sh {repo} {number}\b"]
            branch = branches.get(key)
            if branch and list(branches.values()).count(branch) == 1:  # the same name in two repos proves nothing
                words.append(rf"(?<![\w/-]){re.escape(branch)}(?![\w/-])")
        names[task["id"]] = re.compile("|".join(words))
    return names


def worked_tasks(rows, tasks):
    """The tasks that this session did: it opened their PR or moved them to In Development. A mention isn't enough."""
    opened = set(created_prs(rows).values())
    done = [t for t in tasks if metrics.pr_number_from_link(t.get("prLink", "")) in opened]
    calls = [json.dumps(b.get("input")) for row in rows for b in blocks_of(row, "tool_use")]
    moves = [call for call in calls if re.search(r"in_progress|in-progress|development", call)]
    return done + [t for t in tasks if t not in done and any(t["id"] in call for call in moves)]


NOBODY = frozenset()


def named_tasks(text, names):
    return frozenset(task_id for task_id, pattern in names.items() if pattern.search(text))


def split_session(rows, names):
    """The tasks of each row, as a set. A tool call that names tasks starts the work on them.

    Several tasks in one call are a batch, and share the work. The rows between the user's prompt
    and that call belong to it too: they are its preparation.
    """
    owners, current, prompt, switched = [], NOBODY, 0, False
    for index, row in enumerate(rows):
        if is_prompt(row):
            prompt, switched = index, False
        calls = [json.dumps(b.get("input"), ensure_ascii=False) for b in blocks_of(row, "tool_use")]
        named = NOBODY.union(*(named_tasks(call, names) for call in calls))
        if named:
            if not switched:
                owners[prompt:] = [named] * (index - prompt)
            current, switched = named, True
        owners.append(current)
    return owners


def price_of(usage, model):
    """The cost of one answer in US dollars at API prices, or None for a model without a price."""
    name = next((n for n in PRICES if model == n or re.fullmatch(re.escape(n) + r"-\d{8}", model)), None)
    if not name:
        return None
    price_in, price_out, price_read = PRICES[name]
    written = usage.get("cache_creation_input_tokens") or 0
    long = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
    read = usage.get("cache_read_input_tokens") or 0
    fresh = usage.get("input_tokens") or 0
    if name in LONG_PROMPT and fresh + written + read > 100_000:
        price_in, price_out, price_read = LONG_PROMPT[name]
    total = (fresh * price_in + (written - long) * price_in * 1.25 + long * price_in * 2
             + read * price_read + (usage.get("output_tokens") or 0) * price_out)
    return total * (2 if usage.get("speed") == "fast" else 1) / 1_000_000


def active_minutes(spans):
    """The length of the spans together. Time when two agents worked at once counts once."""
    total, last = 0.0, None
    for start, end in sorted(spans):
        if last is not None and start < last:
            start = last
        if end > start:
            total += (end - start).total_seconds()
        last = end if last is None else max(last, end)
    return total / 60


def task_runs(rows, agent_rows, tasks, branches, counted):
    """One run event per task that the session worked on. Tasks of a batch get equal shares. `counted` holds the time up to which a task is done:
    a copied or continued session repeats earlier rows, and they count once."""
    worked = {t["id"]: t for t in worked_tasks(rows, tasks)}
    if not worked:
        return []
    names = task_names(worked.values(), branches)
    owners = split_session(rows, names)
    streams = [list(zip(rows, owners))]
    times = [(metrics.parse_ts(r.get("timestamp")), o) for r, o in zip(rows, owners)]
    times = [(at, owner) for at, owner in times if at]
    for group in agent_rows:
        first = next((r for r in group if r.get("type") == "user"), {})
        begin = metrics.parse_ts(first.get("timestamp"))
        owner = named_tasks(text_of((first.get("message") or {}).get("content")), names)
        if not owner and begin:  # the agent's task is the one that the session worked on then
            owner = next((o for at, o in reversed(times) if at <= begin), NOBODY)
        streams.append([(row, owner) for row in group])
    found = {task_id: {"spans": {}, "usage": {}, "agents": set(), "last": None} for task_id in worked}
    for number, stream in enumerate(streams):
        before = None
        for row, owner in stream:
            at = metrics.parse_ts(row.get("timestamp"))
            if not at:
                continue
            previous, before = before, (at, owner)
            message = row.get("message")
            answered = row.get("type") == "assistant" and isinstance(message, dict) and message.get("usage")
            working = previous and previous[1] == owner and not is_prompt(row) and (at - previous[0]).total_seconds() <= ACTIVE_GAP
            for task_id in owner:
                closed = metrics.parse_ts(worked[task_id].get("doneAt") or worked[task_id].get("canceledAt"))
                until = metrics.parse_ts(counted.get(task_id))
                if (closed and at > closed + AFTER_DONE) or (until and at <= until):
                    continue
                run = found[task_id]
                run["agents"].add(number)
                run["last"] = max(run["last"] or at, at)
                if working:
                    run["spans"].setdefault(len(owner), []).append((previous[0], at))
                if answered:
                    run["usage"][message.get("id")] = (message["usage"], str(message.get("model", "")), len(owner))
    events = []
    for task_id, run in found.items():
        usage = [entry for entry in run["usage"].values() if not entry[1].startswith("<")]
        if not usage:
            continue
        prices = [price_of(use, model) for use, model, _ in usage]
        if None in prices:
            log(f"No price for {', '.join(sorted({u[1] for u, p in zip(usage, prices) if p is None}))}: "
                f"task {task_id} has no cost. Add the model to PRICES in collect.py.")
            continue
        models = [model for _, model, _ in usage]
        event = {"kind": "run", "repo": worked[task_id].get("repo") or "unknown", "taskId": task_id,
                 "size": worked[task_id].get("size") or "", "model": max(set(models), key=models.count),
                 "agents": len(run["agents"]), "cost": round(sum(price / share for price, (_, _, share) in zip(prices, usage)), 4),
                 "minutes": round(sum(active_minutes(spans) / share for share, spans in run["spans"].items()), 1),
                 "tokens": round(sum((use.get(k) or 0) / share for use, _, share in usage for k in TOKEN_KINDS)),
                 "at": run["last"].isoformat()}
        key = metrics.pr_number_from_link(worked[task_id].get("prLink", ""))
        if key:
            event["pr"] = key[1]
        events.append(event)
    return events


def load_state():
    """`sessions` holds the time of each session file when it was read, and `counted` the time up to which a task is counted."""
    state = {"since": time.time() - BACKFILL_DAYS * 86400, "agents": {}, "sessions": {}, "counted": {}, "written": []}
    if STATE.exists():
        state.update(json.loads(STATE.read_text(encoding="utf-8")))
        if isinstance(state["sessions"], list):  # an older version: read every session again, now with costs
            state["sessions"] = {}
    return state


def save_state(state):
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temp, STATE)


def collect(dry=False, limit=MAX_CALLS):
    state, now, calls, failed = load_state(), time.time(), 0, 0
    metrics.ingest_issues(DATA, metrics.reviews_dir_default())
    files = sorted((f for f in LOGS.rglob("*.jsonl") if f.stat().st_mtime >= state["since"]),
                   key=lambda f: f.stat().st_mtime)
    for path in files:
        if "subagents" not in path.parts or now - path.stat().st_mtime < REVIEW_IDLE:
            continue
        tries = state["agents"].get(path.stem, 0)
        if tries == "done" or tries >= 3:
            continue
        rows = metrics.read_jsonl(path)
        found = review_candidate(rows)
        if found:
            if calls >= limit:
                continue
            calls += 1
            try:
                answer = clean_review(ask_haiku(*found[:2]), *found[:2])
                if answer["is_review"]:
                    save_review(answer, found[2], state, dry)
            except Exception as error:
                failed += 1
                state["agents"][path.stem] = tries + 1
                log(f"{path.stem}: {type(error).__name__}: {redact(str(error))[:200]}")
                continue
        state["agents"][path.stem] = "done"
        if not dry:
            save_state(state)
    board = json.loads((DATA / "board.json").read_text(encoding="utf-8"))
    branches = metrics.cached_branches(DATA)
    for path in files:
        changed = path.stat().st_mtime
        if "subagents" in path.parts or state["sessions"].get(path.stem) == changed or now - changed < RUN_IDLE:
            continue
        rows = metrics.read_jsonl(path)
        agents = [metrics.read_jsonl(f) for f in (path.parent / path.stem / "subagents").rglob("*.jsonl")]
        for event in task_runs(rows, agents, board["tasks"], branches, state["counted"]):
            print("WOULD LOG", event) if dry else metrics.append_event(DATA, event)
            state["counted"][event["taskId"]] = event["at"]
        state["sessions"][path.stem] = changed
    if not dry:
        save_state(state)
        try:
            friction.update(LOGS, DATA, now, redact)
        except Exception as error:  # noqa: BLE001 - reviews and costs are saved already
            failed += 1
            log(f"Friction: {type(error).__name__}: {redact(str(error))[:200]}")
    log(f"{'Dry run' if dry else 'Run'}: {calls} Haiku calls, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="show what would be logged, write no data")
    parser.add_argument("--limit", type=int, default=MAX_CALLS, help="most Haiku calls in this run")
    options = parser.parse_args()
    sys.exit(collect(options.dry_run, options.limit))
