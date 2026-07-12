from datetime import datetime

from pydantic import BaseModel


class OutputFiles(BaseModel):
    raml_doc: str = ""
    code_doc: str = ""
    final_doc: str = ""


class GenerateDocsResponse(BaseModel):
    status: str
    app_name: str
    branch: str
    output_files: OutputFiles = OutputFiles()
    errors: list[str] = []


class WebhookSyncResponse(BaseModel):
    status: str
    app_name: str
    branch: str
    commit_sha: str
    journeys_updated: list[str] = []
    new_journeys_added: list[str] = []
    requires_manual_review: list[dict] = []
    errors: list[str] = []


class JobAcceptedResponse(BaseModel):
    job_id: str
    status: str = "accepted"
    app_name: str
    branch: str
    commit_sha: str | None = None


class JobStatusResponse(BaseModel):
    id: int
    job_id: str
    trigger_type: str
    app_name: str
    branch: str
    status: str
    error_message: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    created_at: datetime
    updated_at: datetime
