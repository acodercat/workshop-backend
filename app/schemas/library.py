"""Schemas for the /api/library surface."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.common.filenames import validate_input_filename
from app.models.library_file import LibraryFileOrigin


class LibraryFileRename(BaseModel):
    """Body of ``PATCH /api/library/files/{id}``. A name is held to what an
    uploaded file's is: a safe single path component."""

    filename: str = Field(..., min_length=1, max_length=255)

    @field_validator("filename")
    @classmethod
    def _filename_is_safe_basename(cls, value: str) -> str:
        return validate_input_filename(value)


class LibraryFileResponse(BaseModel):
    """One library file. The library's own endpoints name it by ``id``;
    ``file_key`` is what a message attaches it by — the composer sends a
    library file as an ordinary ``FileRef``, and binding it to the session
    checks the key is the caller's (``assert_files_owned_by`` reads this
    table)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    file_key: str
    filename: str
    mime_type: str | None
    size_bytes: int
    origin: LibraryFileOrigin
    origin_session_id: UUID | None
    created_at: datetime
