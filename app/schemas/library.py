"""Schemas for the /api/library surface."""

from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.common.filenames import validate_input_filename
from app.models.library_file import LibraryFile, LibraryFileOrigin
from app.schemas.file import FileSource
from app.schemas.meeting import HostedMeetingId


class LibraryFileSave(FileSource):
    """A file to keep in a library, from exactly one source — the body of
    ``POST /api/teams/{id}/files``, and the base of the user's own
    (:class:`LibraryFileCreate`). ``replace`` is the user's word that a file
    of the same name may go; ``keep_both``, that this one is kept beside it
    under a numbered name."""

    replace: bool = False
    keep_both: bool = False

    @model_validator(mode="after")
    def _one_answer_to_a_taken_name(self) -> Self:
        if self.replace and self.keep_both:
            raise ValueError("Either replace the file of the same name or keep both")
        return self


class LibraryFileCreate(LibraryFileSave):
    """Body of ``POST /api/library/files``: :class:`LibraryFileSave`, and
    ``meeting_id`` (``meeting-<id>``), which marks an upload as that one of
    the caller's meetings, written out by the meeting pages, so the library
    lists it as a meeting and the meeting shows as saved."""

    meeting_id: HostedMeetingId | None = None

    @model_validator(mode="after")
    def _meeting_is_an_upload(self) -> Self:
        if self.meeting_id is not None and self.upload is None:
            raise ValueError("A meeting is saved as an upload")
        return self


LibraryFilename = Annotated[
    str, Field(min_length=1, max_length=255), AfterValidator(validate_input_filename)
]


class LibraryFileRename(BaseModel):
    filename: LibraryFilename


class PlatformUploadRequest(BaseModel):
    filename: LibraryFilename
    size_bytes: int = Field(ge=0)


class PlatformFileCreate(BaseModel):
    """Only a direct platform upload, not a personal file or session reference."""

    model_config = ConfigDict(extra="forbid")
    filename: LibraryFilename
    file_key: str = Field(min_length=1, max_length=512)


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
    # Null for both personal and platform files.
    team_id: UUID | None
    # The type bucket the list's ``kind`` filter matches
    # (``app/common/file_kind.py``).
    kind: str
    created_at: datetime
    # Non-null only for published platform files.
    published_at: datetime | None
    # An e-Glossary export, read into a glossary with a page of its own.
    is_glossary: bool

    @classmethod
    def seen_by(cls, file: LibraryFile, user_id: int) -> Self:
        """The file as ``user_id`` sees it: the session it was saved from
        is its owner's alone."""
        response = cls.model_validate(file)
        if file.user_id != user_id:
            response.origin_session_id = None
        return response


class PublicLibraryFileResponse(LibraryFileResponse):
    """Keep the old display fields without exposing operator identities."""

    publisher: str = "HKGAI Office"
    mine: Literal[False] = False


class TeamFileResponse(LibraryFileResponse):
    """A file in a team's library: the team, who added it, and whether that
    is the caller — who may change it, as the team's admins may."""

    team_name: str
    uploader: str
    mine: bool

    @classmethod
    def seen_in_team(
        cls, file: LibraryFile, *, team_name: str, uploader: str, user_id: int
    ) -> Self:
        """The team file as ``user_id`` sees it (:meth:`seen_by`)."""
        return cls(
            **LibraryFileResponse.seen_by(file, user_id).model_dump(),
            team_name=team_name,
            uploader=uploader,
            mine=file.user_id == user_id,
        )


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


class GlossaryCategory(BaseModel):
    code: str
    name: str
    name_zh: str
    term_count: int


class GlossaryResponse(BaseModel):
    """A glossary's page header: where its terms came from, its categories,
    whether the caller translates with it and whether they may change it."""

    file: LibraryFileResponse
    source_date: date | None
    # The export's ``Output``: ``FULL`` or ``PARTIAL``.
    coverage: str | None
    term_count: int
    categories: list[GlossaryCategory]
    is_default: bool
    # Whether the caller's translations use it: their default, or the one
    # published glossary when they chose none.
    in_use: bool
    can_manage: bool


class GlossaryTermResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    category_code: str
    category_name: str
    category_name_zh: str
    eng: str
    chi: str


class GlossaryTermWrite(BaseModel):
    """Body of adding or changing a term: its two sides and its category,
    one the glossary has."""

    category_code: str = Field(..., min_length=1, max_length=100)
    eng: str = Field(..., min_length=1, max_length=1000)
    chi: str = Field(..., min_length=1, max_length=500)

    @field_validator("eng", "chi")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A term cannot be blank")
        return value


class GlossaryDefaultWrite(BaseModel):
    """Body of ``PUT /library/default-glossary``: the glossary file to
    translate with, or null for none chosen."""

    library_file_id: int | None
