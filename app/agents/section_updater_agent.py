import json
import logging
import os
import re

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.agents.classifier_agent import _compute_journey_id, _extract_json
from app.validation import generated_doc_path
from app.agents.code_reader_agent import (
    _build_journeys,
    _extract_flow_xml_block,
    _fetch_raw,
    _parse_flows_from_xml,
    _resolve_dwl_path,
)
from app.models.webhook_state import WebhookState
from llm.claude_client import get_llm, log_llm_usage

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

_VALID_SUBSECTIONS = {"description", "request", "response", "implementation"}

# App-level section names that act as boundaries between journey regions
_APP_LEVEL_BOUNDARIES = {
    "api overview", "authentication", "authentication & security",
    "endpoints", "scheduler jobs", "event listeners",
    "data types", "data types & schemas",
    "examples", "downstream systems", "downstream systems & integrations",
    "notes & gaps", "notes and gaps", "notes",
}

_UPDATE_SECTION_SYSTEM_PROMPT = """You are a MuleSoft API technical documentation writer.
Decide whether a code change requires updating the existing journey documentation.

You will receive:
- Diff patches for files relevant to this journey (may include XML, DataWeave, and/or RAML files)
- The current documentation section for this journey
- The full current flow XML blocks for the journey
- Any externalized DataWeave (.dwl) files
- Any RAML contract files that changed for this journey (if applicable)

You may receive RAML contract changes alongside code changes for this journey. Reconcile both —
the RAML defines the contract, the code defines the implementation. Update the documentation
section to reflect changes from both sources accurately.

In the ### Implementation section, write a concise flat numbered list — one short line per
step. For each downstream system call, state in the same step: system name, key request
params/fields sent (name and source), and key response fields used. Skip low-level detail
(variable assignments, logger calls, trivial error wrapping). Never use nested sub-lists
or embedded tables inside a numbered step.

Return ONLY valid JSON, no preamble, no markdown fences:

If the change has no documentation impact (cosmetic, comments, whitespace only):
{
  "doc_change_needed": false,
  "reason": "one-sentence explanation of why no change is needed",
  "updated_section": ""
}

If the change requires updating the documentation:
{
  "doc_change_needed": true,
  "reason": "one-sentence explanation of what changed",
  "updated_section": "## METHOD /path\\n\\n### Description\\n..."
}

When doc_change_needed is true: output the COMPLETE updated section in full, keeping the same
### subsection structure (### Description, ### Request, ### Response, ### Implementation).
Scheduler journeys have ### Description and ### Implementation only."""

_NEW_SECTION_SYSTEM_PROMPT = """You are a MuleSoft API technical documentation writer.
Generate documentation for a new MuleSoft journey to be added to an existing API reference.

The section MUST start with the journey header using EXACTLY this format:
- HTTP endpoint:   ## {METHOD} {path}          (e.g., ## POST /api/orders)
- Scheduler job:   ## {Job Name or Description}
- Event listener:  ## {Flow Name or Description}

Then include these subsections (case-sensitive, exact names):

### Description
3-5 sentences: what this endpoint/job/listener does, downstream systems called (use actual
names from the code), high-level data flow (in → process → out).

### Request  (HTTP endpoints only — omit for schedulers and event listeners)
HTTP method and full path, headers, query/URI params, request body schema + example.

### Response  (HTTP endpoints only — omit for schedulers and event listeners)
Response codes with descriptions, response body schema + example.

### Implementation
Concise flat numbered list — one short line per step. For each downstream system call,
state in the same step: system name, key request params/fields sent (name and source),
and key response fields used. Skip low-level detail (variable assignments, logger calls,
trivial error wrapping). Never use nested sub-lists or embedded tables.

Write in clear technical language for developer API documentation.
Format cleanly in Markdown. Output only the section — no preamble or commentary."""


# ── journey_id / header helpers ───────────────────────────────────────────────

