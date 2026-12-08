"""Schemas for the /api/library surface."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.common.filenames import validate_input_filename
from app.models.library_file import LibraryFileOrigin
from app.schemas.file import FileSource


class LibraryFileCreate(FileSource):
    """Body of ``POST /api/library/files``: a file to keep, from exactly one
    source. ``meeting`` marks an upload as one of the caller's meetings,
    written out by the meeting pages, so the library lists it as one."""

    meeting: bool = False

    @model_validator(mode="after")
    def _meeting_is_an_upload(self) -> "LibraryFileCreate":
        if self.meeting and self.upload is None:
            raise ValueError("A meeting is saved as an upload")
        return self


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
    # The type bucket the list's ``kind`` filter matches
    # (``app/common/file_kind.py``).
    kind: str
    created_at: datetime


# Where a library file came from, as the list's ``origin`` filter and the
# counts spell it.
LibraryOriginFilter = Literal["upload", "session_file", "meeting"]


class LibraryFileCounts(BaseModel):
    """How many live files the caller's library holds, in all and by where
    they came from — the library page's categories. Keyed as the list's
    ``origin`` filter is."""

    all: int
    upload: int
    session_file: int
    meeting: int
