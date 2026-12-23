"""Highground Manager: a local scrum board.

Serves the board UI from ./static and a small JSON API backed by
./data/board.json. Python standard library only.

    python server.py            # http://127.0.0.1:8765
    python server.py --port 9000
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
import threading
import uuid
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import settings

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA_DIR = ROOT / "data"
DATA_FILE = DATA_DIR / "board.json"
HISTORY_NAME = "status-history.jsonl"
DEPENDENCY_HISTORY_NAME = "dependency-history.jsonl"
SETTINGS = settings.load()

STATUSES = ("backlog", "todo", "development", "review", "done", "archived", "canceled")
# The board says "In Development" and "Reviewing". Accept the other common names too.
STATUS_ALIASES = {
    "in_progress": "development", "in-progress": "development", "inprogress": "development",
    "in_development": "development", "in-development": "development",
    "in_review": "review", "in-review": "review", "inreview": "review",
    "checking_for_review": "review", "checking-for-review": "review", "reviewing": "review",
    "to_do": "todo", "to-do": "todo",
    "cancelled": "canceled", "cancel": "canceled",
}
# A task's size. An empty string means it hasn't been sized yet.
SIZES = ("tiny", "small", "medium", "large")
SIZE_ALIASES = {"t": "tiny", "xs": "tiny", "s": "small", "sm": "small", "m": "medium", "md": "medium", "med": "medium", "l": "large", "lg": "large"}
# Who reviews the change before it counts as done. A new size sets it; the user or an agent can change it.
REVIEWERS = ("human", "robot")
REVIEWER_ALIASES = {"\U0001F9D1": "human", "\U0001F464": "human", "person": "human", "\U0001F916": "robot", "agent": "robot"}
DEFAULT_REVIEWER = SETTINGS["reviewerBySize"]
# Who does the task. The board shows a "human" task with stripes in the color of its repo.
DOERS = ("agent", "human")
DOER_ALIASES = {"": "agent", "\U0001F916": "agent", "robot": "agent", "\U0001F9D1": "human", "\U0001F464": "human", "person": "human"}
# In these sizes the success criteria are a checklist ("- [ ] ..." lines) that the reviewer ticks.
CHECKLIST_SIZES = SETTINGS["checklistSizes"]
ARCHIVE_AFTER = dt.timedelta(days=7)
MERGE_CHECK_SECONDS = 60
LIST_KINDS = ("projects", "repos", "workTypes")
TEXT_FIELDS = ("title", "description", "successCriteria", "tests", "prLink", "project", "repo", "size", "reviewedBy", "doneBy")
TASK_FIELDS = TEXT_FIELDS + ("workTypes", "status", "order", "blockedBy")
# A blocker stops blocking once it reaches one of these statuses. A canceled task is no longer needed.
FINISHED_STATUSES = ("done", "archived", "canceled")
# The statuses that the Done column shows.
DONE_COLUMN = ("done", "canceled")

DEFAULT_BOARD = {
    "projects": [],
    "repos": [],
    "workTypes": ["Frontend", "Backend", "Database", "DevOps", "Testing", "Design", "Documentation"],
    "tasks": [],
    # The last number given to each code prefix ("B" for a repo named "blog", "" for a task without one repo).
    # Numbers only go up, so a deleted task's code is never given again.
    "codeCounters": {},
}

lock = threading.Lock()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def read_board() -> dict:
    """The saved board, with defaults for missing keys, as it is on disk."""
    if not DATA_FILE.exists():
        return json.loads(json.dumps(DEFAULT_BOARD))
    board = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    for key, value in DEFAULT_BOARD.items():
        board.setdefault(key, json.loads(json.dumps(value)))
    return board


def load_board() -> dict:
    """The saved board, where every task has a code. A save stores codes that were missing."""
    board = read_board()
    ensure_codes(board)
    return board


CODE_PATTERN = re.compile(r"([A-Z]?)(\d+)$")


def code_prefix(repo: str | None) -> str:
    """The first letter of the task's repo, in capitals. Empty for no repo or several ("a, b")."""
    repos = [r.strip() for r in re.split(r"[,;]", repo or "") if r.strip()]
    if len(repos) != 1:
        return ""
    letter = re.search(r"[A-Za-z]", repos[0])
    return letter.group(0).upper() if letter else ""


