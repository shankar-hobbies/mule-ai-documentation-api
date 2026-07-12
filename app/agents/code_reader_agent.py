import hashlib
import logging
import os
import re
import xml.etree.ElementTree as ET
from io import StringIO
from pathlib import PurePosixPath

import httpx
from langchain_core.messages import HumanMessage, SystemMessage

from app.graph.state import PipelineState
from app.validation import generated_doc_path
from llm.claude_client import get_llm, log_llm_usage

logger = logging.getLogger(__name__)

# ── Mule XML namespace URIs ──────────────────────────────────────────────────
MULE_CORE_NS = "http://www.mulesoft.org/schema/mule/core"
MULE_HTTP_NS = "http://www.mulesoft.org/schema/mule/http"
MULE_EE_NS = "http://www.mulesoft.org/schema/mule/ee/core"

# Pre-register the most common Mule namespaces so ET.tostring uses readable prefixes
ET.register_namespace("", MULE_CORE_NS)
ET.register_namespace("http", MULE_HTTP_NS)
ET.register_namespace("ee", MULE_EE_NS)
ET.register_namespace("doc", "http://www.mulesoft.org/schema/mule/documentation")
ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")
ET.register_namespace("apikit", "http://www.mulesoft.org/schema/mule/mule-apikit")
ET.register_namespace("db", "http://www.mulesoft.org/schema/mule/db")
ET.register_namespace("salesforce", "http://www.mulesoft.org/schema/mule/salesforce")
ET.register_namespace("jms", "http://www.mulesoft.org/schema/mule/jms")
ET.register_namespace("vm", "http://www.mulesoft.org/schema/mule/vm")
ET.register_namespace("file", "http://www.mulesoft.org/schema/mule/file")
ET.register_namespace("sftp", "http://www.mulesoft.org/schema/mule/sftp")
ET.register_namespace("crypto", "http://www.mulesoft.org/schema/mule/crypto")
ET.register_namespace("validation", "http://www.mulesoft.org/schema/mule/validation")
ET.register_namespace("os", "http://www.mulesoft.org/schema/mule/os")
ET.register_namespace("batch", "http://www.mulesoft.org/schema/mule/batch")
ET.register_namespace("spring", "http://www.springframework.org/schema/beans")

# ── Path constants (configurable via env vars) ───────────────────────────────
MULE_SRC_PATH  = os.environ.get("MULE_SRC_PATH", "src/main/mule/")
RESOURCES_PATH = os.environ.get("MULE_RESOURCES_PATH", "src/main/resources/")
SKIP_PATHS      = [p.strip() for p in os.environ.get("MULE_SKIP_PATHS", "src/main/resources/env/").split(",") if p.strip()]
SKIP_FILES      = {f.strip() for f in os.environ.get("MULE_SKIP_FILES", "").split(",") if f.strip()}
SKIP_BINARY_EXT = {e.strip() for e in os.environ.get("MULE_SKIP_EXTENSIONS", ".ppk,.pem,.png,.jpg,.jpeg,.jar,.zip,.class").split(",") if e.strip()}

# ── Source detection constants ───────────────────────────────────────────────
SOURCE_PREFIXES = ("get:\\", "post:\\", "put:\\", "delete:\\", "patch:\\")
SCHEDULER_LOCAL_TAGS = {"scheduler", "fixed-frequency-scheduler", "cron-scheduler", "poll"}
_LISTENER_SOURCE_ATTRS = ("destination", "queue", "topic", "channelPattern", "config-ref")

_DEFAULT_LISTENER_CONNECTORS = "anypoint-mq,jms,sftp,ftp,file,db,kafka,sfdc"


def _get_listener_connectors() -> set[str]:
    raw = os.environ.get("MULE_LISTENER_CONNECTORS", _DEFAULT_LISTENER_CONNECTORS)
    return {c.strip().lower() for c in raw.split(",") if c.strip()}


