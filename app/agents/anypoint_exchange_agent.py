import asyncio
import logging
import os
from pathlib import Path

import httpx

from app.validation import generated_doc_path

logger = logging.getLogger(__name__)

_BASE = "https://anypoint.mulesoft.com"
_RETRY_DELAY = 2.0  # seconds before retrying a 5xx


# ── Low-level HTTP helpers ────────────────────────────────────────────────────

async def _request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    json: dict | None = None,
    content: str | None = None,
    retry_on_5xx: bool = True,
) -> httpx.Response:
    kwargs: dict = {"headers": headers or {}}
    if json is not None:
        kwargs["json"] = json
    if content is not None:
        kwargs["content"] = content.encode("utf-8")

    resp = await client.request(method, url, **kwargs)

    if resp.status_code >= 500 and retry_on_5xx:
        logger.warning("Anypoint %s %s → %d — retrying once", method, url, resp.status_code)
        await asyncio.sleep(_RETRY_DELAY)
        resp = await client.request(method, url, **kwargs)

    if resp.status_code >= 500:
        raise RuntimeError(f"Anypoint {method} {url} failed with {resp.status_code}: {resp.text[:200]}")

    if resp.status_code >= 400:
        raise ValueError(f"Anypoint {method} {url} returned {resp.status_code}: {resp.text[:200]}")

    return resp


async def _get_token(username: str, password: str) -> str:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await _request(
            client, "POST", f"{_BASE}/accounts/login",
            json={"username": username, "password": password},
        )
    return resp.json()["access_token"]


async def _get_asset_version(token: str, org_id: str, asset_name: str) -> str:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await _request(
            client, "GET",
            f"{_BASE}/exchange/api/v2/assets/{org_id}/{asset_name}",
            headers={"Authorization": f"Bearer {token}"},
        )
    return resp.json()["version"]


async def _get_portal_page(token: str, org_id: str, asset_name: str, version: str) -> str:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await _request(
            client, "GET",
            f"{_BASE}/exchange/api/v2/assets/{org_id}/{asset_name}/{version}/portal/pages/home",
            headers={"Authorization": f"Bearer {token}", "Accept": "text/markdown"},
        )
    return resp.text


async def _upload_draft(token: str, org_id: str, asset_name: str, version: str, content: str) -> None:
    async with httpx.AsyncClient(timeout=60) as client:
        await _request(
            client, "PUT",
            f"{_BASE}/exchange/api/v2/assets/{org_id}/{asset_name}/{version}/portal/draft/pages/home",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "text/markdown"},
            content=content,
        )


async def _publish_portal(token: str, org_id: str, asset_name: str, version: str) -> None:
    async with httpx.AsyncClient(timeout=30) as client:
        await _request(
            client, "PATCH",
            f"{_BASE}/exchange/api/v2/assets/{org_id}/{asset_name}/{version}/portal",
            headers={"Authorization": f"Bearer {token}"},
        )


# ── Shared auth resolver ──────────────────────────────────────────────────────

async def _resolve_token_and_version(
    state: dict, org_id: str, asset_name: str
) -> tuple[str, str]:
    """Return (token, version), reusing cached values from state when available."""
    token = state.get("anypoint_token", "")
    version = state.get("anypoint_asset_version", "")

    username = os.environ.get("ANYPOINT_USERNAME", "")
    password = os.environ.get("ANYPOINT_PASSWORD", "")

    if not token:
        token = await _get_token(username, password)
    if not version:
        version = await _get_asset_version(token, org_id, asset_name)

    return token, version


# ── Graph nodes ───────────────────────────────────────────────────────────────

