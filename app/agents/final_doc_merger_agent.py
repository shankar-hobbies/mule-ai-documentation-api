import logging
import re
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage

from app.agents.classifier_agent import _compute_journey_id
from app.agents.section_updater_agent import _journey_id_to_header, canonicalize_journey_headers
from app.agents.toc_builder import BANNED_SECTIONS, rebuild_toc, strip_sections
from app.graph.state import PipelineState
from app.validation import generated_doc_path
from llm.claude_client import get_llm, log_llm_usage

logger = logging.getLogger(__name__)

MERGER_SYSTEM_PROMPT = """You are a senior technical API documentation writer.
You will be given two documents about the same MuleSoft API:

1. RAML Documentation: Generated from the RAML specification.
   This represents the API contract — what the API is supposed to do.

2. Code Documentation: Generated from the actual MuleSoft XML flow code.
   This represents what the API actually does in implementation.

Generate a single comprehensive final API documentation in Markdown that:
- Merges both sources into one authoritative document
- Uses RAML doc as the primary source for API contract (endpoints, schemas, examples)
- Uses Code doc to enrich with implementation details
  (actual processing logic, downstream systems, transformations)
- Highlights any gaps found in RAML that are covered by code (e.g. scheduler jobs,
  internal flows with no RAML definition)
- Produces a complete developer-facing API reference

Structure the final document as:
1. API Overview
2. Authentication & Security
3. Endpoints (merged from both sources)
4. Scheduler Jobs (from code doc only)
5. Event Listeners (from code doc only — any non-HTTP, non-scheduler event-driven flows
   such as Anypoint MQ consumers, JMS listeners, SFTP listeners, etc.)
6. Examples
7. Downstream Systems & Integrations

Omit section 5 entirely if no event listener journeys are present.

Do NOT include a "Data Types & Schemas" section or a "Notes & Gaps" section
anywhere in the document. Do NOT compensate for their absence by expanding
other sections: keep every endpoint's ### Request and ### Response exactly as
concise as the endpoint template above describes — schema and example only,
never exhaustive field-by-field type definitions.

Do NOT number the ## section headers — write exactly "## API Overview",
never "## 1. API Overview". Section headers are matched programmatically by
later incremental updates, so their text must be stable across regenerations.

Write in clear technical language suitable for developer API documentation.
Format cleanly for Markdown rendering and SharePoint upload compatibility.
Do not add any preamble or commentary outside the documentation itself.

For each API endpoint journey, use EXACTLY this markdown structure:

## {HTTP_METHOD} {path}

### Description
Write 3-5 sentences covering:
- What this endpoint does in plain English
- What downstream systems it calls (use actual system names from the code)
- High-level data flow: what comes in, what happens, what goes out
Keep it meaningful and concise. Do not over-explain.

### Request
- HTTP method and full path
- Headers (if any)
- Query parameters (if any)
- URI parameters (if any)
- Request body schema and example

### Response
- Response codes with descriptions
- Response body schema and example

### Implementation
Concise flat numbered list of key processing steps — one short line per step.
For each downstream system call, state in the same step: system name, the key request
params/fields sent (name and source), and the key response fields used downstream.
Skip low-level detail (variable assignments, logger calls, trivial error wrapping).
Never embed tables or nested sub-lists inside a numbered step.

For each Scheduler Job journey, use EXACTLY this markdown structure:

## Scheduler:{flow name}

The ## header is "Scheduler:" followed by the flow name and nothing else
(e.g. "## Scheduler:order-sync-schedulerFlow") — no annotations, no
parentheses, never a prettified or humanized title.

### Description
Write 3-5 sentences covering:
- What this scheduler job does
- How frequently it runs (cron expression or fixed frequency)
- What downstream systems it interacts with
- High-level data flow

### Implementation
- Concise bullet per step — one line each
- For downstream system calls: system name, key params sent, key response fields used
- Mention error handling only if non-trivial

For each Event Listener journey, use EXACTLY this markdown structure:

## Listener:{flow name}

The ## header is "Listener:" followed by the flow name and nothing else
(e.g. "## Listener:order-events-consumerFlow") — no annotations, no
parentheses, never a prettified or humanized title.

### Description
Write 3-5 sentences covering:
- What this listener consumes (which connector and source queue/topic/channel)
- What downstream processing it triggers
- High-level data flow

### Implementation
- Concise bullet per step — one line each
- For downstream system calls: system name, key params sent, key response fields used
- Mention error handling only if non-trivial

IMPORTANT — use EXACTLY these header names (case-sensitive, no variations):
### Description
### Request
### Response
### Implementation

Scheduler jobs and Event Listeners do NOT have ### Request or ### Response sections.

Scheduler and Event Listener ## headers are matched programmatically by later
incremental updates — they must be exactly "Scheduler:{flow name}" or
"Listener:{flow name}", character for character."""


