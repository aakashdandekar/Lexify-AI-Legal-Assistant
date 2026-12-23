from datetime import datetime
from pydantic import BaseModel, EmailStr, Field


class ProfileResponse(BaseModel):
    id: str
    name: str
    email: EmailStr
    access_tier: str
    created_at: datetime


class UpdateProfileRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class ClientCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    matter_ref: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=1000)


class ClientResponse(BaseModel):
    id: str
    name: str
    matter_ref: str | None
    notes: str | None
    created_at: datetime


class AuditLogResponse(BaseModel):
    id: str
    module: str
    action: str
    resource_id: str | None
    model_version: str | None
    metadata: dict | None
    created_at: datetime
