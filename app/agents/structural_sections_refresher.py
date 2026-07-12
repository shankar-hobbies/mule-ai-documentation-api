import json
import logging
import re

from langchain_core.messages import HumanMessage, SystemMessage

from app.agents.classifier_agent import _extract_json
from app.agents.section_updater_agent import _ensure_section_header, _journey_id_to_header
from app.agents.toc_builder import BANNED_SECTIONS, rebuild_toc, strip_sections
from app.models.webhook_state import WebhookState
from app.validation import generated_doc_path
from llm.claude_client import get_llm, log_llm_usage

logger = logging.getLogger(__name__)

_STRUCTURAL_SYSTEM_PROMPT = """You are a technical documentation writer maintaining an API reference document.

You will receive:
1. Two structural sections of the document in their current state
2. Details of newly ADDED journeys (journey_id and full section content)
3. A list of DELETED journey IDs

Update each structural section to accurately reflect the changes. Rules per section:

Examples:
- Add a concise worked example (HTTP request + response) for each new journey
- Remove example blocks whose endpoint was deleted
- Keep all other examples unchanged

Downstream Systems & Integrations:
- Update "Used By" columns in all tables to remove deleted journeys and add new ones
- Do not remove systems (they may still serve other endpoints)
- Add new systems or stored procedures introduced by new journeys

Return ONLY valid JSON, no preamble, no markdown fences:
{
  "examples": "## Examples\\n\\n...",
  "downstream_systems": "## Downstream Systems & Integrations\\n\\n..."
}"""


# ── ToC helpers ────────────────────────────────────────────────────────────────

def _to_anchor(header: str) -> str:
    return "#" + header.lower().replace("/", "").replace(" ", "-")


def _journey_id_to_toc_line(journey_id: str) -> str:
    header = _journey_id_to_header(journey_id)
    anchor = _to_anchor(header)
    return f"   - [{header}]({anchor})"


def _is_scheduler(journey_id: str) -> bool:
    return journey_id.startswith("scheduler:")


def _is_listener(journey_id: str) -> bool:
    return journey_id.startswith("listener:")


def _update_toc(content: str, added_ids: list[str], deleted_ids: list[str]) -> str:
    toc_start = content.find("\n## Table of Contents\n")
    if toc_start == -1:
        logger.warning("Table of Contents section not found — skipping ToC update")
        return content

    # Find the boundary of the ToC block (next ## section after it)
    toc_body_start = toc_start + len("\n## Table of Contents\n")
    next_section = content.find("\n## ", toc_body_start)
    toc_end = next_section if next_section != -1 else len(content)

    toc_block = content[toc_start:toc_end]
    lines = toc_block.split("\n")

    # Build set of anchors to delete
    deleted_anchors: set[str] = set()
    for jid in deleted_ids:
        deleted_anchors.add(_to_anchor(_journey_id_to_header(jid)))

    # Remove deleted entries
    filtered: list[str] = []
    for line in lines:
        anchor_match = re.search(r'\(#([^)]+)\)', line)
        if anchor_match and f"#{anchor_match.group(1)}" in deleted_anchors:
            continue
        filtered.append(line)

    # Add new entries in the right place
    def _insert_before_pattern(lines: list[str], new_lines: list[str], pattern: str) -> list[str]:
        """Insert new_lines immediately before the first line matching pattern."""
        result = []
        inserted = False
        for line in lines:
            if not inserted and re.match(pattern, line):
                result.extend(new_lines)
                inserted = True
            result.append(line)
        if not inserted:
            result.extend(new_lines)
        return result

    endpoint_ids = [jid for jid in added_ids if not _is_scheduler(jid) and not _is_listener(jid)]
    scheduler_ids = [jid for jid in added_ids if _is_scheduler(jid)]
    listener_ids = [jid for jid in added_ids if _is_listener(jid)]

    if endpoint_ids:
        new_toc_lines = [_journey_id_to_toc_line(jid) for jid in endpoint_ids]
        # Insert before the first top-level numbered item after [Endpoints]
        filtered = _insert_before_pattern(
            filtered,
            new_toc_lines,
            r"^\d+\. \[(?!Endpoints)(?!API Overview)(?!Authentication)",
        )

    if scheduler_ids:
        new_toc_lines = [_journey_id_to_toc_line(jid) for jid in scheduler_ids]
        # Insert after the "Scheduler Jobs" numbered line
        result: list[str] = []
        inserted = False
        for line in filtered:
            result.append(line)
            if not inserted and re.match(r"^\d+\. \[Scheduler Jobs\]", line):
                result.extend(new_toc_lines)
                inserted = True
        filtered = result

    if listener_ids:
        new_toc_lines = [_journey_id_to_toc_line(jid) for jid in listener_ids]
        # Insert after the "Event Listeners" numbered line
        result = []
        inserted = False
        for line in filtered:
            result.append(line)
            if not inserted and re.match(r"^\d+\. \[Event Listeners\]", line):
                result.extend(new_toc_lines)
                inserted = True
        filtered = result

    new_toc_block = "\n".join(filtered)
    return content[:toc_start] + new_toc_block + content[toc_end:]


# ── Section extraction / replacement ──────────────────────────────────────────

def _extract_named_section(content: str, header: str) -> str | None:
    marker = f"## {header}"
    if content.startswith(marker + "\n"):
        start = 0
    else:
        idx = content.find(f"\n{marker}\n")
        if idx == -1:
            idx = content.find(f"\n{marker}")
            if idx == -1:
                return None
        start = idx + 1
    next_h2 = content.find("\n## ", start + len(marker) + 1)
    end = next_h2 if next_h2 != -1 else len(content)
    return content[start:end].strip()


