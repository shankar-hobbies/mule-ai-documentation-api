"""Input validation for user- and webhook-supplied identifiers.

``app_name``, ``branch`` and ``asset_name`` end up in filesystem paths
(``docs/generated/...``) and in GitHub / Anypoint API URLs, so they are
restricted to conservative character sets to rule out path traversal and
URL injection.
"""

import re
from pathlib import Path

from fastapi import HTTPException

# GitHub repo names and Exchange asset IDs: letters, digits, '.', '_', '-'
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# Git branches may contain '/' (e.g. feature/x) but never '..' segments
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

OUTPUT_DIR = Path("docs/generated")


def is_valid_name(value: str) -> bool:
    return bool(_NAME_RE.fullmatch(value)) and value.strip(".") != ""


def is_valid_branch(value: str) -> bool:
    if not _BRANCH_RE.fullmatch(value):
        return False
    if value.startswith("/") or value.endswith("/"):
        return False
    return all(segment and segment.strip(".") != "" for segment in value.split("/"))


def is_valid_commit_sha(value: str) -> bool:
    return bool(_COMMIT_SHA_RE.fullmatch(value))


def require_valid_name(value: str, field: str) -> str:
    if not is_valid_name(value):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid {field}: only letters, digits, '.', '_' and '-' are allowed",
        )
    return value


def require_valid_branch(value: str) -> str:
    if not is_valid_branch(value):
        raise HTTPException(
            status_code=422,
            detail="Invalid branch: only letters, digits, '.', '_', '-' and '/' are allowed, no '..' segments",
        )
    return value


def require_valid_commit_sha(value: str) -> str:
    if not is_valid_commit_sha(value):
        raise HTTPException(status_code=422, detail="Invalid commit_sha: expected a 7-40 char hex SHA")
    return value


def generated_doc_path(app_name: str, branch: str, doc_type: str) -> Path:
    """Single source of truth for the docs/generated/{app}-{branch}-{type}.md convention.

    Branch slashes are flattened so the result is always a single filename
    directly under OUTPUT_DIR.
    """
    safe_branch = branch.replace("/", "_")
    return OUTPUT_DIR / f"{app_name}-{safe_branch}-{doc_type}.md"
