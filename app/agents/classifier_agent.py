import json
import logging
import re

from langchain_core.messages import HumanMessage, SystemMessage

from app.models.webhook_state import WebhookState
from llm.claude_client import get_llm, log_llm_usage

logger = logging.getLogger(__name__)

_CLASSIFIER_SYSTEM_PROMPT = """You are an expert MuleSoft developer and documentation analyst.

You will receive:
1. A list of file diffs from a GitHub commit (may include MuleSoft XML files, DataWeave files, and/or RAML files)
2. Master flow metadata containing all flows and journeys for a MuleSoft application (api_master_info)
3. RAML structural metadata mapping endpoints to their contract files (raml_master_info) — this may be
   null if no RAML files changed in this commit

Classify each diff into one of these categories:

MATCHED: You can confidently identify which existing journey(s) this diff belongs to.
- For code diffs: use flow names visible in the diff XML context, or filenames matching
  distinct_xml_files or distinct_dwl_files in journey metadata.
- For RAML diffs: match the changed RAML file against raml_files_involved for each endpoint in
  raml_master_info, then match that endpoint's method+path against source_metadata in api_master_info
  journeys to find the journey_id.

NEW_JOURNEY: The diff contains a new flow with source_type endpoint or scheduler that does not exist
in the current journey list, OR a new endpoint defined in RAML that has no corresponding journey yet.

MULTI_JOURNEY: The diff affects flows or RAML files that belong to multiple existing journeys
(e.g. a shared RAML type used by multiple endpoints, or a shared subflow).

UNMATCHED: You cannot confidently determine which journey this diff belongs to.

IMPORTANT: If both a RAML diff and a code diff point to the same journey, combine them into ONE
matched entry for that journey with both diffs listed together — do not create separate entries.

Rules:
- Do not guess. If uncertain, mark as UNMATCHED.
- Multiple diffs (RAML and/or code) belonging to the same journey must be grouped into a single entry.
- A single diff can affect multiple journeys — list all of them under multi_journey.
- Look for <flow name="..."> and <sub-flow name="..."> tags in diff context for code diffs.
- Match code filenames against distinct_xml_files and distinct_dwl_files.
- Match RAML filenames against raml_files_involved in raml_master_info, then resolve to journey
  via method+path matching source_metadata in api_master_info.
- Each journey in api_master_info has a precomputed "journey_id" field. You MUST use those exact strings.

Return ONLY valid JSON, no preamble, no markdown fences:
{
  "matched": [
    {
      "journey_id": "GET:/api/orders",
      "diffs": ["src/main/mule/api.xml", "src/main/resources/api/types/order-type.raml"],
      "reason": "..."
    }
  ],
  "multi_journey": [
    {"journey_ids": ["GET:/api/orders", "POST:/api/orders"], "diffs": ["shared.xml"], "reason": "..."}
  ],
  "new_journeys": [
    {"diffs": ["newflow.xml"], "reason": "new http:listener detected in patch"}
  ],
  "unmatched": [
    {"diffs": ["unknown.xml"], "reason": "no matching journey"}
  ]
}"""


def _compute_journey_id(journey: dict) -> str:
    source_type = journey.get("source_type", "")
    meta = journey.get("source_metadata", {})
    if source_type == "endpoint":
        return f"{meta.get('method', 'GET').upper()}:{meta.get('path', '')}"
    if source_type == "listener":
        return f"listener:{journey.get('source_flow', '')}"
    return f"scheduler:{journey.get('source_flow', '')}"


def _extract_json(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        end = len(lines)
        for i in range(len(lines) - 1, 0, -1):
            if lines[i].strip() == "```":
                end = i
                break
        text = "\n".join(lines[1:end]).strip()
    start = text.find("{")
    stop = text.rfind("}")
    if start != -1 and stop > start:
        return text[start:stop + 1]
    return text


def _parse_classified(text: str) -> dict:
    raw = json.loads(_extract_json(text))
    return {
        "matched": raw.get("matched", []),
        "multi_journey": raw.get("multi_journey", []),
        "new_journeys": raw.get("new_journeys", []),
        "unmatched": raw.get("unmatched", []),
    }


async def classifier_agent(state: WebhookState) -> dict:
    app_name = state["app_name"]
    branch = state["branch"]
    diffs = state.get("diffs", [])
    api_master_info = state.get("api_master_info", {}) or {}
    raml_master_info = state.get("raml_master_info")

    if not diffs:
        logger.info("[%s/%s] classifier_agent: no diffs to classify", app_name, branch)
        return {"classified": {"matched": [], "multi_journey": [], "new_journeys": [], "unmatched": []}}

    # Build journey summary with explicit journey_ids for reliable LLM matching
    journeys_summary = []
    for j in api_master_info.get("journeys", []):
        journeys_summary.append({
            "journey_id": _compute_journey_id(j),
            "source_flow": j["source_flow"],
            "source_type": j["source_type"],
            "source_metadata": j["source_metadata"],
            "all_flows_in_journey": j["all_flows_in_journey"],
            "distinct_xml_files": j["distinct_xml_files"],
            "distinct_dwl_files": j["distinct_dwl_files"],
        })

    raml_context = (
        json.dumps(raml_master_info, indent=2)
        if raml_master_info is not None
        else "Not applicable — no RAML changes in this commit"
    )

    human_content = (
        f"DIFFS ({len(diffs)} file(s)):\n\n"
        + json.dumps(diffs, indent=2)
        + f"\n\nAPI_MASTER_INFO ({len(journeys_summary)} journey(s)):\n\n"
        + json.dumps(journeys_summary, indent=2)
        + f"\n\nRAML_MASTER_INFO:\n\n"
        + raml_context
    )

    if raml_master_info is not None:
        logger.info("[%s/%s] classifier_agent: including raml_master_info (%d endpoint(s))", app_name, branch, len(raml_master_info.get("endpoints", [])))
    else:
        logger.info("[%s/%s] classifier_agent: no RAML context (code-only commit)", app_name, branch)

    llm = get_llm()
    messages = [SystemMessage(content=_CLASSIFIER_SYSTEM_PROMPT), HumanMessage(content=human_content)]

    response = await llm.ainvoke(messages)
    log_llm_usage(logger, response, f"classifier/{app_name}/{branch}")

    try:
        classified = _parse_classified(response.content)
    except Exception as exc:
        logger.warning("[%s/%s] classifier_agent JSON parse failed (%s), retrying", app_name, branch, exc)
        response2 = await llm.ainvoke(messages)
        log_llm_usage(logger, response2, f"classifier_retry/{app_name}/{branch}")
        try:
            classified = _parse_classified(response2.content)
        except Exception as exc2:
            logger.warning("[%s/%s] classifier_agent retry also failed (%s), marking all unmatched", app_name, branch, exc2)
            classified = {
                "matched": [],
                "multi_journey": [],
                "new_journeys": [],
                "unmatched": [{"diffs": [d["filename"] for d in diffs], "reason": "classifier parse failed"}],
            }

    logger.info(
        "[%s/%s] classified: %d matched, %d multi_journey, %d new_journeys, %d unmatched",
        app_name, branch,
        len(classified["matched"]),
        len(classified["multi_journey"]),
        len(classified["new_journeys"]),
        len(classified["unmatched"]),
    )
    return {"classified": classified}