def assign_code(board: dict, task: dict) -> None:
    """Give the task the next code of its prefix: B10, then B11. A task without one repo gets a number only."""
    prefix = code_prefix(task.get("repo"))
    used = [int(m.group(2)) for t in board["tasks"]
            if (m := CODE_PATTERN.match(t.get("code") or "")) and m.group(1) == prefix]
    number = max([board["codeCounters"].get(prefix, 0), *used]) + 1
    board["codeCounters"][prefix] = number
    task["code"] = f"{prefix}{number}"


def ensure_codes(board: dict) -> bool:
    """Give a code to every task that has none, oldest first. True when one was given."""
    missing = sorted((t for t in board["tasks"] if not t.get("code")), key=lambda t: (t.get("createdAt") or "", t["id"]))
    for task in missing:
        assign_code(board, task)
    return bool(missing)


def save_board(board: dict) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    if DATA_FILE.exists():
        shutil.copy2(DATA_FILE, DATA_DIR / "board.backup.json")
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(board, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, DATA_FILE)


def append_jsonl(name: str, entries: list) -> None:
    """Append one JSON line per entry to data/<name>.

    Call it after the board is saved. A failure here is printed and ignored, so it never
    loses or blocks a board save.
    """
    if not entries:
        return
    try:
        lines = "".join(json.dumps(entry, ensure_ascii=False) + chr(10) for entry in entries)
        DATA_DIR.mkdir(exist_ok=True)
        with open(DATA_DIR / name, "a", encoding="utf-8") as f:
            f.write(lines)
    except Exception as e:  # noqa: BLE001 - history is best effort
        print(f"{name} write failed: {e}", file=sys.stderr)


def record_history(moves: list) -> None:
    """Append status changes (taskId, from, to) to data/status-history.jsonl."""
    at = now_iso()
    append_jsonl(HISTORY_NAME, [{"at": at, "taskId": task_id, "from": old, "to": new} for task_id, old, new in moves])


def dependency_change(task_id: str, old: list, new: list, reason: str) -> dict | None:
    """One line for data/dependency-history.jsonl, or None when the blockers did not change.

    `reason` is "create", "edit" or "blocker deleted". `blockedBy` is the full list after the change.
    """
    added = [i for i in new if i not in old]
    removed = [i for i in old if i not in new]
    if not added and not removed:
        return None
    return {"at": now_iso(), "taskId": task_id, "added": added, "removed": removed, "blockedBy": list(new), "reason": reason}


def record_dependency_history(changes: list) -> None:
    """Append changes to a task's blockers to data/dependency-history.jsonl."""
    append_jsonl(DEPENDENCY_HISTORY_NAME, [c for c in changes if c])


def read_jsonl(name: str) -> list:
    path = DATA_DIR / name
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def check_blockers(board: dict, task_id: str | None, blockers: list) -> None:
    """Raise ValueError for an unknown blocker, the task itself, or a loop (A blocks B and B blocks A)."""
    by_id = {t["id"]: t for t in board["tasks"]}
    unknown = [i for i in blockers if i not in by_id]
    if unknown:
        raise ValueError(f"blockedBy has unknown task IDs: {', '.join(unknown)}")
    if task_id is None:
        return  # a new task: nothing can depend on it yet
    if task_id in blockers:
        raise ValueError("a task cannot block itself")
    # A loop exists when a blocker depends, directly or not, on this task.
    seen: set = set()
    stack = list(blockers)
    while stack:
        current = stack.pop()
        if current == task_id:
            raise ValueError("blockedBy would make a loop: a blocker already depends on this task")
        if current in seen:
            continue
        seen.add(current)
        stack.extend(by_id.get(current, {}).get("blockedBy") or [])


def is_blocked(board: dict, task: dict) -> bool:
    """True while one or more of the task's blockers is not Done, archived or canceled."""
    status = {t["id"]: t["status"] for t in board["tasks"]}
    return any(i in status and status[i] not in FINISHED_STATUSES for i in task.get("blockedBy") or [])


