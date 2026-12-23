from datetime import datetime
from typing import Any
from pydantic import BaseModel


class DocumentSummary(BaseModel):
    id: str
    client_id: str | None
    filename: str
    content_sha256: str
    page_count: int
    created_at: datetime


class JobStatusResponse(BaseModel):
    job_id: str
    status: str
    updated_at: str | None = None
    cached: bool = False
    document_id: str | None = None
    result: Any | None = None
    error: str | None = None
    disclaimer: str


class RiskCheckResponse(BaseModel):
    document_id: str
    cached: bool
    jurisdiction: str | None
    model_version: str
    result: dict[str, Any]
    disclaimer: str


class CompareResponse(BaseModel):
    mode: str
    doc_a: str
    doc_b: str
    model_version: str
    result: dict[str, Any]
    disclaimer: str
