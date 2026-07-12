import logging
import os
from pathlib import PurePosixPath

import httpx

from app.agents.code_reader_agent import SKIP_PATHS, SKIP_FILES, SKIP_BINARY_EXT
from app.models.webhook_state import WebhookState

logger = logging.getLogger(__name__)

_MULE_RELEVANT_PREFIXES = ("src/main/mule/", "src/main/resources/")
_RAML_PREFIX = "src/main/resources/api/"


def has_raml_changes(diffs: list[dict]) -> bool:
    return any(d["filename"].startswith(_RAML_PREFIX) for d in diffs)


def _should_skip_diff(filename: str) -> bool:
    if any(filename.startswith(p) for p in SKIP_PATHS):
        return True
    if filename in SKIP_FILES:
        return True
    if PurePosixPath(filename).suffix.lower() in SKIP_BINARY_EXT:
        return True
    return False


async def get_commit_diffs(state: WebhookState) -> dict:
    app_name = state["app_name"]
    branch = state["branch"]
    commit_sha = state["commit_sha"]
    owner = os.environ["GITHUB_OWNER"]
    token = os.environ["GITHUB_TOKEN"]

    logger.info("[%s/%s] diff_fetcher: fetching commit %s", app_name, branch, commit_sha[:8])

    url = f"https://api.github.com/repos/{owner}/{app_name}/commits/{commit_sha}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        msg = f"Failed to fetch commit {commit_sha[:8]}: {exc}"
        logger.warning("[%s/%s] %s", app_name, branch, msg)
        return {"diffs": [], "errors": [msg]}

    diffs: list[dict] = []
    for f in data.get("files", []):
        filename = f.get("filename", "")
        if not any(filename.startswith(p) for p in _MULE_RELEVANT_PREFIXES):
            continue
        if _should_skip_diff(filename):
            logger.info("[%s/%s] Skipping file: %s", app_name, branch, filename)
            continue
        diffs.append({
            "filename": filename,
            "status": f.get("status", ""),
            "patch": f.get("patch", ""),
        })

    logger.info("[%s/%s] diff_fetcher: %d relevant change(s)", app_name, branch, len(diffs))
    return {"diffs": diffs}
