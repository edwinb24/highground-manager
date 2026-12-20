"""Your own settings, read once at start from data/settings.json (or the file in HIGHGROUND_SETTINGS).

Every key is optional, and Git ignores the file. README.md, "Settings", describes the keys.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

DEFAULTS = {
    "owner": "",
    "repos": [],
    "repoColors": {},
    "modelAccount": "",
    "mainBranch": "main",
    "releaseBranch": "",
    "checksWorkflow": "",
    "reviewerBySize": {"tiny": "human", "small": "human", "medium": "human", "large": "human"},
    "checklistSizes": ["small", "medium", "large"],
    "recordedFrom": {},
    "reviewsDir": "",
}


def load(path: Path | None = None) -> dict:
    """The defaults plus the user's values. A bad file or value gives a warning and the default:
    the board must keep working."""
    path = Path(path or os.environ.get("HIGHGROUND_SETTINGS") or Path(__file__).resolve().parent / "data" / "settings.json")
    out = json.loads(json.dumps(DEFAULTS))
    if not path.exists():
        return out
    try:
        given = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(given, dict):
            raise ValueError("it must hold one JSON object")
    except (OSError, ValueError) as err:
        warn(f"{path} was not used: {err}")
        return out
    for key, value in given.items():
        if key not in DEFAULTS:
            warn(f"unknown key {key!r} in {path}")
        elif type(value) is not type(DEFAULTS[key]):
            warn(f"{key!r} in {path} must be a {type(DEFAULTS[key]).__name__}")
        elif key == "recordedFrom":
            out[key] = {kind: day for kind, day in value.items() if is_date(day)}
            if len(out[key]) < len(value):
                warn(f"{key!r} in {path} needs dates such as 2026-01-31")
        elif key == "reviewerBySize":
            out[key].update({s: r for s, r in value.items() if s in out[key] and r in ("human", "robot")})
        else:
            out[key] = value
    return out


def is_date(text) -> bool:
    try:
        return bool(dt.date.fromisoformat(text))
    except (TypeError, ValueError):
        return False


def warn(text: str) -> None:
    if sys.stderr:  # pythonw has none
        print(f"Highground settings: {text}", file=sys.stderr)
