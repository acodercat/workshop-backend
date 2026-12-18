"""Schemas for the /api/workspaces surface."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.common.text import printable

WORKSPACE_NAME_MAX_LENGTH = 100


class WorkspaceCreate(BaseModel):
    """Body of ``POST /workspaces``."""

    name: str = Field(..., min_length=1, max_length=WORKSPACE_NAME_MAX_LENGTH)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("name must not contain a null character")
        name = value.strip()
        if not printable(name).strip():
            raise ValueError("name must contain visible text")
        return name


class WorkspaceUpdate(WorkspaceCreate):
    """Body of ``PATCH /workspaces/{id}``."""


class WorkspaceResponse(BaseModel):
    """One workspace as the sidebar and pickers list it."""

    id: UUID
    name: str
    is_default: bool
    task_count: int = Field(ge=0, description="All non-deleted sessions the caller owns here.")
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
