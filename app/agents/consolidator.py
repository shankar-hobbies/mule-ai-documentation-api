import logging

from app.models.webhook_state import WebhookState

logger = logging.getLogger(__name__)


def _journey_id_for(journey: dict) -> str:
    source_type = journey.get("source_type", "")
    meta = journey.get("source_metadata", {})
    if source_type == "endpoint":
        return f"{meta.get('method', 'GET').upper()}:{meta.get('path', '')}"
    return f"scheduler:{journey.get('source_flow', '')}"


def consolidate_journeys(state: WebhookState) -> dict:
    classified = state.get("classified", {})
    fallback_results = state.get("fallback_results", [])
    diffs = state.get("diffs", [])
    api_master_info = state.get("api_master_info", {}) or {}
    journeys = api_master_info.get("journeys", [])

    # ── Journeys to update + per-journey diff tracking ────────────────────────
    journey_ids_to_update: set[str] = set()
    journey_diffs: dict[str, list[str]] = {}

    for item in classified.get("matched", []):
        jid = item.get("journey_id", "")
        if jid:
            journey_ids_to_update.add(jid)
            journey_diffs.setdefault(jid, []).extend(item.get("diffs", []))
            logger.info("[consolidator] Update (matched): %s — %s", jid, item.get("reason", ""))

    for item in classified.get("multi_journey", []):
        item_diffs = item.get("diffs", [])
        for jid in item.get("journey_ids", []):
            if jid:
                journey_ids_to_update.add(jid)
                journey_diffs.setdefault(jid, []).extend(item_diffs)
                logger.info("[consolidator] Update (multi_journey): %s", jid)

    for item in fallback_results:
        if item.get("result") == "matched":
            jid = item.get("journey_id", "")
            diff_file = item.get("diff", "")
            if jid:
                journey_ids_to_update.add(jid)
                if diff_file:
                    journey_diffs.setdefault(jid, []).append(diff_file)
                logger.info("[consolidator] Update (fallback): %s — %s", jid, item.get("reason", ""))

    # ── Journeys to delete (source XML file removed) ──────────────────────────
    removed_files = {d["filename"] for d in diffs if d.get("status") == "removed"}
    journey_ids_to_delete: set[str] = set()

    if removed_files:
        for journey in journeys:
            xml_files = set(journey.get("distinct_xml_files", []))
            if not xml_files.intersection(removed_files):
                continue
            jid = _journey_id_for(journey)
            remaining = xml_files - removed_files
            if not remaining:
                # All XML files for this journey are gone → delete
                journey_ids_to_delete.add(jid)
                journey_ids_to_update.discard(jid)
                logger.info("[consolidator] Delete (all xml files removed): %s", jid)
            else:
                # Journey still has xml files → update, not delete
                journey_ids_to_update.add(jid)
                logger.info("[consolidator] Update (partial xml deletion): %s — %d file(s) remain", jid, len(remaining))

    # ── New journeys ──────────────────────────────────────────────────────────
    new_journeys: list[dict] = list(classified.get("new_journeys", []))
    for item in fallback_results:
        if item.get("result") == "new_journey":
            new_journeys.append(item)
            logger.info("[consolidator] New journey: flow=%s — %s", item.get("flow_name", ""), item.get("reason", ""))

    # ── Manual review ─────────────────────────────────────────────────────────
    requires_manual_review: list[dict] = []
    for item in fallback_results:
        if item.get("result") == "still_unresolved":
            fname = item.get("flow_name", item.get("journey_id", "unknown"))
            requires_manual_review.append({"filename": fname, "reason": item.get("reason", "")})
            logger.warning("[consolidator] Manual review needed: %s — %s", fname, item.get("reason", ""))

    logger.info(
        "[consolidator] %d to update, %d to delete, %d new, %d manual review",
        len(journey_ids_to_update),
        len(journey_ids_to_delete),
        len(new_journeys),
        len(requires_manual_review),
    )

    return {
        "journeys_to_update": list(journey_ids_to_update),
        "journeys_to_delete": list(journey_ids_to_delete),
        "new_journeys": new_journeys,
        "requires_manual_review": requires_manual_review,
        "journey_diffs": journey_diffs,
    }