def _replace_named_section(content: str, header: str, new_section: str) -> str:
    marker = f"## {header}"
    if content.startswith(marker + "\n"):
        start = 0
    else:
        idx = content.find(f"\n{marker}\n")
        if idx == -1:
            idx = content.find(f"\n{marker}")
            if idx == -1:
                logger.warning("Section '## %s' not found — cannot replace", header)
                return content
        start = idx + 1
    next_h2 = content.find("\n## ", start + len(marker) + 1)
    new_section = new_section.strip()
    if start == 0:
        return (new_section + "\n" + content[next_h2:]) if next_h2 != -1 else new_section
    return (
        content[:start] + new_section + "\n" + content[next_h2:]
        if next_h2 != -1
        else content[:start] + new_section
    )


# ── LLM response parser ───────────────────────────────────────────────────────

_SECTION_KEYS = ("examples", "downstream_systems")
_SECTION_HEADERS = {
    "examples": "Examples",
    "downstream_systems": "Downstream Systems & Integrations",
}


def _parse_structural_response(text: str) -> dict:
    raw = json.loads(_extract_json(text))
    return {k: raw.get(k, "").strip() for k in _SECTION_KEYS}


# ── Main node ─────────────────────────────────────────────────────────────────

async def refresh_structural_sections(state: WebhookState) -> dict:
    app_name = state["app_name"]
    branch = state["branch"]
    new_journey_ids: list[str] = state.get("new_journey_ids", [])
    journeys_to_delete: list[str] = state.get("journeys_to_delete", [])

    if not new_journey_ids and not journeys_to_delete:
        logger.info("[%s/%s] refresh_structural_sections: no structural changes — skipping", app_name, branch)
        return {"errors": []}

    logger.info(
        "[%s/%s] refresh_structural_sections: %d added, %d deleted",
        app_name, branch, len(new_journey_ids), len(journeys_to_delete),
    )

    final_doc_path = generated_doc_path(app_name, branch, "final-doc")
    if not final_doc_path.exists():
        msg = f"final-doc.md not found at {final_doc_path} — structural sections not updated"
        logger.warning("[%s/%s] %s", app_name, branch, msg)
        return {"errors": [msg]}

    errors: list[str] = []
    content = final_doc_path.read_text(encoding="utf-8")

    # ── 1. Strip banned sections + rebuild ToC deterministically ─────────────
    # (heals docs generated before these sections were removed from the schema)
    content = strip_sections(content, BANNED_SECTIONS)
    content = rebuild_toc(content)
    final_doc_path.write_text(content, encoding="utf-8")
    logger.info("[%s/%s] Banned sections stripped, ToC rebuilt", app_name, branch)

    # ── 2. Extract current structural sections ────────────────────────────────
    current_sections: dict[str, str] = {}
    for key, header in _SECTION_HEADERS.items():
        section = _extract_named_section(content, header)
        if section is None:
            logger.warning("[%s/%s] Section '## %s' not found in doc", app_name, branch, header)
            current_sections[key] = f"## {header}\n\n_(section not found)_"
        else:
            current_sections[key] = section

    # ── 3. Gather added journey section content for LLM context ───────────────
    added_context_parts: list[str] = []
    for jid in new_journey_ids:
        section_content = _extract_named_section(content, _journey_id_to_header(jid))
        if section_content:
            added_context_parts.append(f"### Added journey: {jid}\n\n{section_content}")
        else:
            logger.warning("[%s/%s] Could not find section for new journey %s in doc", app_name, branch, jid)

    added_context = "\n\n".join(added_context_parts) if added_context_parts else "(none)"
    deleted_context = json.dumps(journeys_to_delete) if journeys_to_delete else "(none)"

    # ── 4. Single LLM call to refresh both structural sections ───────────────
    human_content = (
        f"ADDED JOURNEYS:\n\n{added_context}\n\n"
        f"DELETED JOURNEY IDs:\n\n{deleted_context}\n\n"
        f"CURRENT SECTIONS TO UPDATE:\n\n"
        + "\n\n---\n\n".join(f"{current_sections[k]}" for k in _SECTION_KEYS)
    )

    llm = get_llm()
    messages = [SystemMessage(content=_STRUCTURAL_SYSTEM_PROMPT), HumanMessage(content=human_content)]

    try:
        response = await llm.ainvoke(messages)
        log_llm_usage(logger, response, f"structural_refresh/{app_name}/{branch}")
        updated = _parse_structural_response(response.content)
    except Exception as exc:
        logger.warning("[%s/%s] structural_refresh LLM/parse failed (%s), retrying", app_name, branch, exc)
        try:
            response2 = await llm.ainvoke(messages)
            log_llm_usage(logger, response2, f"structural_refresh_retry/{app_name}/{branch}")
            updated = _parse_structural_response(response2.content)
        except Exception as exc2:
            msg = f"structural_refresh LLM failed after retry: {exc2}"
            logger.warning("[%s/%s] %s", app_name, branch, msg)
            errors.append(msg)
            return {"errors": errors}

    # ── 5. Splice updated sections back into doc ──────────────────────────────
    content = final_doc_path.read_text(encoding="utf-8")
    for key, header in _SECTION_HEADERS.items():
        new_section_text = updated.get(key, "").strip()
        if not new_section_text:
            logger.warning("[%s/%s] LLM returned empty content for section '%s' — skipping", app_name, branch, header)
            continue
        new_section_text = _ensure_section_header(new_section_text, header)
        content = _replace_named_section(content, header, new_section_text)
        logger.info("[%s/%s] Structural section updated: ## %s", app_name, branch, header)

    final_doc_path.write_text(content, encoding="utf-8")
    logger.info("[%s/%s] refresh_structural_sections complete", app_name, branch)
    return {"errors": errors}