def _journey_id_to_header(journey_id: str) -> str:
    """Section headers are the doc-side identity of a journey and are always
    derived mechanically from the journey_id — never chosen by an LLM:
    endpoints '## {METHOD} {path}', schedulers '## Scheduler:{flow name}',
    listeners '## Listener:{flow name}'."""
    if journey_id.startswith("scheduler:"):
        return f"Scheduler:{journey_id[len('scheduler:'):]}"
    if journey_id.startswith("listener:"):
        return f"Listener:{journey_id[len('listener:'):]}"
    colon = journey_id.find(":")
    if colon == -1:
        return journey_id
    return f"{journey_id[:colon]} {journey_id[colon + 1:]}"


def _find_journey_by_id(journey_id: str, journeys: list[dict]) -> dict | None:
    for j in journeys:
        if _compute_journey_id(j) == journey_id:
            return j
    return None


_STRUCTURAL_HEADERS = {
    "API Overview",
    "Authentication & Security",
    "Table of Contents",
    "Endpoints",
    "Scheduler Jobs",
    "Event Listeners",
    "Data Types & Schemas",
    "Examples",
    "Downstream Systems & Integrations",
    "Notes & Gaps",
}
_ENDPOINT_HEADER_RE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+/", re.IGNORECASE)


def canonicalize_journey_headers(content: str, journey_ids: list[str]) -> tuple[str, list[str]]:
    """Rewrite scheduler/listener '## ' headers to their canonical form
    ('## Scheduler:{flow}' / '## Listener:{flow}'), anchored on the flow name
    appearing anywhere in the header text. Handles legacy plain-flow-name
    headers, LLM-annotated headers ('...Flow (implied by code)') and prettified
    titles that still contain the flow name. Longest flow names claim headers
    first; zero or ambiguous matches are non-fatal errors, never guesses."""
    errors: list[str] = []
    targets = [
        (jid, jid.split(":", 1)[1], _journey_id_to_header(jid))
        for jid in journey_ids
        if jid.startswith(("scheduler:", "listener:")) and ":" in jid
    ]
    if not targets:
        return content, errors

    actual = re.findall(r"(?m)^##\s+(.+?)\s*$", content)
    expected_headers = {header for _, _, header in targets}
    candidates = [
        h for h in actual
        if h not in expected_headers
        and h not in _STRUCTURAL_HEADERS
        and not _ENDPOINT_HEADER_RE.match(h)
    ]

    for jid, flow_name, header in sorted(targets, key=lambda t: len(t[1]), reverse=True):
        if header in actual:
            continue
        hits = [c for c in candidates if flow_name in c]
        if len(hits) == 1:
            logger.info("Canonicalizing section header '## %s' -> '## %s'", hits[0], header)
            content = re.sub(
                rf"(?m)^##\s+{re.escape(hits[0])}\s*$", f"## {header}", content, count=1
            )
            candidates.remove(hits[0])
        elif len(hits) > 1:
            msg = f"header mismatch for '{jid}' — could not canonicalize (ambiguous: {hits})"
            logger.warning(msg)
            errors.append(msg)
    return content, errors


def _normalize_h2(raw: str) -> str:
    return re.sub(r"^\d+[.)]\s+", "", raw.strip()).lower()


def _ensure_section_header(section: str, header: str) -> str:
    """Guarantee a section starts with its exact '## {header}' line.

    _replace_section/_insert_section splice LLM-generated content verbatim;
    a reply missing (or reformatting) the header would silently erase the
    section header from the doc, making the section unfindable for every
    later incremental run."""
    expected = f"## {header}"
    text = section.strip()
    if text == expected or text.startswith(expected + "\n"):
        return text
    first_line, _, rest = text.partition("\n")
    if header.lower() in first_line.lower():
        # Header present but malformed (wrong level, bold, trailing text) — normalize
        return f"{expected}\n{rest}"
    return f"{expected}\n\n{text}"


# ── final-doc.md section manipulation ────────────────────────────────────────

