"""Deterministic Table of Contents builder for final-doc.md.

The ToC is never left to the LLM (which sometimes emitted it, sometimes not,
sometimes numbered). Both pipelines call ``rebuild_toc`` after the document
body is final: it scans the actual ``## `` headers, groups journey sections
under their app-level parents (Endpoints / Scheduler Jobs / Event Listeners),
and replaces (or inserts) the ``## Table of Contents`` section.
"""

import re
from collections.abc import Iterable

_TOC_HEADER = "## Table of Contents"

# App-level sections that must never appear in the final document; both
# pipelines strip them deterministically before rebuilding the ToC.
BANNED_SECTIONS = ("Data Types & Schemas", "Notes & Gaps")


def strip_sections(content: str, headers: Iterable[str]) -> str:
    """Delete each '## {header}' section (header line through the next '## '
    or end of document)."""
    for header in headers:
        pattern = rf"(?ms)^##\s+{re.escape(header)}\s*$.*?(?=^##\s|\Z)"
        content = re.sub(pattern, "", content)
    return content

# App-level sections in canonical order; journey sections appear indented
# under the *_parent_* sections they follow in the document.
_PARENT_SECTIONS = {"endpoints", "scheduler jobs", "event listeners"}


def _slug(header: str) -> str:
    """GitHub-style anchor slug: lowercase, drop non-alphanumerics except
    spaces/hyphens, spaces to hyphens ('GET /patient/x' -> 'get-patientx')."""
    s = header.strip().lower()
    s = re.sub(r"[^a-z0-9 \-]", "", s)
    return s.replace(" ", "-")


def _h2_headers(content: str) -> list[str]:
    headers: list[str] = []
    for line in content.splitlines():
        if line.startswith("## "):
            headers.append(line[3:].strip())
    return headers


def build_toc(content: str) -> str:
    """Build the ToC block (including its '## Table of Contents' header)."""
    lines: list[str] = [_TOC_HEADER, ""]
    number = 0
    in_parent = False
    for header in _h2_headers(content):
        if header.lower() == "table of contents":
            continue
        normalized = re.sub(r"^\d+[.)]\s+", "", header).strip().lower()
        if normalized in _PARENT_SECTIONS:
            number += 1
            lines.append(f"{number}. [{header}](#{_slug(header)})")
            in_parent = True
        elif in_parent and normalized not in _PARENT_SECTIONS and not _is_app_level(normalized):
            lines.append(f"   - [{header}](#{_slug(header)})")
        else:
            number += 1
            lines.append(f"{number}. [{header}](#{_slug(header)})")
            in_parent = False
    return "\n".join(lines)


_APP_LEVEL = {
    "api overview", "authentication", "authentication & security",
    "endpoints", "scheduler jobs", "event listeners",
    "data types", "data types & schemas", "examples",
    "downstream systems", "downstream systems & integrations",
    "notes & gaps", "notes and gaps", "notes",
}


def _is_app_level(normalized_header: str) -> bool:
    return normalized_header in _APP_LEVEL


def rebuild_toc(content: str) -> str:
    """Replace the existing ToC section with a freshly built one, or insert it
    right after the document preamble (before the first '## ') if absent."""
    toc = build_toc(content)

    # Remove an existing ToC section (from its header to the next '## ')
    idx = content.find(f"\n{_TOC_HEADER}")
    if content.startswith(_TOC_HEADER):
        idx = 0
    if idx != -1:
        start = idx + 1 if idx > 0 else 0
        next_h2 = content.find("\n## ", start + len(_TOC_HEADER))
        if next_h2 == -1:
            return content[:start].rstrip() + "\n\n" + toc + "\n"
        return content[:start] + toc + "\n" + content[next_h2:]

    # No ToC yet — insert before the first '## '
    first_h2 = content.find("\n## ")
    if first_h2 == -1:
        return content.rstrip() + "\n\n" + toc + "\n"
    return content[:first_h2].rstrip() + "\n\n" + toc + "\n" + content[first_h2:]
