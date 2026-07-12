import asyncio
import contextvars
import logging

from app.services.storage import update_job
from llm.claude_client import start_usage_tracking

logger = logging.getLogger(__name__)


async def run_generate_docs_bg(
    job_id: str, app_name: str, branch: str,
    asset_name: str = "",
) -> None:
    from app.graph.pipeline import doc_pipeline
    from app.graph.state import PipelineState

    await update_job(job_id, "running")
    tracker = start_usage_tracking()
    try:
        initial_state: PipelineState = {
            "app_name": app_name,
            "branch": branch,
            "raml_doc_path": "",
            "code_doc_path": "",
            "final_doc_path": "",
            "master_metadata": {},
            "raml_master_info": {},
            "asset_name": asset_name,
            "errors": [],
        }

        loop = asyncio.get_running_loop()
        # copy_context() carries the usage tracker into the pipeline thread
        ctx = contextvars.copy_context()
        final_state: PipelineState = await loop.run_in_executor(
            None, ctx.run, doc_pipeline.invoke, initial_state
        )

        all_errors = final_state.get("errors", [])
        await update_job(
            job_id, "completed", "; ".join(all_errors) if all_errors else None,
            input_tokens=tracker.input_tokens,
            output_tokens=tracker.output_tokens,
            total_tokens=tracker.total_tokens,
        )

    except Exception as exc:
        logger.exception("[job:%s] run_generate_docs_bg crashed", job_id[:8])
        await update_job(
            job_id, "failed", str(exc),
            input_tokens=tracker.input_tokens,
            output_tokens=tracker.output_tokens,
            total_tokens=tracker.total_tokens,
        )


async def run_incremental_bg(
    job_id: str, app_name: str, branch: str, commit_sha: str,
    asset_name: str = "",
) -> None:
    from app.graph.webhook_pipeline import run as webhook_run

    await update_job(job_id, "running")
    tracker = start_usage_tracking()
    try:
        result = await webhook_run(
            app_name, branch, commit_sha,
            asset_name=asset_name,
        )
        errors = result.get("errors", [])
        await update_job(
            job_id, "completed", "; ".join(errors) if errors else None,
            input_tokens=tracker.input_tokens,
            output_tokens=tracker.output_tokens,
            total_tokens=tracker.total_tokens,
        )

    except Exception as exc:
        logger.exception("[job:%s] run_incremental_bg crashed", job_id[:8])
        await update_job(
            job_id, "failed", str(exc),
            input_tokens=tracker.input_tokens,
            output_tokens=tracker.output_tokens,
            total_tokens=tracker.total_tokens,
        )
