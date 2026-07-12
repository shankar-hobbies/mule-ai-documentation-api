import logging
import re
from pathlib import PurePosixPath

from services.github_client import GitHubClient

logger = logging.getLogger(__name__)

ROOT_RAML_PATH = "src/main/resources/api/api.raml"
_INCLUDE_RE = re.compile(r"!include\s+(\S+)")


class RAMLResolver:
    def __init__(self, github_client: GitHubClient, repo: str, branch: str):
        self._client = github_client
        self._repo = repo
        self._branch = branch

    def fetch_all(self, root_path: str = ROOT_RAML_PATH) -> dict[str, str]:
        files: dict[str, str] = {}
        self._fetch_recursive(root_path, files)
        return files

    def _fetch_recursive(self, path: str, files: dict[str, str]) -> None:
        if path in files:
            return

        content = self._client.fetch_file(self._repo, self._branch, path)
        if content is None:
            return

        files[path] = content

        base_dir = str(PurePosixPath(path).parent)
        for include_path in _INCLUDE_RE.findall(content):
            resolved = self._resolve_path(base_dir, include_path)
            if self._client.should_skip(resolved):
                logger.debug("Skipping include: %s", resolved)
                continue
            self._fetch_recursive(resolved, files)

    def _resolve_path(self, base_dir: str, include_path: str) -> str:
        if base_dir in (".", ""):
            return include_path
        return str(PurePosixPath(base_dir) / include_path)

    def inline(self, content: str, base_dir: str, files: dict[str, str]) -> str:
        def replace_include(match: re.Match) -> str:
            include_path = match.group(1)
            resolved = self._resolve_path(base_dir, include_path)

            if resolved not in files:
                logger.warning("Include not available for inlining: %s", resolved)
                return match.group(0)

            included_content = files[resolved]
            included_base = str(PurePosixPath(resolved).parent)
            return self.inline(included_content, included_base, files)

        return _INCLUDE_RE.sub(replace_include, content)

    def get_resolved_raml(self, files: dict[str, str], root_path: str = ROOT_RAML_PATH) -> str:
        root_content = files.get(root_path, "")
        root_base = str(PurePosixPath(root_path).parent)
        return self.inline(root_content, root_base, files)