CODE_READER_SYSTEM_PROMPT = """You are a MuleSoft API technical documentation writer.
You will be given metadata and source code for one MuleSoft flow journey.
A journey is a complete execution path starting from one source:
an HTTP endpoint, a Scheduler job, or an Event Listener (Anypoint MQ, JMS, SFTP, etc.).

You will receive:
- Journey metadata: source type, HTTP method/path, scheduler frequency, or listener connector/source
- A sequence of MuleSoft XML flow blocks in execution order
- Any externalized DataWeave (.dwl) files referenced in the flows
- Inline DataWeave code lives inside the XML blocks

Generate clear technical documentation for this single journey covering:
- What this endpoint, scheduler job, or event listener does (plain English summary)
- HTTP method and path (for endpoints), schedule frequency (for schedulers),
  or connector and source name (for event listeners)
- Request parameters: path params, query params, headers (for HTTP endpoints only)
- Request payload structure and example (infer from DataWeave input transforms)
- Response payload structure and example (infer from DataWeave output transforms)
- Key processing steps in plain English (what connectors are called, what transforms happen)
- Any downstream systems called (DB, HTTP, Salesforce, JMS etc.)
- Error handling if present

IMPORTANT — For each downstream system call within the Implementation steps, include inline
within the SAME numbered step (as plain prose, no nested bullets or tables):
  - The request fields/parameters sent TO that system: field name, type, and where it comes
    from in the payload or variables
  - The response fields returned FROM that system and how they are used downstream

FORMATTING RULES for ### Implementation:
- Use a single flat numbered list (1. 2. 3. ...) for ALL steps — do NOT use nested bullets
  or sub-lists inside a numbered step, as this resets the list counter
- Do NOT embed markdown tables inside list items — write request/response field details as
  inline prose within the same numbered sentence
- Example of correct format:
  "4. Oracle DB — Calls stored procedure query.validateDBA with input parameter phone
  (String, from vars.phoneNumber). Returns cursor res with columns: SITE_ID, DBA_NAME,
  FACILITY_ID, FACILITY_NAME, CONTACT_INFO."

Write in clear technical language for developer API documentation.
Format cleanly in Markdown.
Do not add any preamble or commentary outside the documentation itself."""


# ── GitHub helpers ───────────────────────────────────────────────────────────

def _gh_headers(token: str, raw: bool = False) -> dict:
    accept = "application/vnd.github.v3.raw" if raw else "application/vnd.github+json"
    return {"Authorization": f"Bearer {token}", "Accept": accept}


