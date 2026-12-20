"""Settings for the tests. Import this before server, metrics or collect, so that no test reads your own settings."""
import json
import os
import tempfile

REPOS = ["shop-website", "weather-app", "blog_front_end", "event-theme"]
SETTINGS = {
    "owner": "octo",
    "repos": REPOS,
    "repoColors": {"shop-website": "#2874c4"},
    "accountNames": {"octo": "You", "octo-agent": "Claude"},
    "modelAccount": "octo-agent",
    "releaseBranch": "prod",
    "releaseBranchSince": "2026-11-28",
    "checksWorkflow": "Pull request checks",
    "sensitivePaths": [".github/*", ".claude/settings*", "Dockerfile", "*/Dockerfile", "cms/*.php"],
    "reviewerBySize": {"tiny": "robot", "small": "robot"},
    "mergeRulesSince": "2026-12-02",
    "humanReviewSince": "2026-12-03T13:00:00+00:00",
}

_folder = tempfile.TemporaryDirectory()  # deleted when Python ends
os.environ["HIGHGROUND_SETTINGS"] = os.path.join(_folder.name, "settings.json")
with open(os.environ["HIGHGROUND_SETTINGS"], "w", encoding="utf-8") as handle:
    json.dump(SETTINGS, handle)
