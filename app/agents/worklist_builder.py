"""Deterministic work-list computation for the incremental pipeline.

Replaces the LLM classifier: re-parses the changed XML files (fetched at the
commit SHA, with retries), rebuilds the flow dictionary and journeys with the
same deterministic code the full pipeline uses, and set-diffs old vs new
master info:

    journey in old, not in new              -> removed  (delete its section)
    journey in new, not in old              -> added    (generate its section)
    journey in both, member flow hash/DWL/  -> modified (rewrite its section)
      RAML/membership changed
    everything else                         -> untouched (zero processing)

FAIL-SAFE CONTRACT: the fetched files are the source of truth. If any changed
file cannot be fetched (after retries) or parses to zero flows where the old
master info had flows, the worklist ABORTS: no deletions, no updates, no
computed state — the run ends with the error recorded and nothing modified.
A plausibility guard additionally aborts on implausible mass removals.
Recovery is a manual /sync retry or /generate-docs.
"""

import logging
import os
import time

from app.agents.classifier_agent import _compute_journey_id
from app.agents.code_reader_agent import (
    MULE_SRC_PATH,
    _build_journeys,
    _fetch_raw,
    _parse_flows_from_xml,
    _resolve_dwl_path,
)
from app.agents.diff_fetcher import _RAML_PREFIX
from app.models.webhook_state import WebhookState

logger = logging.getLogger(__name__)

_FETCH_ATTEMPTS = 3
_FETCH_BACKOFF_SECONDS = 1.5


def _fetch_with_retry(owner: str, repo: str, ref: str, token: str, path: str) -> str | None:
    for attempt in range(1, _FETCH_ATTEMPTS + 1):
        content = _fetch_raw(owner, repo, ref, token, path)
        if content is not None:
            return content
        if attempt < _FETCH_ATTEMPTS:
            logger.warning("Fetch failed for %s@%s (attempt %d/%d) — retrying", path, ref[:8], attempt, _FETCH_ATTEMPTS)
            time.sleep(_FETCH_BACKOFF_SECONDS * attempt)
    return None


def _journeys_by_id(journeys: list[dict]) -> dict[str, dict]:
    return {_compute_journey_id(j): j for j in journeys}


def _flow_changed(flow_name: str, old_flows: dict, new_flows: dict, changed_xml_paths: set[str]) -> bool:
    old_f, new_f = old_flows.get(flow_name), new_flows.get(flow_name)
    if old_f is None or new_f is None:
        return True  # flow appeared or disappeared
    old_hash, new_hash = old_f.get("content_hash"), new_f.get("content_hash")
    if old_hash is None or new_hash is None:
        # Legacy master info without hashes — fall back to file-level attribution
        return new_f.get("xml_file") in changed_xml_paths
    return old_hash != new_hash


def _abort(app_name: str, branch: str, reason: str, errors: list[str]) -> dict:
    msg = f"worklist aborted — {reason}; nothing was modified. Retry with /sync, or run /generate-docs."
    logger.error("[%s/%s] %s", app_name, branch, msg)
    return {
        "worklist_aborted": True,
        "journeys_to_update": [],
        "journeys_to_delete": [],
        "new_journeys": [],
        "journey_diffs": {},
        "computed_flows": {},
        "computed_journeys": [],
        "fetched_files": {},
        "errors": errors + [msg],
    }