async def restore_final_doc(state: dict) -> dict:
    """
    Incremental pipeline: if final-doc.md is missing locally, fetch it from Exchange.
    Caches the token + version in state for reuse by publish_to_anypoint.
    """
    app_name = state["app_name"]
    branch = state["branch"]
    asset_name = state.get("asset_name", "")

    final_doc_path = generated_doc_path(app_name, branch, "final-doc")

    if final_doc_path.exists():
        logger.info("[%s/%s] restore_final_doc: file exists locally — no restore needed", app_name, branch)
        return {}

    if not asset_name:
        logger.info("[%s/%s] restore_final_doc: no asset_name — skipping restore", app_name, branch)
        return {}

    org_id = os.environ.get("ANYPOINT_ORG_ID", "")
    logger.info("[%s/%s] restore_final_doc: fetching from Exchange asset=%s", app_name, branch, asset_name)

    try:
        token, version = await _resolve_token_and_version(state, org_id, asset_name)
        markdown = await _get_portal_page(token, org_id, asset_name, version)
        final_doc_path.parent.mkdir(parents=True, exist_ok=True)
        final_doc_path.write_text(markdown, encoding="utf-8")
        logger.info("[%s/%s] restore_final_doc: restored %d chars from Exchange", app_name, branch, len(markdown))
        return {"anypoint_token": token, "anypoint_asset_version": version}
    except ValueError as exc:
        # 4xx — asset page not found, not a fatal error
        logger.warning("[%s/%s] restore_final_doc: Exchange returned 4xx — %s", app_name, branch, exc)
        return {"errors": [f"Could not restore final-doc from Exchange: {exc}"]}
    except Exception as exc:
        logger.warning("[%s/%s] restore_final_doc failed: %s", app_name, branch, exc)
        return {"errors": [f"restore_final_doc failed: {exc}"]}


async def publish_to_anypoint(state: dict) -> dict:
    """
    Publish final-doc.md to Anypoint Exchange portal.
    Works for both the initial pipeline (PipelineState) and incremental (WebhookState).
    """
    app_name = state["app_name"]
    branch = state["branch"]
    asset_name = state.get("asset_name", "")

    if not asset_name:
        logger.info("[%s/%s] publish_to_anypoint: skipped (no asset_name)", app_name, branch)
        return {}

    # Resolve the final-doc path — PipelineState uses final_doc_path; WebhookState uses convention
    final_doc_path_str = state.get("final_doc_path", "")
    final_doc_path = (
        Path(final_doc_path_str)
        if final_doc_path_str
        else generated_doc_path(app_name, branch, "final-doc")
    )

    if not final_doc_path.exists():
        msg = f"publish_to_anypoint: final-doc.md not found at {final_doc_path}"
        logger.warning("[%s/%s] %s", app_name, branch, msg)
        return {"errors": [msg]}

    org_id = os.environ.get("ANYPOINT_ORG_ID", "")
    content = final_doc_path.read_text(encoding="utf-8")

    try:
        token, version = await _resolve_token_and_version(state, org_id, asset_name)
        await _upload_draft(token, org_id, asset_name, version, content)
        await _publish_portal(token, org_id, asset_name, version)
        logger.info("[%s/%s] publish_to_anypoint: published to Exchange asset=%s version=%s (%d chars)",
                    app_name, branch, asset_name, version, len(content))
        return {}
    except ValueError as exc:
        logger.warning("[%s/%s] publish_to_anypoint: Exchange 4xx — %s", app_name, branch, exc)
        return {"errors": [f"Exchange publish 4xx: {exc}"]}
    except Exception as exc:
        logger.warning("[%s/%s] publish_to_anypoint failed: %s", app_name, branch, exc)
        return {"errors": [f"Exchange publish failed: {exc}"]}


def cleanup_docs(state: dict) -> dict:
    """Delete all generated markdown files for this app/branch."""
    app_name = state["app_name"]
    branch = state["branch"]
    deleted = []
    for doc_type in ("raml-doc", "code-doc", "final-doc"):
        path = generated_doc_path(app_name, branch, doc_type)
        if path.exists():
            path.unlink()
            deleted.append(path.name)
    if deleted:
        logger.info("[%s/%s] cleanup_docs: deleted %s", app_name, branch, deleted)
    else:
        logger.info("[%s/%s] cleanup_docs: no files to delete", app_name, branch)
    return {}
