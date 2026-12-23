from datetime import datetime
from pydantic import BaseModel, Field


class ChatMessageRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)


class SessionResponse(BaseModel):
    session_id: str
    client_id: str | None
    filename: str
    title: str
    is_saved: bool
    chunk_count: int | None = None
    updated_at: datetime
    created_at: datetime


class SessionDetailResponse(SessionResponse):
    history: str
    document_text: str
