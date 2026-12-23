"""Asks GitHub whether the change of a task is merged into the main branch.

server.py uses it to move a task from Reviewing to Done.
"""
from __future__ import annotations

import json
import re

import metrics

LINK = re.compile(r"https?://github\.com/([\w-][\w.-]*/[\w.-]+)/(?:pull/(\d+)|commit/([0-9a-f]{7,40}))(?:[/?#].*)?", re.I)


def is_merged(link: str) -> bool:
    """True when the pull request or commit of a PR link is in the main branch. Raises RuntimeError when gh fails."""
    match = LINK.fullmatch((link or "").strip())
    if not match:
        return False
    repo, number, commit = match.groups()
    if number:
        found = json.loads(metrics.run_gh(["pr", "view", number, "-R", repo, "--json", "state,baseRefName"]))
        return found["state"] == "MERGED" and found["baseRefName"] == metrics.MAIN
    try:
        status = metrics.run_gh(["api", f"repos/{repo}/compare/{metrics.MAIN}...{commit}", "--jq", ".status"])
    except RuntimeError as err:
        if "HTTP 404" in str(err):  # the commit is not on GitHub yet
            return False
        raise
    return status.strip() in ("behind", "identical")  # main has the commit, and maybe more
