import logging

from app.models.webhook_state import WebhookState

logger = logging.getLogger(__name__)


async def fetch_master_info(state: WebhookState) -> dict:
    from app.services.storage import fetch_api_master_info

    app_name = state["app_name"]
    try:
        info = await fetch_api_master_info(app_name)
        if info is None:
            logger.warning("[%s] No api_master_info found in database", app_name)
        else:
            logger.info(
                "[%s] Fetched api_master_info: %d flow(s), %d journey(s)",
                app_name,
                len(info.get("flows", {})),
                len(info.get("journeys", [])),
            )
        return {"api_master_info": info}
    except Exception as exc:
        logger.warning("[%s] api_master_info fetch failed: %s", app_name, exc)
        return {"api_master_info": None, "errors": [f"api_master_info fetch failed: {exc}"]}


async def fetch_raml_master_info_node(state: WebhookState) -> dict:
    from app.services.storage import fetch_raml_master_info

    app_name = state["app_name"]

    # Always fetched (cheap DB read): the worklist builder needs it to map RAML
    # diffs to journeys, and new-journey generation needs it for RAML context
    # even on code-only commits.
    logger.info("[%s] Fetching raml_master_info from database", app_name)
    try:
        info = await fetch_raml_master_info(app_name)
        if info is None:
            logger.warning("[%s] No raml_master_info in database — run /generate-docs first", app_name)
        else:
            logger.info("[%s] Fetched raml_master_info: %d endpoint(s)", app_name, len(info.get("endpoints", [])))
        return {"raml_master_info": info}
    except Exception as exc:
        logger.warning("[%s] raml_master_info fetch failed: %s — continuing without RAML context", app_name, exc)
        return {"raml_master_info": None, "errors": [f"raml_master_info fetch failed: {exc}"]}


def error_no_master_info(state: WebhookState) -> dict:
    msg = (
        f"No api_master_info found for '{state['app_name']}'. "
        "Run POST /generate-docs first to build the API documentation."
    )
    logger.error("[%s] %s", state["app_name"], msg)
    return {"errors": [msg]}