def _list_mule_xml_files(owner: str, repo: str, branch: str, token: str) -> list[str]:
    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}"
    try:
        resp = httpx.get(url, headers=_gh_headers(token), params={"recursive": "1"}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("Failed to list repo tree for %s@%s: %s", repo, branch, exc)
        return []

    paths: list[str] = []
    for item in data.get("tree", []):
        if item.get("type") != "blob":
            continue
        path: str = item.get("path", "")
        if not path.startswith(MULE_SRC_PATH):
            continue
        if not path.endswith(".xml"):
            continue
        if any(path.startswith(p) for p in SKIP_PATHS) or path in SKIP_FILES:
            continue
        paths.append(path)
    return paths


def _fetch_raw(owner: str, repo: str, branch: str, token: str, path: str) -> str | None:
    if any(path.startswith(p) for p in SKIP_PATHS):
        logger.warning("Refusing to fetch env path: %s", path)
        return None
    if path in SKIP_FILES:
        logger.warning("Refusing to fetch excluded file: %s", path)
        return None
    if PurePosixPath(path).suffix.lower() in SKIP_BINARY_EXT:
        logger.warning("Refusing to fetch binary/sensitive file: %s", path)
        return None
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    try:
        resp = httpx.get(url, headers=_gh_headers(token, raw=True), params={"ref": branch}, timeout=30)
        if resp.status_code == 404:
            logger.warning("File not found: %s", path)
            return None
        resp.raise_for_status()
        return resp.text
    except httpx.HTTPStatusError as exc:
        logger.warning("HTTP error fetching %s: %s", path, exc)
        return None
    except httpx.RequestError as exc:
        logger.warning("Request error fetching %s: %s", path, exc)
        return None


# ── XML helpers ──────────────────────────────────────────────────────────────

def _local_tag(tag: str) -> str:
    return tag.split("}")[-1] if "}" in tag else tag


def _register_ns_from_content(content: str) -> None:
    try:
        for _, (prefix, uri) in ET.iterparse(StringIO(content), events=["start-ns"]):
            ET.register_namespace(prefix, uri)
    except ET.ParseError:
        pass


def _extract_listener_metadata(flow_elem: ET.Element) -> dict:
    first_child = next((c for c in flow_elem), None)
    if first_child is None:
        return {}
    ns = first_child.tag.split("}")[0].lstrip("{") if "}" in first_child.tag else ""
    connector = ns.split("/")[-1] if ns else _local_tag(first_child.tag)
    attrs = first_child.attrib
    source_name = next((attrs[a] for a in _LISTENER_SOURCE_ATTRS if attrs.get(a)), "")
    return {"connector": connector, "source_name": source_name}


def _detect_source_type(flow_name: str, flow_elem: ET.Element) -> str:
    # APIKit HTTP naming convention
    if flow_name.lower().startswith(SOURCE_PREFIXES):
        return "endpoint"

    first_child = next((c for c in flow_elem), None)
    if first_child is None:
        return "not a source"

    local = _local_tag(first_child.tag).lower()
    ns = first_child.tag.split("}")[0].lstrip("{") if "}" in first_child.tag else ""

    # Scheduler detection (check first child and its children)
    if local in SCHEDULER_LOCAL_TAGS:
        return "scheduler"
    for grandchild in first_child:
        if "scheduler" in _local_tag(grandchild.tag).lower():
            return "scheduler"

    # HTTP listener by element (non-APIKit naming)
    if local == "listener" and "http" in ns.lower():
        return "endpoint"

    # Event listener detection via configurable connector namespace list
    if any(c in ns.lower() for c in _get_listener_connectors()):
        return "listener"

    return "not a source"


def _normalize_uri_params(path: str) -> str:
    """URI params always use RAML's '{param}' notation. APIkit flow names spell
    them '(param)', so the same endpoint would otherwise get two identities
    (journey_id vs doc header) and duplicate sections."""
    return re.sub(r"\(([^()/]+)\)", r"{\1}", path)


def _extract_endpoint_metadata(flow_name: str, flow_elem: ET.Element) -> dict:
    for elem in flow_elem.iter():
        if _local_tag(elem.tag) == "listener":
            methods = elem.get("allowedMethods", "GET")
            method = methods.split(",")[0].strip() if methods else "GET"
            return {"method": method, "path": _normalize_uri_params(elem.get("path", ""))}
    parts = flow_name.split("\\")
    if len(parts) >= 2:
        method = parts[0].rstrip(":").upper()
        path_segments: list[str] = []
        for part in parts[1:]:
            segment = part.split(":")[0]
            path_segments.append(segment)
            if ":" in part:
                break
        raw_path = "/".join(path_segments)
        path = f"/{raw_path}" if not raw_path.startswith("/") else raw_path
        return {"method": method, "path": _normalize_uri_params(path)}
    return {}


def _extract_scheduler_metadata(flow_elem: ET.Element) -> dict:
    for child in flow_elem:
        local = _local_tag(child.tag).lower()
        if local not in SCHEDULER_LOCAL_TAGS:
            continue
        for sub in child.iter():
            sub_local = _local_tag(sub.tag).lower()
            if sub_local == "cron":
                return {"cron": sub.get("expression", "")}
            if "fixed-frequency" in sub_local or sub_local == "fixedfrequency":
                return {"frequency": sub.get("frequency", ""), "timeUnit": sub.get("timeUnit", "")}
    return {}


def _get_flow_refs(flow_elem: ET.Element) -> list[str]:
    refs: list[str] = []
    for elem in flow_elem.iter(f"{{{MULE_CORE_NS}}}flow-ref"):
        name = elem.get("name")
        if name:
            refs.append(name)
    return refs


def _get_dwl_refs(flow_elem: ET.Element) -> list[str]:
    dwl_refs: list[str] = []
    for elem in flow_elem.iter():
        if _local_tag(elem.tag) in ("set-payload", "set-variable"):
            resource = elem.get("resource", "")
            if resource and resource.endswith(".dwl"):
                resource = resource.replace("classpath://", "").replace("classpath:/", "")
                dwl_refs.append(resource)
    return dwl_refs


def _resolve_dwl_path(resource: str) -> str:
    resource = resource.replace("classpath://", "").replace("classpath:/", "")
    if resource.startswith("src/"):
        full = resource
    else:
        full = f"{RESOURCES_PATH}{resource}"
    if any(full.startswith(p) for p in SKIP_PATHS):
        return ""
    return full


def _parse_flows_from_xml(content: str, xml_file: str) -> dict[str, dict]:
    _register_ns_from_content(content)
    flows: dict[str, dict] = {}
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        logger.warning("XML parse error in %s: %s", xml_file, exc)
        return flows

    for child in root:
        local = _local_tag(child.tag)
        if local not in ("flow", "sub-flow"):
            continue
        flow_name = child.get("name", "")
        if not flow_name:
            continue

        source_type = _detect_source_type(flow_name, child)
        if source_type == "endpoint":
            source_metadata = _extract_endpoint_metadata(flow_name, child)
        elif source_type == "scheduler":
            source_metadata = _extract_scheduler_metadata(child)
        elif source_type == "listener":
            source_metadata = _extract_listener_metadata(child)
        else:
            source_metadata = {}

        flows[flow_name] = {
            "flow_name": flow_name,
            "source_type": source_type,
            "source_metadata": source_metadata,
            "flow_references": _get_flow_refs(child),
            "dwl_references": _get_dwl_refs(child),
            "is_circular": False,
            "xml_file": xml_file,
            # Content fingerprint of this flow's serialized XML. The incremental
            # pipeline set-diffs these to detect exactly which flows changed —
            # formatting-only edits may still flip the hash (fail-open: extra
            # evaluation, never a missed change).
            "content_hash": hashlib.sha256(ET.tostring(child)).hexdigest(),
        }
    return flows


def _build_journeys(flow_dict: dict[str, dict]) -> list[dict]:
    journeys: list[dict] = []
    for flow_name, flow_info in flow_dict.items():
        if flow_info["source_type"] == "not a source":
            continue

        visited: set[str] = set()
        queue: list[str] = [flow_name]
        all_flows: list[str] = []

        while queue:
            current = queue.pop(0)
            if current in visited:
                if current in flow_dict:
                    flow_dict[current]["is_circular"] = True
                continue
            visited.add(current)
            if current in flow_dict:
                all_flows.append(current)
                for ref in flow_dict[current]["flow_references"]:
                    if ref not in visited:
                        queue.append(ref)
            # else: referenced flow not defined locally (shared library, external module) — skip silently

        distinct_xml_files = list({flow_dict[f]["xml_file"] for f in all_flows if f in flow_dict})
        distinct_dwl_files = list({dwl for f in all_flows if f in flow_dict for dwl in flow_dict[f]["dwl_references"]})

        journeys.append({
            "source_flow": flow_name,
            "source_type": flow_info["source_type"],
            "source_metadata": flow_info["source_metadata"],
            "all_flows_in_journey": all_flows,
            "distinct_xml_files": distinct_xml_files,
            "distinct_dwl_files": distinct_dwl_files,
        })
    return journeys


def _extract_flow_xml_block(content: str, flow_name: str) -> str | None:
    _register_ns_from_content(content)
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        logger.warning("XML parse error extracting flow '%s': %s", flow_name, exc)
        return None
    for child in root:
        if _local_tag(child.tag) in ("flow", "sub-flow") and child.get("name") == flow_name:
            return ET.tostring(child, encoding="unicode")
    return None


def _write_journey_doc(app_name: str, branch: str, content: str, first: bool) -> str:
    output_path = generated_doc_path(app_name, branch, "code-doc")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if first:
        output_path.write_text(content, encoding="utf-8")
    else:
        with output_path.open("a", encoding="utf-8") as f:
            f.write("\n\n---\n\n")
            f.write(content)
    return str(output_path)


# ── Main agent function ──────────────────────────────────────────────────────

def run_code_reader_agent(state: PipelineState) -> dict:
    app_name = state["app_name"]
    branch = state["branch"]
    owner = os.environ["GITHUB_OWNER"]
    token = os.environ["GITHUB_TOKEN"]
    errors: list[str] = []

    logger.info("[%s/%s] code_reader_agent starting", app_name, branch)

    # Step 1: List XML files under src/main/mule/
    xml_files = _list_mule_xml_files(owner, app_name, branch, token)
    if not xml_files:
        msg = f"No XML files found in src/main/mule/ for {app_name}@{branch}"
        logger.warning(msg)
        return {"code_doc_path": "", "errors": [msg]}

    logger.info("[%s/%s] Found %d XML file(s)", app_name, branch, len(xml_files))

    # Step 2: Parse all XML → build master flow dictionary
    flow_dict: dict[str, dict] = {}
    xml_cache: dict[str, str] = {}

    for xml_path in xml_files:
        content = _fetch_raw(owner, app_name, branch, token, xml_path)
        if content is None:
            errors.append(f"Could not fetch {xml_path}")
            continue
        xml_cache[xml_path] = content
        parsed = _parse_flows_from_xml(content, xml_path)
        flow_dict.update(parsed)
        logger.info("[%s/%s] Parsed %d flow(s) from %s", app_name, branch, len(parsed), xml_path)

    if not flow_dict:
        msg = f"No flows parsed from XML files for {app_name}@{branch}"
        return {"code_doc_path": "", "errors": errors + [msg]}

    # Step 3: Build journey list
    journeys = _build_journeys(flow_dict)
    logger.info("[%s/%s] Built %d source journey(s)", app_name, branch, len(journeys))

    if not journeys:
        msg = f"No endpoint or scheduler flows found for {app_name}@{branch}"
        return {"code_doc_path": "", "errors": errors + [msg]}

    # Step 4: Per journey → fetch content and call LLM
    llm = get_llm()
    output_path: str | None = None
    first_written = False

    for idx, journey in enumerate(journeys):
        source_flow = journey["source_flow"]
        logger.info("[%s/%s] Journey %d/%d: %s", app_name, branch, idx + 1, len(journeys), source_flow)

        # Collect flow XML blocks in journey order
        flow_blocks: list[str] = []
        for flow_name in journey["all_flows_in_journey"]:
            if flow_name not in flow_dict:
                errors.append(f"Flow '{flow_name}' not found in any parsed XML")
                continue
            xml_file = flow_dict[flow_name]["xml_file"]
            if xml_file not in xml_cache:
                c = _fetch_raw(owner, app_name, branch, token, xml_file)
                if c is None:
                    errors.append(f"Could not fetch {xml_file}")
                    continue
                xml_cache[xml_file] = c
            flow_xml = _extract_flow_xml_block(xml_cache[xml_file], flow_name)
            if flow_xml:
                flow_blocks.append(f"### Flow: `{flow_name}`\n```xml\n{flow_xml}\n```")
            else:
                errors.append(f"Could not extract XML block for flow '{flow_name}' from {xml_file}")

        # Collect DWL file contents
        dwl_sections: list[str] = []
        for dwl_ref in journey["distinct_dwl_files"]:
            full_path = _resolve_dwl_path(dwl_ref)
            if not full_path:
                errors.append(f"Skipped env DWL: {dwl_ref}")
                continue
            dwl_content = _fetch_raw(owner, app_name, branch, token, full_path)
            if dwl_content is None:
                errors.append(f"DWL file not found: {full_path}")
                continue
            dwl_sections.append(f"### DWL File: `{dwl_ref}`\n```dataweave\n{dwl_content}\n```")

        # Build human message
        meta = journey["source_metadata"]
        if journey["source_type"] == "endpoint":
            source_desc = (
                f"- Source Type: HTTP Endpoint\n"
                f"- Method: {meta.get('method', 'unknown')}\n"
                f"- Path: {meta.get('path', 'unknown')}"
            )
        elif journey["source_type"] == "scheduler":
            if "cron" in meta:
                source_desc = f"- Source Type: Scheduler (cron)\n- Cron Expression: {meta.get('cron', '')}"
            else:
                source_desc = (
                    f"- Source Type: Scheduler (fixed frequency)\n"
                    f"- Frequency: {meta.get('frequency', '')} {meta.get('timeUnit', '')}"
                )
        elif journey["source_type"] == "listener":
            source_desc = (
                f"- Source Type: Event Listener\n"
                f"- Connector: {meta.get('connector', 'unknown')}\n"
                f"- Source: {meta.get('source_name', 'unknown')}"
            )
        else:
            source_desc = f"- Source Type: {journey['source_type']}"

        sections: list[str] = [
            f"## Journey Metadata\n\n- Source Flow: `{source_flow}`\n{source_desc}",
            "## Flow XML Blocks (in execution order)\n\n"
            + ("\n\n".join(flow_blocks) if flow_blocks else "_(none extracted)_"),
        ]
        if dwl_sections:
            sections.append("## Referenced DataWeave Files\n\n" + "\n\n".join(dwl_sections))

        human_content = "\n\n".join(sections)

        try:
            response = llm.invoke([
                SystemMessage(content=CODE_READER_SYSTEM_PROMPT),
                HumanMessage(content=human_content),
            ])
            log_llm_usage(logger, response, f"code_reader/{app_name}/{branch}/journey_{idx + 1}")
            journey_doc: str = response.content
        except Exception as exc:
            errors.append(f"LLM call failed for journey '{source_flow}': {exc}")
            continue

        output_path = _write_journey_doc(app_name, branch, journey_doc, first=not first_written)
        first_written = True
        logger.info("[%s/%s] Journey doc written (%d chars)", app_name, branch, len(journey_doc))

    master_metadata = {"flows": flow_dict, "journeys": journeys}

    if output_path is None:
        return {"code_doc_path": "", "master_metadata": master_metadata, "errors": errors}

    logger.info("[%s/%s] code_reader_agent done → %s", app_name, branch, output_path)
    return {"code_doc_path": output_path, "master_metadata": master_metadata, "errors": errors}
