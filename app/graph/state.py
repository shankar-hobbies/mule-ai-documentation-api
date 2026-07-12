import operator
from typing import Annotated, TypedDict


class PipelineState(TypedDict):
    app_name: str
    branch: str
    raml_doc_path: str
    code_doc_path: str
    final_doc_path: str
    master_metadata: dict
    raml_master_info: dict
    asset_name: str
    errors: Annotated[list[str], operator.add]
