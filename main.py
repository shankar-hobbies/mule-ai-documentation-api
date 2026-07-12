import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query

from app.routers.webhook import router as webhook_router
from app.security import verify_credentials
from app.validation import require_valid_branch, require_valid_name
from app.services import storage
from app.services.background_runners import run_generate_docs_bg
from models.schemas import JobAcceptedResponse, JobStatusResponse

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

_keep_tasks: set[asyncio.Task] = set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("mule-ai-documentation-api starting up (owner=%s)", os.environ.get("GITHUB_OWNER"))
    await storage.init_db_pool()
    yield
    await storage.close_db_pool()
    logger.info("mule-ai-documentation-api shutting down")


app = FastAPI(
    title="Mule AI Documentation API",
    description="Generates MuleSoft API documentation from RAML and XML flows and publishes to Anypoint Exchange.",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(webhook_router)


@app.get("/ping", dependencies=[Depends(verify_credentials)])
async def ping() -> dict:
    return {"status": "ok", "message": "mule-ai-documentation-api is running"}


@app.post("/generate-docs", response_model=JobAcceptedResponse, dependencies=[Depends(verify_credentials)])
async def generate_docs(
    app_name: str = Query(..., description="GitHub repository name"),
    branch: str = Query(..., description="GitHub branch to read from"),
    asset_name: str = Query(..., description="Anypoint Exchange asset ID"),
) -> JobAcceptedResponse:
    require_valid_name(app_name, "app_name")
    require_valid_branch(branch)
    require_valid_name(asset_name, "asset_name")
    logger.info("POST /generate-docs app_name=%s branch=%s asset=%s", app_name, branch, asset_name)
    job_id = str(uuid.uuid4())
    await storage.create_job(job_id, "initial", app_name, branch, asset_name)
    task = asyncio.create_task(run_generate_docs_bg(job_id, app_name, branch, asset_name))
    _keep_tasks.add(task)
    task.add_done_callback(_keep_tasks.discard)
    return JobAcceptedResponse(job_id=job_id, app_name=app_name, branch=branch)


@app.get("/jobs/latest", response_model=JobStatusResponse, dependencies=[Depends(verify_credentials)])
async def get_latest_job() -> JobStatusResponse:
    job = await storage.get_latest_job()
    if job is None:
        raise HTTPException(status_code=404, detail="No jobs found")
    return JobStatusResponse(**job)


@app.get("/jobs/{job_id}", response_model=JobStatusResponse, dependencies=[Depends(verify_credentials)])
async def get_job_status(job_id: str) -> JobStatusResponse:
    job = await storage.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    return JobStatusResponse(**job)