def _read_section(content: str, journey_id: str) -> str | None:
    header = _journey_id_to_header(journey_id)
    start_marker = f"## {header}"
    if content.startswith(start_marker + "\n"):
        section_start = 0
    else:
        idx = content.find(f"\n{start_marker}\n")
        if idx == -1:
            idx = content.find(f"\n{start_marker}")
            if idx == -1:
                return None
        section_start = idx + 1
    next_h2 = content.find("\n## ", section_start + len(start_marker) + 1)
    end = next_h2 if next_h2 != -1 else len(content)
    return content[section_start:end].strip()


def _replace_section(content: str, journey_id: str, new_section: str) -> str:
    header = _journey_id_to_header(journey_id)
    start_marker = f"## {header}"
    if content.startswith(start_marker + "\n"):
        section_start = 0
    else:
        idx = content.find(f"\n{start_marker}\n")
        if idx == -1:
            idx = content.find(f"\n{start_marker}")
            if idx == -1:
                raise ValueError(f"Section '## {header}' not found in final-doc.md")
        section_start = idx + 1
    next_h2 = content.find("\n## ", section_start + len(start_marker) + 1)
    if section_start == 0:
        return (new_section + "\n" + content[next_h2:]) if next_h2 != -1 else new_section
    return (
        content[:section_start] + new_section + "\n" + content[next_h2:]
        if next_h2 != -1
        else content[:section_start] + new_section
    )


def _delete_section(content: str, journey_id: str) -> str:
    header = _journey_id_to_header(journey_id)
    start_marker = f"## {header}"
    if content.startswith(start_marker + "\n"):
        section_start = 0
    else:
        idx = content.find(f"\n{start_marker}\n")
        if idx == -1:
            idx = content.find(f"\n{start_marker}")
            if idx == -1:
                return content  # not found, return unchanged
        section_start = idx + 1
    next_h2 = content.find("\n## ", section_start + len(start_marker) + 1)
    if section_start == 0:
        return content[next_h2 + 1:] if next_h2 != -1 else ""
    if next_h2 != -1:
        return content[:section_start] + content[next_h2 + 1:]
    return content[:section_start].rstrip() + "\n"


def _find_boundary_pos(content: str, start: int, boundary_names: set) -> int:
    """Return the position of the first \\n## that matches any boundary name, after `start`."""
    for match in re.finditer(r'\n## ', content):
        pos = match.start()
        if pos <= start:
            continue
        line_end = content.find('\n', pos + 4)
        raw = content[pos + 4:line_end if line_end != -1 else len(content)]
        if _normalize_h2(raw) in boundary_names:
            return pos
    return len(content)


def _insert_section(content: str, new_section: str, journey_type: str) -> str:
    """Insert new_section into content just before the next app-level boundary."""
    if journey_type == "scheduler":
        anchor = {"scheduler jobs"}
        end_boundaries = _APP_LEVEL_BOUNDARIES - {"scheduler jobs", "endpoints"}
    elif journey_type == "listener":
        anchor = {"event listeners"}
        end_boundaries = _APP_LEVEL_BOUNDARIES - {"event listeners", "endpoints", "scheduler jobs"}
    else:
        anchor = {"endpoints"}
        end_boundaries = _APP_LEVEL_BOUNDARIES - {"endpoints"}

    anchor_pos = _find_boundary_pos(content, -1, anchor)
    insert_pos = _find_boundary_pos(content, anchor_pos, end_boundaries)

    before = content[:insert_pos].rstrip()
    after = content[insert_pos:]
    return before + "\n\n" + new_section.strip() + "\n" + after


# ── Section schema contract ──────────────────────────────────────────────────

_REQUIRED_SUBSECTIONS = {
    "endpoint": ("Description", "Request", "Response", "Implementation"),
    "scheduler": ("Description", "Implementation"),
    "listener": ("Description", "Implementation"),
}


def _missing_subsections(section: str, journey_type: str) -> list[str]:
    required = _REQUIRED_SUBSECTIONS.get(journey_type, ("Description",))
    return [name for name in required if f"### {name}" not in section]


