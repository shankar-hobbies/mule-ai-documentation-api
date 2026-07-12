import operator
from typing import Annotated, TypedDict


class WebhookState(TypedDict):
    app_name: str
    branch: str
    commit_sha: str
    diffs: list[dict]
    asset_name: str
    anypoint_token: str
    anypoint_asset_version: str
    api_master_info: dict | None
    raml_master_info: dict | None
    journey_diffs: dict[str, list[str]]
    worklist_aborted: bool
    fetched_files: dict  # {path: content} fetched at the commit SHA by worklist_builder
    journeys_to_update: list[str]
    journeys_to_delete: list[str]
    new_journeys: list[dict]  # journey dicts computed by worklist_builder
    computed_flows: dict  # flow dict rebuilt by worklist_builder (reused by refresh_master_info)
    computed_journeys: list[dict]
    journeys_updated: Annotated[list[str], operator.add]
    new_journeys_added: Annotated[list[str], operator.add]
    new_journey_ids: Annotated[list[str], operator.add]
    requires_manual_review: list[dict]
    errors: Annotated[list[str], operator.add]
