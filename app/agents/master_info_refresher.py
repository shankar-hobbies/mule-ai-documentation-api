import logging
import os

from app.models.webhook_state import WebhookState

logger = logging.getLogger(__name__)

_MULE_XML_PREFIX = "src/main/mule/"


async def refresh_master_info(state: WebhookState) -> dict:
    from app.agents.code_reader_agent import (
        _build_journeys,
        _fetch_raw,
        _list_mule_xml_files,
        _parse_flows_from_xml,
    )
    from app.services.storage import upsert_api_master_info

    app_name = state["app_name"]
    branch = state["branch"]
    owner = os.environ["GITHUB_OWNER"]
    token = os.environ["GITHUB_TOKEN"]
    errors: list[str] = []

    # ── Fast path: the worklist builder already recomputed flows/journeys
    #    deterministically at the start of the run — just upsert them. ────────
    computed_flows = state.get("computed_flows")
    computed_journeys = state.get("computed_journeys")
    if computed_flows and computed_journeys is not None:
        try:
            await upsert_api_master_info(app_name, {"flows": computed_flows, "journeys": computed_journeys})
            logger.info(
                "[%s/%s] refresh_master_info: upserted %d flow(s), %d journey(s) (from worklist)",
                app_name, branch, len(computed_flows), len(computed_journeys),
            )
        except Exception as exc:
            errors.append(f"refresh_master_info upsert failed: {exc}")
            logger.warning("[%s/%s] refresh_master_info upsert failed: %s", app_name, branch, exc)
        return {"errors": errors}

    # ── Diff-based patch (fast path) ──────────────────────────────────────────
    existing_flows = (state.get("api_master_info") or {}).get("flows")

    if existing_flows:
        flow_dict: dict = dict(existing_flows)
        diffs = state.get("diffs", [])
        xml_diffs = [
            d for d in diffs
            if d["filename"].endswith(".xml") and d["filename"].startswith(_MULE_XML_PREFIX)
        ]

        logger.info(
            "[%s/%s] refresh_master_info: patching %d XML file(s) into existing %d flow(s)",
            app_name, branch, len(xml_diffs), len(flow_dict),
        )

        try:
            for diff in xml_diffs:
                xml_path = diff["filename"]
                # Always clear stale flows for this file first (handles renames/deletions within file)
                flow_dict = {k: v for k, v in flow_dict.items() if v.get("xml_file") != xml_path}

                if diff["status"] != "removed":
                    content = _fetch_raw(owner, app_name, branch, token, xml_path)
                    if content is not None:
                        flow_dict.update(_parse_flows_from_xml(content, xml_path))
                    else:
                        # Fail safe: never upsert a partially-cleared flow dict —
                        # a fetch failure must not masquerade as removed flows.
                        msg = f"refresh_master_info aborted — could not fetch {xml_path}; master info NOT updated"
                        logger.error("[%s/%s] %s", app_name, branch, msg)
                        errors.append(msg)
                        return {"errors": errors}

            journeys = _build_journeys(flow_dict)
            await upsert_api_master_info(app_name, {"flows": flow_dict, "journeys": journeys})
            logger.info(
                "[%s/%s] refresh_master_info: upserted %d flow(s), %d journey(s) (diff-patched)",
                app_name, branch, len(flow_dict), len(journeys),
            )
        except Exception as exc:
            errors.append(f"refresh_master_info patch failed: {exc}")
            logger.warning("[%s/%s] refresh_master_info patch failed: %s", app_name, branch, exc)

        return {"errors": errors}

    # ── Full rescan fallback (when api_master_info unavailable in state) ──────
    logger.warning(
        "[%s/%s] refresh_master_info: no existing flow_dict in state — falling back to full rescan",
        app_name, branch,
    )

    try:
        xml_files = _list_mule_xml_files(owner, app_name, branch, token)
        flow_dict = {}
        for xml_path in xml_files:
            content = _fetch_raw(owner, app_name, branch, token, xml_path)
            if content is None:
                # Fail safe: a partial rescan must never overwrite good master info
                msg = f"refresh_master_info full rescan aborted — could not fetch {xml_path}; master info NOT updated"
                logger.error("[%s/%s] %s", app_name, branch, msg)
                errors.append(msg)
                return {"errors": errors}
            flow_dict.update(_parse_flows_from_xml(content, xml_path))

        journeys = _build_journeys(flow_dict)
        await upsert_api_master_info(app_name, {"flows": flow_dict, "journeys": journeys})
        logger.info(
            "[%s/%s] refresh_master_info: upserted %d flow(s), %d journey(s) (full rescan)",
            app_name, branch, len(flow_dict), len(journeys),
        )
    except Exception as exc:
        errors.append(f"refresh_master_info failed: {exc}")
        logger.warning("[%s/%s] refresh_master_info failed: %s", app_name, branch, exc)

    return {"errors": errors}
