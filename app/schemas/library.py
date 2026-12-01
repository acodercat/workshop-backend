"""Schemas for the /api/library surface."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.common.filenames import validate_input_filename
from app.models.library_file import LibraryFileOrigin
from app.schemas.project import SessionFileRef
from app.schemas.session import FileRef


class LibraryFileCreate(BaseModel):
    """Body of ``POST /api/library/files``: exactly one source.

    The two a project file has (``ProjectFileCreate``): ``upload`` is a file
    the caller has just PUT to OSS through ``/sessions/upload-url``, and
    ``session_file`` one already bound to one of the caller's sessions.
    Either way the library references the object; nothing is copied.
    """

    upload: FileRef | None = None
    session_file: SessionFileRef | None = None

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "LibraryFileCreate":
        if (self.upload is None) == (self.session_file is None):
            raise ValueError("Give exactly one of upload or session_file")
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
    created_at: datetime