def archive_old_done(board: dict, moves: list | None = None) -> bool:
    """Move tasks that have been Done for a week into the archive.

    If `moves` is a list, each change is added to it as (taskId, from, to).
    """
    changed = False
    cutoff = dt.datetime.now(dt.timezone.utc) - ARCHIVE_AFTER
    for task in board["tasks"]:
        if task["status"] == "done" and task.get("doneAt"):
            if dt.datetime.fromisoformat(task["doneAt"]) <= cutoff:
                task["status"] = "archived"
                task["archivedAt"] = now_iso()
                if moves is not None:
                    moves.append((task["id"], "done", "archived"))
                changed = True
    return changed


def remember_tags(board: dict, task: dict) -> None:
    """Add any new project, repo or work type used by a task to the tag lists."""
    for kind, values in (("projects", [task.get("project")]), ("repos", [task.get("repo")]),
                         ("workTypes", task.get("workTypes") or [])):
        for value in values:
            if value and value not in board[kind]:
                board[kind].append(value)


def next_order(board: dict, status: str) -> float:
    """The order that puts a task last. The Done column also shows canceled tasks, so these two share one order."""
    shared = DONE_COLUMN if status in DONE_COLUMN else (status,)
    orders = [t.get("order", 0) for t in board["tasks"] if t["status"] in shared]
    return (max(orders) + 1) if orders else 1