async def compute_worklist(state: WebhookState) -> dict:
    app_name = state["app_name"]
    branch = state["branch"]
    commit_sha = state.get("commit_sha", "") or branch  # documents the commit's state
    diffs = state.get("diffs", [])
    api_master_info = state.get("api_master_info", {}) or {}
    raml_master_info = state.get("raml_master_info") or {}

    owner = os.environ["GITHUB_OWNER"]
    token = os.environ["GITHUB_TOKEN"]

    old_flows: dict = dict(api_master_info.get("flows", {}))
    old_journeys: list[dict] = api_master_info.get("journeys", [])

    errors: list[str] = []
    changed_xml = [d for d in diffs if d["filename"].endswith(".xml") and d["filename"].startswith(MULE_SRC_PATH)]
    changed_xml_paths = {d["filename"] for d in changed_xml}
    changed_dwl = {d["filename"] for d in diffs if d["filename"].endswith(".dwl")}
    changed_raml = {d["filename"] for d in diffs if d["filename"].startswith(_RAML_PREFIX)}

    # ── 1. Rebuild the flow dict deterministically (fetch @ commit SHA) ──────
    new_flows: dict = dict(old_flows)
    fetched_files: dict[str, str] = {}
    failed_fetches: list[str] = []
    for d in changed_xml:
        path = d["filename"]
        old_flows_in_file = {k for k, v in old_flows.items() if v.get("xml_file") == path}
        if d.get("status") == "removed":
            new_flows = {k: v for k, v in new_flows.items() if v.get("xml_file") != path}
            continue
        content = _fetch_with_retry(owner, app_name, commit_sha, token, path)
        if content is None:
            failed_fetches.append(path)
            continue
        fetched_files[path] = content
        parsed = _parse_flows_from_xml(content, path)
        if not parsed and old_flows_in_file:
            # A file that used to define flows now parses to none — far more
            # likely a parse problem than a real wipe. Fail safe.
            return _abort(app_name, branch,
                          f"{path} parsed to zero flows but previously defined {len(old_flows_in_file)}",
                          errors)
        new_flows = {k: v for k, v in new_flows.items() if v.get("xml_file") != path}
        new_flows.update(parsed)

    if failed_fetches:
        return _abort(app_name, branch,
                      f"could not fetch after {_FETCH_ATTEMPTS} attempts: {', '.join(failed_fetches)}",
                      errors)

    new_journeys_list = _build_journeys(new_flows)

    # ── 2. Set-diff journeys by identity ─────────────────────────────────────
    old_by_id = _journeys_by_id(old_journeys)
    new_by_id = _journeys_by_id(new_journeys_list)

    added_ids = sorted(new_by_id.keys() - old_by_id.keys())
    removed_ids = sorted(old_by_id.keys() - new_by_id.keys())
    persisting_ids = new_by_id.keys() & old_by_id.keys()

    # Plausibility guard: legit commits remove one or two journeys. Wholesale
    # removal means broken input; intentional teardowns belong in /generate-docs.
    if old_by_id and removed_ids and (
        len(removed_ids) >= len(old_by_id)
        or len(removed_ids) > max(2, len(old_by_id) // 2)
    ):
        return _abort(app_name, branch,
                      f"implausible mass removal ({len(removed_ids)} of {len(old_by_id)} journeys)",
                      errors)

    # ── 3. Modified = persisting journey touched by flow-hash / DWL / RAML /
    #       membership change ─────────────────────────────────────────────────
    raml_touched_ids: set[str] = set()
    if changed_raml:
        for endpoint in raml_master_info.get("endpoints", []):
            if changed_raml & set(endpoint.get("raml_files_involved", [])):
                jid = f"{endpoint.get('method', 'GET').upper()}:{endpoint.get('path', '')}"
                raml_touched_ids.add(jid)

    modified_ids: list[str] = []
    journey_diffs: dict[str, list[str]] = {}
    for jid in sorted(persisting_ids):
        new_j = new_by_id[jid]
        old_j = old_by_id[jid]
        member_flows = new_j.get("all_flows_in_journey", [])

        touched = any(_flow_changed(f, old_flows, new_flows, changed_xml_paths) for f in member_flows)
        # DWL refs in journeys are raw XML resource strings (e.g. 'dwl/map.dwl');
        # resolve to repo paths before intersecting with diff filenames.
        resolved_dwl = {p for p in (_resolve_dwl_path(r) for r in new_j.get("distinct_dwl_files", [])) if p}
        dwl_hits = resolved_dwl & changed_dwl
        membership_changed = sorted(old_j.get("all_flows_in_journey", [])) != sorted(member_flows)
        raml_hit = jid in raml_touched_ids

        if not (touched or dwl_hits or membership_changed or raml_hit):
            continue

        modified_ids.append(jid)
        relevant: list[str] = []
        member_files = set(new_j.get("distinct_xml_files", [])) | resolved_dwl
        for d in diffs:
            fn = d["filename"]
            if fn in member_files or (raml_hit and fn in changed_raml):
                relevant.append(fn)
        journey_diffs[jid] = relevant

    new_journey_dicts = [new_by_id[jid] for jid in added_ids]

    logger.info(
        "[%s/%s] worklist: %d modified, %d removed, %d added (of %d journeys) — deterministic set-diff",
        app_name, branch, len(modified_ids), len(removed_ids), len(added_ids), len(new_by_id),
    )
    for label, ids in (("modified", modified_ids), ("removed", removed_ids), ("added", added_ids)):
        if ids:
            logger.info("[%s/%s] worklist %s: %s", app_name, branch, label, ids)

    return {
        "worklist_aborted": False,
        "journeys_to_update": modified_ids,
        "journeys_to_delete": removed_ids,
        "new_journeys": new_journey_dicts,
        "journey_diffs": journey_diffs,
        "computed_flows": new_flows,
        "computed_journeys": new_journeys_list,
        "fetched_files": fetched_files,
        "errors": errors,
    }