async def _enforce_section_schema(
    llm, base_messages: list, section: str, journey_type: str, header: str, label: str,
) -> tuple[str, str | None]:
    """Validate a generated section against the fixed template (exact '##'
    header + required '###' subsections). On a violation, one corrective
    re-ask; if still malformed, keep the original and surface a non-fatal
    error. Keeps full and incremental outputs structurally interchangeable."""
    missing = _missing_subsections(section, journey_type)
    if not missing:
        return section, None
    required = ", ".join(f"### {n}" for n in _REQUIRED_SUBSECTIONS.get(journey_type, ("Description",)))
    logger.warning("[%s] Section missing subsection heading(s) %s — one corrective retry", label, missing)
    retry = await llm.ainvoke(base_messages + [
        AIMessage(content=section),
        HumanMessage(content=(
            f"Your section is missing required subsection heading(s): "
            f"{', '.join('### ' + m for m in missing)}.\n"
            f"Reply with ONLY the complete corrected markdown section, starting with '## {header}', "
            f"containing exactly these '###' subsections in order: {required}. No preamble, no commentary."
        )),
    ])
    log_llm_usage(logger, retry, f"section_schema_retry/{label}")
    fixed = _ensure_section_header(retry.content.strip(), header)
    still = _missing_subsections(fixed, journey_type)
    if still:
        return section, f"Section for '{label}' still missing subsections after retry: {still}"
    return fixed, None


def _gather_raml_contract(
    app_name: str, ref: str, journey: dict, raml_master_info: dict, owner: str, token: str,
) -> tuple[str | None, list[str]]:
    """Fetch the RAML files backing this endpoint (from raml_master_info) so a
    new journey's request/response schemas come from the contract instead of
    being inferred from DataWeave transforms — even on code-only commits."""
    from app.agents.worklist_builder import _fetch_with_retry

    meta = journey.get("source_metadata", {})
    method = str(meta.get("method", "")).upper()
    path = meta.get("path", "")
    errors: list[str] = []
    for endpoint in (raml_master_info or {}).get("endpoints", []):
        if str(endpoint.get("method", "")).upper() != method or endpoint.get("path", "") != path:
            continue
        parts: list[str] = []
        for raml_file in endpoint.get("raml_files_involved", []):
            content = _fetch_with_retry(owner, app_name, ref, token, raml_file)
            if content is None:
                errors.append(f"Could not fetch RAML file {raml_file} for new-journey context")
                continue
            parts.append(f"--- {raml_file} ---\n{content}")
        if parts:
            section = (
                "--- RAML contract for "
                f"{method} {path} (authoritative for request/response schemas) ---\n\n"
                + "\n\n".join(parts)
            )
            return section, errors
        return None, errors
    return None, errors


# ── Batched section writer ────────────────────────────────────────────────────
#
# One LLM request documents all new + modified journeys of a commit together
# (chunked at _BATCH_SIZE): the commit diff is sent once, each journey entry
# carries only its relevant flow XML blocks, its current doc section (modified)
# or RAML contract (new endpoints). Removed journeys never reach the LLM.

_BATCH_SIZE = 5

_BATCH_SECTION_SYSTEM_PROMPT = """You maintain a MuleSoft API reference document. You will receive:

1. COMMIT DIFFS — the raw GitHub diff of one commit.
2. FLOW XML BLOCKS — the current source of every flow relevant to the journeys listed below.
3. RAML CONTRACTS — contract excerpts for new endpoints (authoritative for request/response schemas).
4. JOURNEYS — a JSON array. Each entry has:
   - "type": "new" (no documentation exists yet) or "modified" (current_doc_section holds today's docs)
   - "journey_id", "section_header", "journey_info"
   - "current_doc_section": the existing markdown section (null for new journeys)

For EACH journey, produce its complete markdown documentation section:
- The section MUST start with exactly "## {section_header}" from the entry.
- Endpoint sections MUST contain exactly these subsections in order:
  ### Description, ### Request, ### Response, ### Implementation
- Scheduler and listener sections MUST contain: ### Description, ### Implementation
- ### Implementation: a concise flat numbered list — one short line per step. For each
  downstream system call, state in the same step: system name, key request params/fields
  sent (name and source), and key response fields used. Skip low-level detail (variable
  assignments, logger calls, trivial error wrapping). Never use nested sub-lists or
  embedded tables inside a numbered step.
- For "modified" journeys: start from current_doc_section and change ONLY what the diff
  and flow XML require. If the code change does not affect the documented behavior,
  return exactly "no_change" for that journey.
- For "new" journeys: write the full section from the flow XML, using the RAML contract
  (when provided) as the authoritative source for request/response schemas and examples.
- Never invent fields, systems, or behavior not visible in the provided XML/RAML/diff.

Return ONLY valid JSON (no markdown fences, no preamble):
{"<journey_id>": "<full markdown section>" or "no_change", ...}
Every journey in the input MUST appear as a key in the output."""


