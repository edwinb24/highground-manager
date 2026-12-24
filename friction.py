"""Where Claude lost time in a session: interruptions, failed and denied tool calls, and expensive steps.

Code only, no model. collect.py runs it every hour, and the weekly retro.py uses the result to pick the
sessions that /retro reads.
"""
import json
import os
import re
from pathlib import Path

FRICTION_NAME = "friction.json"
KEEP_DAYS = 60
LARGE_RESULT = 25_000  # characters: about the largest 2% of all tool results
MANY_READS = 4
MAX_ITEMS = 40  # of each kind in one session
INTERRUPT = "[Request interrupted by user"
STOPPED = re.compile(r"\[Request interrupted by user[^\]]*\]|user doesn't want to proceed", re.I)
DENIED = re.compile(r"^Permission (to use|for this)|blocked by a deny rule|a deny rule \(|denied by|requires approval|This is not a judgement against", re.I)


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def one_line(text, limit):
    text = " ".join(text.split())
    return text if len(text) <= limit else f"{text[:limit - 1]}…"


def error_text(text):
    """The part of an error that says what went wrong: a shell command prints it last."""
    match = re.match(r"(Exit code \d+)\s*(.*)", text, re.S)
    if not match:
        return one_line(text, 200)
    lines = [line for line in match[2].splitlines() if line.strip()]
    return one_line(f"{match[1]}: {lines[-1]}" if lines else match[1], 200)


def subject(call):
    """What a tool call was about: its file, command or search."""
    given = call.get("input") if isinstance(call.get("input"), dict) else {}
    return str(next((given[key] for key in ("file_path", "command", "url", "query", "pattern") if given.get(key)), ""))


def session_friction(path, redact):
    """The friction of one session file. `line` is the line in the file, where the full text is."""
    found = {"title": "", "last": "", "interruptions": [], "failed": [], "denied": [], "large": [], "reread": []}
    calls, reads, waiting = {}, {}, None
    with Path(path).open(encoding="utf-8", errors="replace") as handle:
        for number, raw in enumerate(handle, 1):
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("type") == "ai-title":
                found["title"] = one_line(redact(str(row.get("aiTitle") or "")), 120) or found["title"]
            message, at = row.get("message"), row.get("timestamp")
            if row.get("type") not in ("user", "assistant") or row.get("isMeta") or not at or not isinstance(message, dict):
                continue
            found["last"] = max(found["last"], at)
            content = message.get("content")
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            for block in blocks:
                if block.get("type") == "tool_use":
                    calls[block.get("id")] = block
                    if block.get("name") == "Read" and subject(block):
                        file = reads.setdefault(subject(block), {"file": redact(subject(block)), "times": 0})
                        file.update(times=file["times"] + 1, at=at, line=number)
                elif block.get("type") == "tool_result":
                    call = calls.get(block.get("tool_use_id"), {})
                    text = text_of(block.get("content"))
                    item = {"at": at, "line": number, "tool": call.get("name", "unknown"), "subject": one_line(redact(subject(call)), 160)}
                    if block.get("is_error"):
                        if STOPPED.search(text):  # the user stopped it: the interruption below counts it
                            continue
                        found["denied" if DENIED.search(text) else "failed"].append({**item, "error": error_text(redact(text))})
                    elif len(text) >= LARGE_RESULT:
                        found["large"].append({**item, "characters": len(text)})
            typed = text_of(content).strip() if row["type"] == "user" else ""
            if typed.startswith(INTERRUPT):
                waiting = {"at": at, "line": number, "next": ""}
                found["interruptions"].append(waiting)
                typed = typed.partition("]")[2].strip()
            if typed and waiting:
                waiting["next"], waiting = one_line(redact(typed), 300), None
    found["reread"] = [file for file in reads.values() if file["times"] >= MANY_READS]
    for kind in ("interruptions", "failed", "denied", "large", "reread"):
        found[kind] = found[kind][-MAX_ITEMS:]
    return found


def load(data_dir):
    try:
        saved = json.loads((Path(data_dir) / FRICTION_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def save(data_dir, sessions):
    path = Path(data_dir) / FRICTION_NAME
    temp = path.with_suffix(f".{os.getpid()}.tmp")  # collect.py and retro.py can save at the same time
    temp.write_text(json.dumps(sessions), encoding="utf-8")  # ASCII: a log can hold half of an emoji, which UTF-8 refuses
    os.replace(temp, path)


def update(logs, data_dir, now, redact):
    """Read the sessions that changed since the last run. Returns how many were read."""
    sessions, oldest, read = load(data_dir), now - KEEP_DAYS * 86400, 0
    for path in Path(logs).glob("*/*.jsonl"):
        changed = path.stat().st_mtime
        if changed < oldest or sessions.get(path.stem, {}).get("changed") == changed:
            continue
        sessions[path.stem] = {"path": str(path), "changed": changed, **session_friction(path, redact)}
        read += 1
    save(data_dir, {key: value for key, value in sessions.items() if value["changed"] >= oldest})
    return read


def since(session, start):
    """The same record with only the items from `start` (ISO time in UTC) on."""
    return {key: [item for item in value if item["at"] >= start] if isinstance(value, list) else value for key, value in session.items()}


def score(session):
    """How much a retrospective can learn from the session. An interruption says most: the user had to stop Claude."""
    return 3 * len(session["interruptions"]) + sum(len(session[kind]) for kind in ("failed", "denied", "large", "reread"))


def worst(data_dir, start, limit):
    """The sessions with the most friction from `start` on, worst first."""
    recent = [since(session, start) for session in load(data_dir).values() if session["last"] >= start]
    return sorted((s for s in recent if score(s)), key=score, reverse=True)[:limit]
