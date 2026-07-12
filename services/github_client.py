import logging
import os
from pathlib import PurePosixPath

import httpx

logger = logging.getLogger(__name__)

# Extensions irrelevant to RAML resolution, plus everything the deployer marked
# as never-read via MULE_SKIP_EXTENSIONS (defaults include .ppk/.pem private keys).
_RAML_IRRELEVANT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".jar", ".zip", ".class", ".xml", ".yaml", ".dwl"}
_DEFAULT_SKIP_EXTENSIONS = ".ppk,.pem,.png,.jpg,.jpeg,.jar,.zip,.class"
SKIP_EXTENSIONS = _RAML_IRRELEVANT_EXTENSIONS | {
    e.strip().lower()
    for e in os.environ.get("MULE_SKIP_EXTENSIONS", _DEFAULT_SKIP_EXTENSIONS).split(",")
    if e.strip()
}
_SKIP_PATHS = [p.strip() for p in os.environ.get("MULE_SKIP_PATHS", "src/main/resources/env/").split(",") if p.strip()]
_SKIP_FILES = {f.strip() for f in os.environ.get("MULE_SKIP_FILES", "").split(",") if f.strip()}


class GitHubClient:
    def __init__(self, owner: str, token: str):
        self._owner = owner
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3.raw",
        }

    def should_skip(self, path: str) -> bool:
        normalized = path.lstrip("/")
        if any(normalized.startswith(p) for p in _SKIP_PATHS):
            return True
        if normalized in _SKIP_FILES:
            return True
        return PurePosixPath(path).suffix.lower() in SKIP_EXTENSIONS

    def fetch_file(self, repo: str, branch: str, path: str) -> str | None:
        if self.should_skip(path):
            logger.debug("Skipping file: %s", path)
            return None

        url = f"https://api.github.com/repos/{self._owner}/{repo}/contents/{path}"
        params = {"ref": branch}

        try:
            response = httpx.get(url, headers=self._headers, params=params, timeout=30)
            if response.status_code == 404:
                logger.warning("File not found on GitHub: %s (repo=%s, branch=%s)", path, repo, branch)
                return None
            response.raise_for_status()
            return response.text
        except httpx.HTTPStatusError as exc:
            logger.warning("HTTP error fetching %s: %s", path, exc)
            return None
        except httpx.RequestError as exc:
            logger.warning("Request error fetching %s: %s", path, exc)
            return None