def _gather_flow_blocks(
    journeys: list[dict], flow_dict: dict, file_cache: dict[str, str],
    app_name: str, ref: str, owner: str, token: str,
) -> tuple[str, str, list[str]]:
    """Collect the XML block of every flow relevant to the batch (each flow
    once, across all journeys) plus referenced DWL files. Uses the worklist's
    fetched files first; extra files are fetched at the same commit ref with
    retries. Returns (flow_blocks_text, dwl_text, errors)."""
    from app.agents.worklist_builder import _fetch_with_retry

    errors: list[str] = []
    seen_flows: list[str] = []
    for journey in journeys:
        for flow_name in journey.get("all_flows_in_journey", []):
            if flow_name not in seen_flows and flow_name in flow_dict:
                seen_flows.append(flow_name)

    blocks: list[str] = []
    for flow_name in seen_flows:
        xml_file = flow_dict[flow_name].get("xml_file", "")
        if xml_file not in file_cache:
            content = _fetch_with_retry(owner, app_name, ref, token, xml_file)
            if content is None:
                errors.append(f"Could not fetch {xml_file} for flow '{flow_name}'")
                continue
            file_cache[xml_file] = content
        block = _extract_flow_xml_block(file_cache[xml_file], flow_name)
        if block:
            blocks.append(f"--- flow: {flow_name} (from {xml_file}) ---\n```xml\n{block}\n```")
        else:
            errors.append(f"Flow '{flow_name}' XML block not found in {xml_file}")

    dwl_parts: list[str] = []
    seen_dwl: set[str] = set()
    for journey in journeys:
        for dwl_ref in journey.get("distinct_dwl_files", []):
            if dwl_ref in seen_dwl:
                continue
            seen_dwl.add(dwl_ref)
            full_path = _resolve_dwl_path(dwl_ref)
            if not full_path:
                continue
            dwl_content = _fetch_with_retry(owner, app_name, ref, token, full_path)
            if dwl_content is None:
                errors.append(f"DWL not found: {full_path}")
                continue
            dwl_parts.append(f"--- DWL: {dwl_ref} ---\n```dataweave\n{dwl_content}\n```")

    return "\n\n".join(blocks), "\n\n".join(dwl_parts), errors


async def _run_batch(
    llm, diffs: list[dict], entries: list[dict], flow_blocks: str, dwl_text: str,
    raml_contracts: str, label: str,
) -> tuple[dict, list[str]]:
    """One batched LLM call → {journey_id: section_markdown | 'no_change'}.
    One retry on unparseable JSON. Returns (results, errors)."""
    errors: list[str] = []
    payload_entries = [
        {k: e[k] for k in ("type", "journey_id", "section_header", "journey_info", "current_doc_section")}
        for e in entries
    ]
    human_content = (
        "COMMIT DIFFS:\n\n" + json.dumps(diffs, indent=2)
        + "\n\nFLOW XML BLOCKS:\n\n" + (flow_blocks or "(none)")
        + ("\n\nREFERENCED DWL FILES:\n\n" + dwl_text if dwl_text else "")
        + ("\n\nRAML CONTRACTS:\n\n" + raml_contracts if raml_contracts else "")
        + "\n\nJOURNEYS:\n\n" + json.dumps(payload_entries, indent=2)
    )
    messages = [SystemMessage(content=_BATCH_SECTION_SYSTEM_PROMPT), HumanMessage(content=human_content)]

    for attempt in ("first", "retry"):
        response = await llm.ainvoke(messages)
        log_llm_usage(logger, response, f"batch_sections/{label}/{attempt}")
        try:
            results = json.loads(_extract_json(response.content))
            if isinstance(results, dict):
                return results, errors
            raise ValueError(f"expected JSON object, got {type(results).__name__}")
        except Exception as exc:
            logger.warning("[%s] Batch response parse failed on %s attempt: %s", label, attempt, exc)
            if attempt == "retry":
                errors.append(f"batch section response unparseable after retry: {exc}")
    return {}, errors


