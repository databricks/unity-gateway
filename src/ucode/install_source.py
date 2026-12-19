"""Read the source of an installed Unity Gateway distribution (PEP 610)."""

from __future__ import annotations

import json
import re
from importlib import metadata

GIT_URL = "https://github.com/databricks/unity-gateway"
DIST_NAME = "unity-gateway"
FULL_COMMIT = re.compile(r"[0-9a-f]{40}")
OFFICIAL_REMOTE = re.compile(
    r"(?i)(?:https?://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"databricks/unity-gateway(?:\.git)?/?"
)


def direct_url(dist: metadata.Distribution) -> dict | None:
    try:
        data = json.loads(dist.read_text("direct_url.json") or "null")
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def official_git_commit(direct: dict) -> str | None:
    """Only trust the resolved commit, never a requested branch or an installer-supplied remote."""
    vcs = direct.get("vcs_info")
    if not isinstance(vcs, dict) or vcs.get("vcs") != "git":
        return None
    url, commit = direct.get("url"), vcs.get("commit_id")
    if not isinstance(url, str) or not OFFICIAL_REMOTE.fullmatch(url):
        return None
    return commit if isinstance(commit, str) and FULL_COMMIT.fullmatch(commit) else None
