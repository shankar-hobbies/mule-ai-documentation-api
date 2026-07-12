import logging

from app.models.webhook_state import WebhookState
from app.validation import generated_doc_path

logger = logging.getLogger(__name__)


async def regenerate_final_doc(state: WebhookState) -> dict:
    from app.agents.final_doc_merger_agent import run_final_doc_merger

    app_name = state["app_name"]
    branch = state["branch"]
    errors: list[str] = []

    logger.info("[%s/%s] final_doc_regenerator: merging docs", app_name, branch)

    merger_input = {
        "app_name": app_name,
        "branch": branch,
        "raml_doc_path": str(generated_doc_path(app_name, branch, "raml-doc")),
        "code_doc_path": str(generated_doc_path(app_name, branch, "code-doc")),
    }

    try:
        merger_result = run_final_doc_merger(merger_input)
        errors.extend(merger_result.get("errors", []))
        final_doc_path = merger_result.get("final_doc_path", "")
        if final_doc_path:
            logger.info("[%s/%s] final_doc_regenerator: done → %s", app_name, branch, final_doc_path)
        else:
            errors.append("final_doc_merger produced no output")
    except Exception as exc:
        errors.append(f"final_doc_regenerator failed: {exc}")
        logger.warning("[%s/%s] final_doc_regenerator failed: %s", app_name, branch, exc)

    return {"errors": errors}