async def write_sections(state: WebhookState) -> dict:
    """Deterministic doc mutation for the computed worklist:
    1. Delete removed journeys' sections (no LLM).
    2. Batch-write new + modified sections (LLM writes prose only).
    3. Rebuild the ToC deterministically."""
    from app.agents.toc_builder import BANNED_SECTIONS, rebuild_toc, strip_sections

    app_name = state["app_name"]
    branch = state["branch"]
    commit_sha = state.get("commit_sha", "") or branch
    diffs = state.get("diffs", [])
    modified_ids: list[str] = state.get("journeys_to_update", [])
    removed_ids: list[str] = state.get("journeys_to_delete", [])
    new_journeys: list[dict] = state.get("new_journeys", [])
    computed_journeys: list[dict] = state.get("computed_journeys", [])
    flow_dict: dict = state.get("computed_flows") or {}
    raml_master_info = state.get("raml_master_info") or {}
    file_cache: dict[str, str] = dict(state.get("fetched_files", {}))

    owner = os.environ["GITHUB_OWNER"]
    token = os.environ["GITHUB_TOKEN"]

    final_doc_path = generated_doc_path(app_name, branch, "final-doc")
    if not final_doc_path.exists():
        msg = f"final-doc.md not found at {final_doc_path} — run /generate-docs first"
        logger.warning("[%s/%s] %s", app_name, branch, msg)
        return {"errors": [msg]}

    errors: list[str] = []
    doc_content = final_doc_path.read_text(encoding="utf-8")

    # ── 0. Canonicalize headers before any lookup ─────────────────────────────
    # Heals docs whose scheduler/listener headers predate the canonical
    # 'Scheduler:{flow}' / 'Listener:{flow}' form (plain or annotated names).
    all_worklist_ids = modified_ids + removed_ids + [_compute_journey_id(j) for j in new_journeys]
    doc_content, canon_errors = canonicalize_journey_headers(doc_content, all_worklist_ids)
    errors.extend(canon_errors)

    # ── 1. Deterministic deletions ────────────────────────────────────────────
    for journey_id in removed_ids:
        doc_content = _delete_section(doc_content, journey_id)
        logger.info("[%s/%s] Section deleted (journey removed): %s", app_name, branch, journey_id)

    # ── 2. Build batch entries ────────────────────────────────────────────────
    journeys_by_id = {_compute_journey_id(j): j for j in computed_journeys}
    entries: list[dict] = []
    for jid in modified_ids:
        journey = journeys_by_id.get(jid)
        if journey is None:
            errors.append(f"modified journey '{jid}' not found in computed journeys — skipped")
            continue
        entries.append({
            "type": "modified",
            "journey_id": jid,
            "section_header": _journey_id_to_header(jid),
            "journey_info": journey,
            "current_doc_section": _read_section(doc_content, jid),
            "_journey": journey,
        })
    seen_new: set[str] = set()
    for journey in new_journeys:
        jid = _compute_journey_id(journey)
        if jid in seen_new or jid in {e["journey_id"] for e in entries}:
            continue
        seen_new.add(jid)
        entries.append({
            "type": "new",
            "journey_id": jid,
            "section_header": _journey_id_to_header(jid),
            "journey_info": journey,
            "current_doc_section": None,
            "_journey": journey,
        })

    updated: list[str] = []
    added: list[str] = []
    added_ids: list[str] = []

    # ── 3. Batched LLM writing (chunked), per-entry validation + fallback ────
    if entries:
        llm = get_llm()
        for chunk_start in range(0, len(entries), _BATCH_SIZE):
            chunk = entries[chunk_start:chunk_start + _BATCH_SIZE]
            chunk_journeys = [e["_journey"] for e in chunk]
            flow_blocks, dwl_text, gather_errors = _gather_flow_blocks(
                chunk_journeys, flow_dict, file_cache, app_name, commit_sha, owner, token
            )
            errors.extend(gather_errors)

            raml_parts: list[str] = []
            for e in chunk:
                if e["type"] == "new" and e["_journey"].get("source_type") == "endpoint":
                    raml_section, raml_errors = _gather_raml_contract(
                        app_name, commit_sha, e["_journey"], raml_master_info, owner, token
                    )
                    errors.extend(raml_errors)
                    if raml_section:
                        raml_parts.append(raml_section)
            raml_contracts = "\n\n".join(raml_parts)

            label = f"{app_name}/{branch}/chunk{chunk_start // _BATCH_SIZE + 1}"
            results, batch_errors = await _run_batch(
                llm, diffs, chunk, flow_blocks, dwl_text, raml_contracts, label
            )
            errors.extend(batch_errors)

            for e in chunk:
                jid = e["journey_id"]
                header = e["section_header"]
                jtype = e["_journey"].get("source_type", "endpoint")
                section = results.get(jid)

                if section is None or (isinstance(section, str) and not section.strip()):
                    # Entry missing from batch response — per-entry fallback call
                    logger.warning("[%s/%s] No batch result for %s — single-entry fallback", app_name, branch, jid)
                    solo, solo_errors = await _run_batch(
                        llm, diffs, [e], flow_blocks, dwl_text, raml_contracts, f"{label}/solo/{jid}"
                    )
                    errors.extend(solo_errors)
                    section = solo.get(jid)

                if section is None or (isinstance(section, str) and not section.strip()):
                    errors.append(f"No section produced for '{jid}' — left unchanged")
                    continue
                if isinstance(section, str) and section.strip().lower() == "no_change":
                    logger.info("[%s/%s] No doc change needed for %s", app_name, branch, jid)
                    continue

                section = _ensure_section_header(str(section).strip(), header)
                section, schema_err = await _enforce_section_schema(
                    llm, [], section, jtype, header, f"{app_name}/{branch}/{jid}"
                )
                if schema_err:
                    errors.append(schema_err)

                if _read_section(doc_content, jid) is not None:
                    doc_content = _replace_section(doc_content, jid, section)
                    if e["type"] == "modified":
                        updated.append(jid)
                        logger.info("[%s/%s] Section updated: %s", app_name, branch, jid)
                    else:
                        # duplicate guard for "new": replace, never insert a twin
                        added.append(e["_journey"].get("source_flow", jid))
                        added_ids.append(jid)
                        logger.warning("[%s/%s] Section for new journey %s already existed — replaced", app_name, branch, jid)
                else:
                    doc_content = _insert_section(doc_content, section, jtype)
                    if e["type"] == "new":
                        added.append(e["_journey"].get("source_flow", jid))
                        added_ids.append(jid)
                        logger.info("[%s/%s] New section inserted: %s", app_name, branch, jid)
                    else:
                        updated.append(jid)
                        logger.warning("[%s/%s] Modified journey %s had no existing section — inserted", app_name, branch, jid)

    # ── 4. Deterministic banned-section strip + ToC + single write ───────────
    doc_content = strip_sections(doc_content, BANNED_SECTIONS)
    doc_content = rebuild_toc(doc_content)
    final_doc_path.write_text(doc_content, encoding="utf-8")

    return {
        "journeys_updated": updated,
        "new_journeys_added": added,
        "new_journey_ids": added_ids,
        "errors": errors,
    }
