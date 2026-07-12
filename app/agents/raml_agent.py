import json
import logging

from langchain_core.messages import HumanMessage, SystemMessage

from app.graph.state import PipelineState
from app.validation import generated_doc_path
from graph.nodes import fetch_raml_files, generate_documentation, resolve_raml
from graph.state import DocGenState
from llm.claude_client import get_llm, log_llm_usage

logger = logging.getLogger(__name__)

_RAML_MASTER_INFO_SYSTEM_PROMPT = """You are a RAML 1.0 specification analyst.

You will receive the fully resolved RAML content (root file with all !include fragments inlined)
and the list of known file paths that were fetched.

Generate a structural map covering:
1. The root RAML file path
2. All included fragment file paths (types, traits, examples, etc.)
3. For each endpoint defined in the RAML:
   - HTTP method and full path
   - Which RAML files (root + fragments) define or reference this endpoint's
     request/response schemas, types, traits, or examples

Return ONLY valid JSON, no preamble, no markdown:
{
  "root_file": "src/main/resources/api/api.raml",
  "included_files": ["src/main/resources/api/types/order-type.raml"],
  "endpoints": [
    {
      "method": "GET",
      "path": "/order",
      "raml_files_involved": [
        "src/main/resources/api/api.raml",
        "src/main/resources/api/types/order-type.raml"
      ]
    }
  ]
}"""


def _extract_json_obj(text: str) -> str:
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


def _generate_raml_master_info(app_name: str, branch: str, resolved_raml: str, raw_files: dict) -> dict:
    all_raml_paths = list(raw_files.keys())
    user_content = (
        f"Known RAML file paths:\n{json.dumps(all_raml_paths, indent=2)}\n\n"
        f"Resolved RAML content:\n{resolved_raml}"
    )
    llm = get_llm()
    messages = [SystemMessage(content=_RAML_MASTER_INFO_SYSTEM_PROMPT), HumanMessage(content=user_content)]
    resp = llm.invoke(messages)
    log_llm_usage(logger, resp, f"raml_master_info/{app_name}/{branch}")
    return json.loads(_extract_json_obj(resp.content))


def _write_doc(app_name: str, branch: str, doc_type: str, content: str) -> str:
    file_path = generated_doc_path(app_name, branch, doc_type)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")
    logger.info("RAML doc written to %s", file_path)
    return str(file_path)


def run_raml_agent(state: PipelineState) -> dict:
    app_name = state["app_name"]
    branch = state["branch"]
    logger.info("[%s/%s] raml_agent starting", app_name, branch)

    raml_state: DocGenState = {
        "app_name": app_name,
        "branch": branch,
        "raw_files": {},
        "resolved_raml": "",
        "generated_doc": "",
        "output_file": "",
        "error": None,
    }

    raml_state = fetch_raml_files(raml_state)
    if raml_state.get("error"):
        logger.warning("[%s/%s] raml_agent fetch error: %s", app_name, branch, raml_state["error"])
        return {"raml_doc_path": "", "raml_master_info": {}, "errors": [raml_state["error"]]}

    raml_state = resolve_raml(raml_state)
    raml_state = generate_documentation(raml_state)

    output_path = _write_doc(app_name, branch, "raml-doc", raml_state["generated_doc"])
    logger.info("[%s/%s] raml_agent done → %s", app_name, branch, output_path)

    # Generate structural map of RAML for classifier/incremental pipeline
    raml_master_info: dict = {}
    try:
        raml_master_info = _generate_raml_master_info(
            app_name, branch,
            raml_state["resolved_raml"],
            raml_state.get("raw_files", {}),
        )
        logger.info(
            "[%s/%s] raml_master_info generated: %d endpoint(s)",
            app_name, branch, len(raml_master_info.get("endpoints", [])),
        )
    except Exception as exc:
        logger.warning("[%s/%s] raml_master_info generation failed (%s), retrying", app_name, branch, exc)
        try:
            raml_master_info = _generate_raml_master_info(
                app_name, branch,
                raml_state["resolved_raml"],
                raml_state.get("raw_files", {}),
            )
        except Exception as exc2:
            logger.warning("[%s/%s] raml_master_info retry failed: %s — continuing with empty map", app_name, branch, exc2)

    return {"raml_doc_path": output_path, "raml_master_info": raml_master_info, "errors": []}