def apply_status(task: dict, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    if status == task.get("status"):
        return
    task["status"] = status
    task["doneAt"] = now_iso() if status == "done" else None
    if status != "archived":
        task.pop("archivedAt", None)
    if status == "canceled":
        task["canceledAt"] = now_iso()
    else:
        task.pop("canceledAt", None)


def finish_merged_tasks() -> list:
    """Move each task in Reviewing to Done once GitHub has its change in the main branch.

    Returns one message per link that could not be checked. GitHub is asked without the lock,
    so a task that changed in the meantime keeps its change.
    """
    with lock:
        board = load_board()
    waiting = {t["id"]: t["prLink"] for t in board["tasks"] if t["status"] == "review" and t.get("prLink")}
    if not waiting:
        return []
    import merges  # imported here so a broken metrics.py cannot stop the board
    merged, errors = {}, []
    for task_id, link in waiting.items():
        try:
            if merges.is_merged(link):
                merged[task_id] = link
        except Exception as e:  # noqa: BLE001 - the next check tries again
            errors.append(f"{link}: {e}")
    if merged:
        with lock:
            board = load_board()
            moves = []
            for task in board["tasks"]:
                if task["status"] == "review" and task["id"] in merged and task.get("prLink") == merged[task["id"]]:
                    order = next_order(board, "done")
                    apply_status(task, "done")
                    task["order"] = order
                    task["updatedAt"] = now_iso()
                    moves.append((task["id"], "review", "done"))
            if moves:
                save_board(board)
                record_history(moves)
    return errors


def watch_merges(stop: threading.Event) -> None:
    """Run finish_merged_tasks every minute until `stop` is set. The same problem is printed once."""
    told = ""
    while not stop.is_set():
        try:
            problem = "; ".join(finish_merged_tasks())
        except Exception as e:  # noqa: BLE001 - the board must keep working
            problem = str(e)
        if problem and problem != told:
            print(f"Merged tasks were not checked: {problem}", file=sys.stderr)
        told = problem
        stop.wait(MERGE_CHECK_SECONDS)


def clean_task_input(data: dict) -> dict:
    out = {k: data[k] for k in TASK_FIELDS if k in data}
    for key in TEXT_FIELDS:
        if key in out:
            out[key] = str(out[key] or "").strip()
    if "status" in out:
        status = str(out["status"] or "").strip().lower()
        out["status"] = STATUS_ALIASES.get(status, status)
    if "size" in out:
        size = out["size"].lower()
        size = SIZE_ALIASES.get(size, size)
        if size and size not in SIZES:
            raise ValueError(f"size must be one of {SIZES}, or empty")
        out["size"] = size
    if "reviewedBy" in out:
        reviewer = out["reviewedBy"].lower()
        reviewer = REVIEWER_ALIASES.get(reviewer, reviewer)
        if reviewer and reviewer not in REVIEWERS:
            raise ValueError(f"reviewedBy must be one of {REVIEWERS}, or empty")
        out["reviewedBy"] = reviewer
    if "doneBy" in out:
        doer = out["doneBy"].lower()
        doer = DOER_ALIASES.get(doer, doer)
        if doer not in DOERS:
            raise ValueError(f"doneBy must be one of {DOERS}")
        out["doneBy"] = doer
    if "workTypes" in out:
        out["workTypes"] = sorted({str(w).strip() for w in out["workTypes"] or [] if str(w).strip()})
    if "blockedBy" in out:
        value = out["blockedBy"] or []
        if isinstance(value, str):  # also accept "id1, id2"
            value = re.split(r"[\s,]+", value)
        if not isinstance(value, list):
            raise ValueError("blockedBy must be a list of task IDs")
        ids: list = []
        for item in value:
            item = str(item or "").strip()
            if item and item not in ids:
                ids.append(item)
        out["blockedBy"] = ids
    return out


def to_checklist(text: str) -> str:
    """Turn each line into a "- [ ] ..." item. Ticked items, indented lines and empty lines stay."""
    lines = []
    for line in text.splitlines():
        if not line.strip() or line[0].isspace() or re.match(r"[-*] \[[ xX]\] ", line):
            lines.append(line)
        else:
            lines.append("- [ ] " + re.sub(r"^([-*\u2022]|\d+[.)])\s+", "", line))
    return "\n".join(lines)


def apply_size_rules(task: dict, before: dict, reviewer_sent: bool) -> None:
    """Set the reviewer that goes with the size, and make the success criteria a checklist.

    A new size leaves the reviewer alone when the request sent one, or when it differs from the old
    size's default: both are decisions (by an agent or the user). A task without a size has
    no default, so only a robot that its earlier size left there is replaced. Text that did not
    change is left alone too.
    """
    size, old_size = task.get("size", ""), before.get("size", "")
    reviewer = task.get("reviewedBy", "")
    is_default = reviewer == DEFAULT_REVIEWER.get(old_size, "robot")
    if size and (not reviewer or (size != old_size and not reviewer_sent and is_default)):
        task["reviewedBy"] = DEFAULT_REVIEWER[size]
    criteria_changed = task.get("successCriteria", "") != before.get("successCriteria", "")
    if size in CHECKLIST_SIZES and (criteria_changed or size != old_size):
        task["successCriteria"] = to_checklist(task.get("successCriteria", ""))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, fmt, *args):  # keep the console quiet except for errors
        if not str(args[1] if len(args) > 1 else "").startswith(("2", "3")):
            super().log_message(fmt, *args)

    # ---- request check -------------------------------------------------
    def parse_request(self):
        """Refuse a request from another website before any route runs, so a new route is covered too."""
        if not super().parse_request():
            return False
        refusal = self.refusal()
        if not refusal:
            return True
        # Read a small body first: closing with unread data can lose the answer.
        length = self.headers.get("Content-Length") or ""
        if length.isdigit():
            self.rfile.read(min(int(length), 65536))
        status, error = refusal
        self.send_json({"error": error}, status)
        return False

    def refusal(self):
        """Return (status, error) for a request that must not run, else None."""
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").lower()
        # A foreign name that points at this computer (DNS rebinding) still sends its own Host.
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return HTTPStatus.FORBIDDEN, "unknown Host refused"
        if self.command in ("GET", "HEAD"):
            return None
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc.lower() != host:
            return HTTPStatus.FORBIDDEN, "cross-origin request refused"
        # A page can send other types to any site without asking the browser first.
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if self.command in ("POST", "PATCH") and content_type != "application/json":
            return HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json"
        return None

    # ---- helpers -------------------------------------------------------
    def send_json(self, payload, status=HTTPStatus.OK):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def with_link(self, task: dict, board: dict) -> dict:
        """The task plus computed values (not stored): a link that opens it on the board, and
        whether a blocker is still open."""
        host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_address[1]}"
        return {"blockedBy": [], "doneBy": "agent", **task, "link": f"http://{host}/#task/{task['id']}", "blocked": is_blocked(board, task)}

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def api_parts(self):
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            return None
        return [unquote(p) for p in path[5:].split("/") if p]

    def end_headers(self):
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    # ---- routes --------------------------------------------------------
    def do_GET(self):
        parts = self.api_parts()
        if parts is None:
            return super().do_GET()
        if parts == ["board"]:
            with lock:
                board = read_board()
                coded = ensure_codes(board)
                moves: list = []
                if archive_old_done(board, moves) or coded:
                    save_board(board)
                    record_history(moves)
            shared = {key: SETTINGS[key] for key in ("repoColors", "reviewerBySize")}
            return self.send_json({**board, "tasks": [self.with_link(t, board) for t in board["tasks"]], "settings": shared})
        if len(parts) == 2 and parts[0] == "tasks":
            with lock:
                board = load_board()
            task = next((t for t in board["tasks"] if t["id"] == parts[1]), None)
            if task:
                return self.send_json(self.with_link(task, board))
            return self.send_json({"error": "task not found"}, HTTPStatus.NOT_FOUND)
        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "history":
            # The status moves and the blocker changes of one task, oldest first.
            with lock:
                board = load_board()
                if not any(t["id"] == parts[1] for t in board["tasks"]):
                    return self.send_json({"error": "task not found"}, HTTPStatus.NOT_FOUND)
                status = [e for e in read_jsonl(HISTORY_NAME) if e.get("taskId") == parts[1]]
                dependencies = [e for e in read_jsonl(DEPENDENCY_HISTORY_NAME) if e.get("taskId") == parts[1]]
            return self.send_json({"taskId": parts[1], "status": status, "dependencies": dependencies})
        if parts == ["metrics"]:
            return self.send_metrics()
        self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def send_metrics(self):
        """GET /api/metrics. The board lock is held only to read the board, not to build metrics."""
        try:
            with lock:
                board = load_board()
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            import metrics  # imported here so a missing or broken metrics.py cannot stop the board
            force = parse_qs(urlparse(self.path).query).get("force", [""])[0].lower() in ("1", "true", "yes")
            payload = metrics.build_metrics(board, DATA_DIR, force=force)
        except Exception as e:  # noqa: BLE001 - the board must keep working
            return self.send_json({"error": f"metrics unavailable: {e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
        self.send_json(payload)

    def post_event(self):
        """POST /api/events."""
        try:
            data = self.read_json()
            if not isinstance(data, dict):
                raise ValueError("event must be a JSON object")
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            import metrics
            event = metrics.append_event(DATA_DIR, data)
        except (ValueError, json.JSONDecodeError) as e:
            return self.send_json({"error": str(e)}, HTTPStatus.BAD_REQUEST)
        except Exception as e:  # noqa: BLE001
            return self.send_json({"error": f"events unavailable: {e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
        self.send_json(event, HTTPStatus.CREATED)

    def do_POST(self):
        parts = self.api_parts()
        if parts == ["events"]:
            return self.post_event()
        try:
            data = self.read_json()
            with lock:
                board = load_board()
                if parts == ["tasks"]:
                    fields = clean_task_input(data)
                    if not fields.get("title"):
                        return self.send_json({"error": "title is required"}, HTTPStatus.BAD_REQUEST)
                    status = fields.pop("status", "backlog")
                    check_blockers(board, None, fields.get("blockedBy", []))
                    task = {
                        "id": uuid.uuid4().hex[:10], "title": "", "description": "", "successCriteria": "",
                        "tests": "", "prLink": "", "project": "", "repo": "", "workTypes": [], "size": "", "reviewedBy": "", "doneBy": "agent", "status": "backlog",
                        "blockedBy": [], "createdAt": now_iso(), "updatedAt": now_iso(), "doneAt": None,
                    }
                    task.update(fields)
                    assign_code(board, task)
                    apply_size_rules(task, {}, bool(fields.get("reviewedBy")))
                    apply_status(task, status)
                    task.setdefault("order", next_order(board, task["status"]))
                    if "order" not in fields:
                        task["order"] = next_order(board, task["status"])
                    board["tasks"].append(task)
                    remember_tags(board, task)
                    save_board(board)
                    record_history([(task["id"], None, task["status"])])
                    record_dependency_history([dependency_change(task["id"], [], task["blockedBy"], "create")])
                    return self.send_json(self.with_link(task, board), HTTPStatus.CREATED)
                if len(parts) == 2 and parts[0] in LIST_KINDS:
                    name = str(data.get("name", "")).strip()
                    if name and name not in board[parts[0]]:
                        board[parts[0]].append(name)
                        save_board(board)
                    return self.send_json(board[parts[0]])
        except (ValueError, json.JSONDecodeError) as e:
            return self.send_json({"error": str(e)}, HTTPStatus.BAD_REQUEST)
        self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_PATCH(self):
        parts = self.api_parts()
        if not parts or len(parts) != 2 or parts[0] != "tasks":
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        try:
            data = self.read_json()
            with lock:
                board = load_board()
                task = next((t for t in board["tasks"] if t["id"] == parts[1]), None)
                if not task:
                    return self.send_json({"error": "task not found"}, HTTPStatus.NOT_FOUND)
                old_status = task["status"]
                fields = clean_task_input(data)
                status = fields.pop("status", None)
                if "title" in fields and not fields["title"]:
                    return self.send_json({"error": "title is required"}, HTTPStatus.BAD_REQUEST)
                old_blockers = list(task.get("blockedBy") or [])
                if "blockedBy" in fields:
                    check_blockers(board, task["id"], fields["blockedBy"])
                before = dict(task)
                task.update(fields)
                if code_prefix(task.get("repo")) != code_prefix(before.get("repo")):
                    assign_code(board, task)  # a new repo letter means the next code of that letter
                apply_size_rules(task, before, bool(fields.get("reviewedBy")))
                if status:
                    moving = status != task["status"]
                    apply_status(task, status)
                    if moving and "order" not in fields:
                        task["order"] = next_order(board, status)
                task["updatedAt"] = now_iso()
                remember_tags(board, task)
                save_board(board)
                if task["status"] != old_status:
                    record_history([(task["id"], old_status, task["status"])])
                if "blockedBy" in fields:
                    record_dependency_history([dependency_change(task["id"], old_blockers, task["blockedBy"], "edit")])
                return self.send_json(self.with_link(task, board))
        except (ValueError, json.JSONDecodeError) as e:
            return self.send_json({"error": str(e)}, HTTPStatus.BAD_REQUEST)

    def do_DELETE(self):
        parts = self.api_parts()
        with lock:
            board = load_board()
            if parts and len(parts) == 2 and parts[0] == "tasks":
                before = len(board["tasks"])
                board["tasks"] = [t for t in board["tasks"] if t["id"] != parts[1]]
                if len(board["tasks"]) == before:
                    return self.send_json({"error": "task not found"}, HTTPStatus.NOT_FOUND)
                # The deleted task no longer blocks anything.
                changes = []
                for other in board["tasks"]:
                    old = other.get("blockedBy") or []
                    if parts[1] in old:
                        other["blockedBy"] = [i for i in old if i != parts[1]]
                        other["updatedAt"] = now_iso()
                        changes.append(dependency_change(other["id"], old, other["blockedBy"], "blocker deleted"))
                save_board(board)
                record_dependency_history(changes)
                return self.send_json({"deleted": parts[1]})
            if parts and len(parts) == 2 and parts[0] in LIST_KINDS:
                board[parts[0]] = [v for v in board[parts[0]] if v != parts[1]]
                save_board(board)
                return self.send_json(board[parts[0]])
        self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)


def main() -> None:
    parser = argparse.ArgumentParser(description="Highground Manager local server")
    parser.add_argument("--port", type=int, default=int(os.environ.get("HIGHGROUND_PORT", 8765)))
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Highground Manager running at http://127.0.0.1:{args.port}  (Ctrl+C to stop)")
    threading.Thread(target=watch_merges, args=(threading.Event(),), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
