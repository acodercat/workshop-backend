"""Schemas for the file upload / download / listing endpoints."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from app.models.session_files import SessionFileOrigin
from app.schemas.session import FileRef


class UploadUrlRequest(BaseModel):
    """Body for POST endpoints that mint presigned upload URLs."""

    filename: str = Field(..., description="Name of the file to upload")
    # No upper bound here: the per-file cap is the upload policy's, checked
    # where the URL is minted (``file_storage.generate_upload_url``), which
    # answers ``file_too_large`` with both sizes for the client to say how
    # far over — a bound here would turn that into a bare validation error.
    # ``ge=0`` keeps empty files valid.
    size_bytes: int = Field(..., ge=0, description="Declared file size in bytes")


class SessionFileRef(BaseModel):
    """One of the caller's session files, by the identity it has on the
    wire: the session and the ``file_key`` bound to it."""

    session_id: UUID
    file_key: str = Field(..., min_length=1, max_length=512)


class FileSource(BaseModel):
    """Where a file kept in a project or the library comes from: exactly one
    source.

    ``upload`` is a file the caller has just PUT to OSS through
    ``/sessions/upload-url``, the same shape a message attaches.
    ``session_file`` is one already bound to one of the caller's sessions.
    Either way the object is referenced; nothing is copied.
    """

    upload: FileRef | None = None
    session_file: SessionFileRef | None = None

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "FileSource":
        if (self.upload is None) == (self.session_file is None):
            raise ValueError("Give exactly one of upload or session_file")
        return self


class UploadUrlResponse(BaseModel):
    """Presigned URL for the frontend to PUT file bytes directly into OSS."""

    upload_url: str
    file_key: str
    content_type: str
    expires_in: int
    # When present, the client MUST send it as the ``x-oss-tagging`` request
    # header on the PUT (it's signed into ``upload_url``, so omitting it would
    # fail the signature). ``None`` when orphan-tagging is off — the client
    # then sends no such header. See ``oss_orphan_tagging_enabled``.
    tagging_header: str | None = None


class DownloadUrlResponse(BaseModel):
    """Presigned URL the frontend uses to download a file the user previously uploaded."""

    download_url: str
    file_key: str
    expires_in: int


class PreviewUrlResponse(BaseModel):
    """Presigned URL the frontend loads inline in an ``<iframe src>`` to
    preview an HTML deliverable. Distinct from ``DownloadUrlResponse``
    because the disposition differs (inline vs attachment) and so does
    the intent — this URL renders, it doesn't save-as."""

    preview_url: str
    file_key: str
    expires_in: int


class SessionFileResponse(BaseModel):
    """A row in the cross-session file library. ``filename`` falls back to
    a key-derived name for rows whose stored metadata isn't backfilled.
    """

    file_key: str
    filename: str
    mime_type: str | None
    size_bytes: int | None
    # Coarse file-type bucket (web / document / … / other), classified
    # server-side from mime_type / filename (see ``file_kind_case``) so the
    # library's type filter can run in the query.
    kind: str
    session_id: UUID
    session_title: str | None
    created_at: datetime
    # UPLOAD (user-attached) vs DELIVERABLE (agent-produced) — drives the
    # source filter in the library. INTERNAL never reaches here; the
    # endpoint filters it out.
    origin: SessionFileOrigin
    # The caller's library file for the same object; ``None`` = not saved to
    # their library. What the page's save toggle shows and removes.
    library_file_id: int | None
