import asyncio
import logging

from langgraph.graph import END, START, StateGraph

from app.agents.anypoint_exchange_agent import cleanup_docs, publish_to_anypoint
from app.agents.code_reader_agent import run_code_reader_agent
from app.agents.final_doc_merger_agent import run_final_doc_merger
from app.agents.raml_agent import run_raml_agent
from app.graph.state import PipelineState

logger = logging.getLogger(__name__)


def run_upsert_raml_master_info(state: PipelineState) -> dict:
    try:
        from app.services.storage import upsert_raml_master_info
        raml_master_info = state.get("raml_master_info", {})
        if raml_master_info:
            asyncio.run(upsert_raml_master_info(state["app_name"], raml_master_info))
            return {"errors": []}
        logger.info("[%s] raml_master_info empty — skipping db upsert", state["app_name"])
        return {"errors": []}
    except Exception as exc:
        logger.warning("[%s] db upsert_raml_master_info failed: %s", state["app_name"], exc)
        return {"errors": [str(exc)]}


def run_upsert_master_info(state: PipelineState) -> dict:
    try:
        from app.services.storage import upsert_api_master_info
        asyncio.run(upsert_api_master_info(state["app_name"], state.get("master_metadata", {})))
        return {"errors": []}
    except Exception as exc:
        logger.warning("[%s] db upsert_master_info failed: %s", state["app_name"], exc)
        return {"errors": [str(exc)]}


def _run_publish_sync(state: PipelineState) -> dict:
    """Sync wrapper for the async publish_to_anypoint node."""
    return asyncio.run(publish_to_anypoint(state))


def build_pipeline():
    graph = StateGraph(PipelineState)

    graph.add_node("raml_agent", run_raml_agent)
    graph.add_node("upsert_raml_master_info", run_upsert_raml_master_info)
    graph.add_node("code_reader_agent", run_code_reader_agent)
    graph.add_node("upsert_master_info", run_upsert_master_info)
    graph.add_node("final_doc_merger", run_final_doc_merger)
    graph.add_node("publish_to_anypoint", _run_publish_sync)
    graph.add_node("cleanup_docs", cleanup_docs)

    # raml_agent and code_reader_agent run in parallel from START
    graph.add_edge(START, "raml_agent")
    graph.add_edge(START, "code_reader_agent")

    graph.add_edge("raml_agent", "upsert_raml_master_info")
    graph.add_edge("code_reader_agent", "upsert_master_info")

    # final_doc_merger fans in from both parallel paths
    graph.add_edge("upsert_raml_master_info", "final_doc_merger")
    graph.add_edge("upsert_master_info", "final_doc_merger")

    graph.add_edge("final_doc_merger", "publish_to_anypoint")
    graph.add_edge("publish_to_anypoint", "cleanup_docs")
    graph.add_edge("cleanup_docs", END)

    return graph.compile()


doc_pipeline = build_pipeline()
