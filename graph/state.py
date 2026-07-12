from typing import TypedDict


class DocGenState(TypedDict):
    app_name: str
    branch: str
    raw_files: dict[str, str]   # { github_path: file_content }
    resolved_raml: str          # fully inlined single RAML string
    generated_doc: str          # markdown output from LLM
    output_file: str            # path written to disk
    error: str | None
