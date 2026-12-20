"""Hourly collector for the Metrics page. Task Scheduler runs it; see README.md.

Code finds the new agent logs, counts tokens and checks every value. Claude Haiku
(no tools) only turns a review's text into fields. Nothing new means no Haiku call.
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
        found = {k: redact(str(item.get(k) or ""))[:400] for k in ("severity", "rule", "file", "issue", "fix")}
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


def created_prs(rows):
    """PRs that this session opened itself: `gh pr create` calls and the link each printed."""
    calls, prs = set(), set()
    for row in rows:
        content = (row.get("message") or {}).get("content") if isinstance(row.get("message"), dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and re.search(
                    r"(?:^|&&|;|\n)\s*gh pr create\b", str((block.get("input") or {}).get("command", ""))):
                calls.add(block.get("id"))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                prs.update((r, int(n)) for r, n in PR_URL.findall(json.dumps(block.get("content"))))
    return prs


def run_event(rows, agent_rows):
    """Count a session that opened exactly one PR. Cache reads are left out of the tokens."""
    prs = created_prs(rows)
    if len(prs) != 1:
        return None
    repo, pr = next(iter(prs))
    if repo not in metrics.REPOS:
        return None
    usage, models, stamps = {}, {}, []
    main_rows = {id(row) for row in rows}
    for row in rows + [r for group in agent_rows for r in group]:
        moment = metrics.parse_ts(row.get("timestamp"))
        if moment:
            stamps.append(moment)
        message = row.get("message")
        if row.get("type") == "assistant" and isinstance(message, dict) and message.get("usage"):
            use = message["usage"]
            usage[message.get("id")] = sum(use.get(k) or 0 for k in
                                           ("input_tokens", "cache_creation_input_tokens", "output_tokens"))
            if id(row) in main_rows and not str(message.get("model", "")).startswith("<"):
                models[message["model"]] = models.get(message["model"], 0) + 1
    stamps.sort()
    active = sum(min(g, ACTIVE_GAP) for g in ((b - a).total_seconds() for a, b in zip(stamps, stamps[1:])) if g <= ACTIVE_GAP)
    event = {"kind": "run", "repo": repo, "pr": pr, "agents": 1 + len(agent_rows), "tokens": sum(usage.values()),
             "minutes": round(active / 60, 1), "at": metrics.iso(stamps[-1]), **task_for_pr(repo, pr)}
    if models:
        event["model"] = max(models, key=models.get)
    if not agent_rows:
        event["pattern"] = "single"
    elif len(agent_rows) == 1 and review_candidate(agent_rows[0]):
        event["pattern"] = "builder_verifier"
    return event


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"since": time.time() - BACKFILL_DAYS * 86400, "agents": {}, "sessions": [], "written": []}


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
    known = {(e.get("repo"), e.get("pr")) for e in metrics.read_jsonl(DATA / metrics.EVENTS_NAME) if e.get("kind") == "run"}
    for path in files:
        if "subagents" in path.parts or path.stem in state["sessions"] or now - path.stat().st_mtime < RUN_IDLE:
            continue
        rows = metrics.read_jsonl(path)
        agents = [metrics.read_jsonl(f) for f in (path.parent / path.stem / "subagents").rglob("*.jsonl")] if created_prs(rows) else []
        event = run_event(rows, agents)
        if event and (event["repo"], event["pr"]) not in known:
            known.add((event["repo"], event["pr"]))
            print("WOULD LOG", event) if dry else metrics.append_event(DATA, event)
        state["sessions"].append(path.stem)
    if not dry:
        save_state(state)
    log(f"{'Dry run' if dry else 'Run'}: {calls} Haiku calls, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="show what would be logged, write no data")
    parser.add_argument("--limit", type=int, default=MAX_CALLS, help="most Haiku calls in this run")
    options = parser.parse_args()
    sys.exit(collect(options.dry_run, options.limit))