def _canonicalize_headers(final_doc: str, journeys: list[dict]) -> tuple[str, list[str]]:
    """Rewrite scheduler/listener headers to canonical 'Scheduler:{flow}' /
    'Listener:{flow}' form and report any journey whose section header is still
    missing afterwards (in a full generation every journey must have one)."""
    journey_ids = [
        _compute_journey_id(j)
        for j in journeys
        if j.get("source_type") in ("scheduler", "listener")
    ]
    final_doc, errors = canonicalize_journey_headers(final_doc, journey_ids)
    for jid in journey_ids:
        header = _journey_id_to_header(jid)
        if not re.search(rf"(?m)^##\s+{re.escape(header)}\s*$", final_doc):
            msg = f"section header '## {header}' missing from final doc for '{jid}'"
            logger.warning(msg)
            errors.append(msg)
    return final_doc, errors


def run_final_doc_merger(state: PipelineState) -> dict:
    app_name = state["app_name"]
    branch = state["branch"]
    errors: list[str] = []

    logger.info("[%s/%s] final_doc_merger starting", app_name, branch)

    raml_doc: str | None = None
    code_doc: str | None = None

    raml_path = state.get("raml_doc_path", "")
    if raml_path and Path(raml_path).exists():
        raml_doc = Path(raml_path).read_text(encoding="utf-8")
        logger.info("[%s/%s] Loaded RAML doc (%d chars)", app_name, branch, len(raml_doc))
    else:
        errors.append("RAML documentation not available")
        logger.warning("[%s/%s] RAML doc missing at '%s'", app_name, branch, raml_path)

    code_path = state.get("code_doc_path", "")
    if code_path and Path(code_path).exists():
        code_doc = Path(code_path).read_text(encoding="utf-8")
        logger.info("[%s/%s] Loaded code doc (%d chars)", app_name, branch, len(code_doc))
    else:
        errors.append("Code documentation not available")
        logger.warning("[%s/%s] Code doc missing at '%s'", app_name, branch, code_path)

    if raml_doc is None and code_doc is None:
        msg = "Neither RAML nor code documentation available; cannot produce final doc"
        return {"final_doc_path": "", "errors": [msg]}

    raml_section = f"# RAML Documentation\n\n{raml_doc}" if raml_doc else "# RAML Documentation\n\nNot available."
    code_section = f"# Code Documentation\n\n{code_doc}" if code_doc else "# Code Documentation\n\nNot available."
    human_content = f"{raml_section}\n\n---\n\n{code_section}"

    llm = get_llm()
    response = llm.invoke([
        SystemMessage(content=MERGER_SYSTEM_PROMPT),
        HumanMessage(content=human_content),
    ])
    log_llm_usage(logger, response, f"final_merger/{app_name}/{branch}")
    final_doc: str = response.content
    # Normalize headers deterministically: numbered '## 1. API Overview' style
    # varies between LLM runs and breaks the incremental pipeline's exact-match
    # section lookups.
    final_doc = re.sub(r"(?m)^##\s+\d+[.)]\s+", "## ", final_doc)
    # Banned app-level sections are removed deterministically even if the LLM
    # emits them despite the prompt.
    final_doc = strip_sections(final_doc, BANNED_SECTIONS)
    # Scheduler/listener headers must be canonical 'Scheduler:{flow}' /
    # 'Listener:{flow}' — the incremental pipeline's section lookups depend on it.
    final_doc, header_errors = _canonicalize_headers(
        final_doc, state.get("master_metadata", {}).get("journeys", [])
    )
    errors.extend(header_errors)
    # ToC is never left to the LLM — always rebuilt deterministically from the
    # actual section headers (consistent across full and incremental pipelines).
    final_doc = rebuild_toc(final_doc)

    output_path = generated_doc_path(app_name, branch, "final-doc")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(final_doc, encoding="utf-8")

    logger.info("[%s/%s] final_doc_merger done → %s (%d chars)", app_name, branch, output_path, len(final_doc))
    return {"final_doc_path": str(output_path), "errors": errors}
