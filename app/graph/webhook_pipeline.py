import logging

from langgraph.graph import END, START, StateGraph

from app.agents.anypoint_exchange_agent import cleanup_docs, publish_to_anypoint, restore_final_doc
from app.agents.diff_fetcher import get_commit_diffs
from app.agents.master_info_fetcher import error_no_master_info, fetch_master_info, fetch_raml_master_info_node
from app.agents.master_info_refresher import refresh_master_info
from app.agents.section_updater_agent import write_sections
from app.agents.structural_sections_refresher import refresh_structural_sections
from app.agents.worklist_builder import compute_worklist
from app.models.webhook_state import WebhookState

logger = logging.getLogger(__name__)


# ── Routing functions ─────────────────────────────────────────────────────────

def _route_after_fetch(state: WebhookState) -> str:
    return "error_no_master_info" if state.get("api_master_info") is None else "fetch_raml_master_info"


def _route_after_worklist(state: WebhookState) -> str:
    if state.get("worklist_aborted"):
        logger.error("[webhook_pipeline] Worklist aborted — skipping all updates; cleaning up and ending")
        return "cleanup_docs"
    if state.get("journeys_to_update") or state.get("journeys_to_delete") or state.get("new_journeys"):
        return "write_sections"
    logger.info("[webhook_pipeline] Worklist empty — no doc-affecting changes; refreshing master info only")
    return "refresh_master_info"


# ── Graph construction ────────────────────────────────────────────────────────

def _build_webhook_pipeline():
    graph = StateGraph(WebhookState)

    graph.add_node("get_commit_diffs", get_commit_diffs)
    graph.add_node("fetch_master_info", fetch_master_info)
    graph.add_node("error_no_master_info", error_no_master_info)
    graph.add_node("fetch_raml_master_info", fetch_raml_master_info_node)
    graph.add_node("restore_final_doc", restore_final_doc)
    graph.add_node("compute_worklist", compute_worklist)
    graph.add_node("write_sections", write_sections)
    graph.add_node("refresh_structural_sections", refresh_structural_sections)
    graph.add_node("refresh_master_info", refresh_master_info)
    graph.add_node("publish_to_anypoint", publish_to_anypoint)
    graph.add_node("cleanup_docs", cleanup_docs)

    graph.add_edge(START, "get_commit_diffs")
    graph.add_edge("get_commit_diffs", "fetch_master_info")

    graph.add_conditional_edges("fetch_master_info", _route_after_fetch, {
        "error_no_master_info": "error_no_master_info",
        "fetch_raml_master_info": "fetch_raml_master_info",
    })
    graph.add_edge("error_no_master_info", END)
    graph.add_edge("fetch_raml_master_info", "restore_final_doc")

    # Deterministic work list: re-parse changed files, set-diff old vs new
    # master info (flow content hashes) — replaces the LLM classifier.
    graph.add_edge("restore_final_doc", "compute_worklist")

    graph.add_conditional_edges("compute_worklist", _route_after_worklist, {
        "write_sections": "write_sections",
        "refresh_master_info": "refresh_master_info",
        "cleanup_docs": "cleanup_docs",  # worklist aborted: DB/doc/Exchange untouched
    })

    graph.add_edge("write_sections", "refresh_structural_sections")
    graph.add_edge("refresh_structural_sections", "refresh_master_info")
    graph.add_edge("refresh_master_info", "publish_to_anypoint")
    graph.add_edge("publish_to_anypoint", "cleanup_docs")
    graph.add_edge("cleanup_docs", END)

    return graph.compile()


webhook_pipeline = _build_webhook_pipeline()


# ── Public entry point ────────────────────────────────────────────────────────

async def run(
    app_name: str,
    branch: str,
    commit_sha: str,
    asset_name: str = "",
) -> dict:
    logger.info("[webhook_pipeline] Starting run: app=%s branch=%s commit=%s", app_name, branch, commit_sha[:8])

    initial_state: WebhookState = {
        "app_name": app_name,
        "branch": branch,
        "commit_sha": commit_sha,
        "diffs": [],
        "asset_name": asset_name,
        "anypoint_token": "",
        "anypoint_asset_version": "",
        "api_master_info": None,
        "raml_master_info": None,
        "journey_diffs": {},
        "worklist_aborted": False,
        "fetched_files": {},
        "journeys_to_update": [],
        "journeys_to_delete": [],
        "new_journeys": [],
        "computed_flows": {},
        "computed_journeys": [],
        "journeys_updated": [],
        "new_journeys_added": [],
        "new_journey_ids": [],
        "requires_manual_review": [],
        "errors": [],
    }

    final_state: WebhookState = await webhook_pipeline.ainvoke(initial_state)

    errors = final_state.get("errors", [])
    status = "completed_with_errors" if errors else "completed"

    logger.info(
        "[webhook_pipeline] Done: status=%s journeys_updated=%s new_journeys_added=%s errors=%d",
        status,
        final_state.get("journeys_updated", []),
        final_state.get("new_journeys_added", []),
        len(errors),
    )

    return {
        "status": status,
        "app_name": app_name,
        "branch": branch,
        "commit_sha": commit_sha,
        "journeys_updated": final_state.get("journeys_updated", []),
        "new_journeys_added": final_state.get("new_journeys_added", []),
        "requires_manual_review": final_state.get("requires_manual_review", []),
        "errors": errors,
    }
