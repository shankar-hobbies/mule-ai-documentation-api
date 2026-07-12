import json
import logging
import os

from langchain_core.messages import HumanMessage, SystemMessage

from app.agents.classifier_agent import _compute_journey_id, _extract_json
from app.agents.code_reader_agent import _fetch_raw
from app.models.webhook_state import WebhookState
from llm.claude_client import get_llm, log_llm_usage

logger = logging.getLogger(__name__)

_FALLBACK_SYSTEM_PROMPT = """You are a MuleSoft change impact classifier.
A prior classifier could not determine the impact of a changed file from its filename and diff alone.
You now have the complete file content to make a more informed decision.

Classify this change into exactly one of:
- "matched"         — modifies an existing journey (output: journey_id using exact string from list)
- "new_journey"     — introduces a new source flow with http:listener or scheduler (output: flow_name)
- "still_unresolved" — cannot determine impact even with full content

Return ONLY valid JSON, no preamble, no markdown fences. Exactly one of these shapes:

{"result": "matched", "journey_id": "GET:/api/orders", "flow_name": "get:\\\\api\\\\orders", "reason": "..."}

{"result": "new_journey", "journey_id": "", "flow_name": "new-scheduler-flow", "reason": "..."}

{"result": "still_unresolved", "journey_id": "", "flow_name": "", "reason": "..."}"""


def _parse_fallback(text: str) -> dict:
    raw = json.loads(_extract_json(text))
    return {
        "result": raw.get("result", "still_unresolved"),
        "journey_id": raw.get("journey_id", ""),
        "flow_name": raw.get("flow_name", ""),
        "reason": raw.get("reason", ""),
    }


async def fallback_agent(state: WebhookState) -> dict:
    app_name = state["app_name"]
    branch = state["branch"]
    api_master_info = state.get("api_master_info", {}) or {}
    unmatched = state.get("classified", {}).get("unmatched", [])

    owner = os.environ["GITHUB_OWNER"]
    token = os.environ["GITHUB_TOKEN"]
    llm = get_llm()

    journeys_summary = [
        {
            "journey_id": _compute_journey_id(j),
            "source_flow": j["source_flow"],
            "all_flows_in_journey": j["all_flows_in_journey"],
            "distinct_xml_files": j["distinct_xml_files"],
            "distinct_dwl_files": j["distinct_dwl_files"],
        }
        for j in api_master_info.get("journeys", [])
    ]
    journeys_json = json.dumps(journeys_summary, indent=2)

    fallback_results: list[dict] = []

    for item in unmatched:
        filenames: list[str] = item.get("diffs", [])
        for filename in filenames:
            logger.info("[%s/%s] fallback_agent: analysing %s", app_name, branch, filename)

            file_content = _fetch_raw(owner, app_name, branch, token, filename)
            if file_content is None:
                logger.warning("[%s/%s] fallback_agent: could not fetch %s — marking still_unresolved", app_name, branch, filename)
                fallback_results.append({
                    "result": "still_unresolved",
                    "journey_id": "",
                    "flow_name": filename,
                    "reason": "Could not fetch file content",
                    "diff": filename,
                })
                continue

            human_content = (
                f"## File: {filename}\n\n"
                f"### Full Content\n```\n{file_content}\n```\n\n"
                f"## Existing Journeys\n\n{journeys_json}"
            )
            messages = [SystemMessage(content=_FALLBACK_SYSTEM_PROMPT), HumanMessage(content=human_content)]

            response = await llm.ainvoke(messages)
            log_llm_usage(logger, response, f"fallback/{app_name}/{branch}/{filename}")

            try:
                result = _parse_fallback(response.content)
            except Exception as exc:
                logger.warning("[%s/%s] fallback_agent parse failed for %s (%s), retrying", app_name, branch, filename, exc)
                response2 = await llm.ainvoke(messages)
                log_llm_usage(logger, response2, f"fallback_retry/{app_name}/{branch}/{filename}")
                try:
                    result = _parse_fallback(response2.content)
                except Exception as exc2:
                    logger.warning("[%s/%s] fallback_agent retry failed for %s: %s", app_name, branch, filename, exc2)
                    result = {"result": "still_unresolved", "journey_id": "", "flow_name": filename, "reason": "parse failed", "diff": filename}

            logger.info(
                "[%s/%s] fallback_agent %s → %s (journey=%s flow=%s)",
                app_name, branch, filename, result["result"], result["journey_id"], result["flow_name"],
            )
            fallback_results.append({**result, "diff": filename})

    return {"fallback_results": fallback_results}
