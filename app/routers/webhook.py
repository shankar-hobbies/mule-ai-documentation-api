import asyncio
import hashlib
import hmac
import json
import logging
import os
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request

from app.security import verify_credentials
from app.services import storage
from app.services.background_runners import run_incremental_bg
from app.services.storage import get_latest_asset_name
from app.validation import (
    is_valid_branch,
    is_valid_commit_sha,
    is_valid_name,
    require_valid_branch,
    require_valid_commit_sha,
    require_valid_name,
)
from models.schemas import JobAcceptedResponse

logger = logging.getLogger(__name__)
router = APIRouter()

# Holds references to running background tasks so they are not garbage-collected
_keep_tasks: set[asyncio.Task] = set()


def _verify_hmac(secret: str, raw_body: bytes, signature_header: str | None) -> None:
    if not secret:
        # Fail closed: an unset secret must not turn the webhook into an
        # unauthenticated trigger for pipeline runs.
        raise HTTPException(
            status_code=503,
            detail="GITHUB_WEBHOOK_SECRET not configured — webhook rejected",
        )
    expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    provided = signature_header or ""
    if not hmac.compare_digest(expected, provided):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")


def _launch_incremental(
    job_id: str, app_name: str, branch: str, commit_sha: str,
    asset_name: str = "",
) -> None:
    task = asyncio.create_task(
        run_incremental_bg(job_id, app_name, branch, commit_sha, asset_name)
    )
    _keep_tasks.add(task)
    task.add_done_callback(_keep_tasks.discard)


@router.post("/webhook/github", response_model=JobAcceptedResponse, summary="GitHub webhook receiver")
async def github_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
) -> JobAcceptedResponse:
    raw_body = await request.body()

    secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    _verify_hmac(secret, raw_body, x_hub_signature_256)

    try:
        payload = json.loads(raw_body.decode())
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}")

    event = x_github_event or ""

    if event == "ping":
        return JobAcceptedResponse(job_id="", status="pong", app_name="", branch="")

    if event == "push":
        ref = payload.get("ref", "")
        if not ref.startswith("refs/heads/"):
            return JobAcceptedResponse(job_id="", status="ignored", app_name="", branch="")
        branch = ref[len("refs/heads/"):]
        commit_sha = payload.get("after", "")
        app_name = payload.get("repository", {}).get("name", "")

    elif event == "pull_request":
        action = payload.get("action", "")
        pr = payload.get("pull_request", {})
        if action != "closed" or not pr.get("merged"):
            return JobAcceptedResponse(job_id="", status="ignored", app_name="", branch="")
        commit_sha = pr.get("merge_commit_sha", "")
        branch = pr.get("base", {}).get("ref", "")
        app_name = payload.get("repository", {}).get("name", "")

    else:
        logger.info("[webhook] Unhandled event '%s' — ignoring", event)
        return JobAcceptedResponse(job_id="", status="ignored", app_name="", branch="")

    doc_branch = os.environ.get("GITHUB_DOC_BRANCH_NAME", "main")
    if branch != doc_branch:
        logger.info("[webhook] branch=%s is not target branch=%s — ignoring", branch, doc_branch)
        return JobAcceptedResponse(job_id="", status="ignored", app_name="", branch="")

    if not is_valid_name(app_name):
        raise HTTPException(status_code=400, detail="Missing or invalid repository name in payload")
    if not is_valid_commit_sha(commit_sha):
        raise HTTPException(status_code=400, detail="Missing or invalid commit SHA in payload")
    if not is_valid_branch(branch):
        raise HTTPException(status_code=400, detail="Missing or invalid branch name in payload")

    logger.info("[webhook] event=%s app=%s branch=%s commit=%s", event, app_name, branch, commit_sha[:8])

    asset_name = await get_latest_asset_name(app_name) or ""
    if not asset_name:
        logger.info("[webhook] No asset_name found for app=%s — Exchange publish skipped", app_name)

    job_id = str(uuid.uuid4())
    await storage.create_job(job_id, "incremental", app_name, branch, asset_name)
    _launch_incremental(job_id, app_name, branch, commit_sha, asset_name)
    return JobAcceptedResponse(job_id=job_id, app_name=app_name, branch=branch, commit_sha=commit_sha)


@router.post("/sync", response_model=JobAcceptedResponse, summary="Manual incremental sync trigger", dependencies=[Depends(verify_credentials)])
async def sync(
    app_name: str = Query(..., description="GitHub repository / application name"),
    commit_sha: str = Query(..., description="Commit SHA to process diffs from"),
    branch: str = Query(default="main", description="Branch the commit belongs to"),
    asset_name: str = Query(..., description="Anypoint Exchange asset ID"),
) -> JobAcceptedResponse:
    require_valid_name(app_name, "app_name")
    require_valid_branch(branch)
    require_valid_commit_sha(commit_sha)
    require_valid_name(asset_name, "asset_name")
    logger.info("[sync] app=%s branch=%s commit=%s asset=%s", app_name, branch, commit_sha[:8], asset_name)
    job_id = str(uuid.uuid4())
    await storage.create_job(job_id, "manual", app_name, branch, asset_name)
    _launch_incremental(job_id, app_name, branch, commit_sha, asset_name)
    return JobAcceptedResponse(job_id=job_id, app_name=app_name, branch=branch, commit_sha=commit_sha)
