"""Settings for the tests. Import this before server, metrics or collect, so that no test reads your own settings."""
import json
import os
import tempfile

REPOS = ["shop-website", "weather-app", "blog_front_end", "event-theme"]
SETTINGS = {
    "owner": "octo",
    "repos": REPOS,
    "repoColors": {"shop-website": "#2874c4"},
    "modelAccount": "octo-agent",
    "releaseBranch": "prod",
    "checksWorkflow": "Pull request checks",
    "reviewerBySize": {"tiny": "robot", "small": "robot"},
}

_folder = tempfile.TemporaryDirectory()  # deleted when Python ends
os.environ["HIGHGROUND_SETTINGS"] = os.path.join(_folder.name, "settings.json")
with open(os.environ["HIGHGROUND_SETTINGS"], "w", encoding="utf-8") as handle:
    json.dump(SETTINGS, handle)
