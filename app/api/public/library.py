"""The caller's library: the files they chose to keep, and the public
library — the files everyone has shared.

A library file is uploaded here or saved from one of the caller's sessions,
and is theirs alone until they publish it; then every signed-in user may
open it and reference it, and still only its owner changes it. The files
of the caller's teams are listed here too, and opened like any other;
they are changed through their team (``team_files.py``). The rules —
one live file per name, what a save checks and in what order — live in :mod:`app.services.library.files`. An
upload's bytes go to storage through ``POST /sessions/upload-url``, as a
message attachment's and a project file's do; this surface only records
the result.
"""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import file_kind_filter, get_db
from app.auth import authenticate_and_get_user
from app.common.pagination import paginate
from app.models.library_file import LibraryFileOrigin
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.schemas.file import DownloadUrlResponse, PreviewUrlResponse
from app.schemas.library import (
    LibraryFileCounts,
    LibraryFileCreate,
    LibraryFileRename,
    LibraryFileResponse,
    LibraryOriginFilter,
    PublicLibraryFileResponse,
    TeamFileResponse,
)
from app.services import file_storage
from app.services.library import files as library_files
from config import settings

router = APIRouter(tags=["library"])


# The list's ``origin`` filter, as the wire spells it.
_ORIGINS: dict[LibraryOriginFilter, LibraryFileOrigin] = {
    "upload": LibraryFileOrigin.UPLOAD,
    "session_file": LibraryFileOrigin.SESSION_FILE,
    "meeting": LibraryFileOrigin.MEETING,
}


@router.get("/library/files")
async def list_library_files(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    origin: LibraryOriginFilter | Literal["all"] = Query("all"),
    kind: str | None = Depends(file_kind_filter),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[LibraryFileResponse]:
    """The caller's library files they have not published, newest first;
    ``search`` narrows them to the names that contain it, ``origin`` to
    where they came from and ``kind`` to a type bucket
    (``app/common/file_kind.py``)."""
    files = library_files.private(
        current_user.id,
        search=search,
        origin=None if origin == "all" else _ORIGINS[origin],
        kind=kind,
    )
    total = await db.scalar(select(func.count()).select_from(files.subquery())) or 0
    rows = (await db.execute(paginate(files, page, page_size))).scalars().all()
    return PaginatedResponse(
        items=[LibraryFileResponse.model_validate(file) for file in rows],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.get("/library/public-files")
async def list_public_library_files(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    kind: str | None = Depends(file_kind_filter),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[PublicLibraryFileResponse]:
    """Everyone's published files, most recently published first, narrowed
    as the caller's own list is."""
    files = library_files.public(search=search, kind=kind)
    total = await db.scalar(select(func.count()).select_from(files.subquery())) or 0
    rows = (await db.execute(paginate(files, page, page_size))).tuples().all()
    return PaginatedResponse(
        items=[
            PublicLibraryFileResponse(
                **LibraryFileResponse.seen_by(file, current_user.id).model_dump(),
                publisher=publisher,
                mine=file.user_id == current_user.id,
            )
            for file, publisher in rows
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.get("/library/team-files")
async def list_team_library_files(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    team_id: uuid.UUID | None = Query(None),
    search: str | None = Query(None),
    kind: str | None = Depends(file_kind_filter),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[TeamFileResponse]:
    """The files of the teams the caller is in — of one, given ``team_id``
    — newest first, narrowed as the caller's own list is. A team they are
    not in lists nothing."""
    files = library_files.of_teams(current_user.id, team_id=team_id, search=search, kind=kind)
    total = await db.scalar(select(func.count()).select_from(files.subquery())) or 0
    rows = (await db.execute(paginate(files, page, page_size))).tuples().all()
    return PaginatedResponse(
        items=[
            TeamFileResponse.seen_in_team(
                file, team_name=team_name, uploader=uploader, user_id=current_user.id
            )
            for file, uploader, team_name in rows
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.get("/library/files/counts")
async def count_library_files(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> LibraryFileCounts:
    """How many files the caller's library holds, in all and from each
    origin."""
    by_origin = await library_files.counts(db, current_user.id)
    return LibraryFileCounts(
        all=sum(by_origin.values()),
        **{key: by_origin.get(origin, 0) for key, origin in _ORIGINS.items()},
    )


@router.post("/library/files", status_code=status.HTTP_201_CREATED)
# The upload-URL mint's limit, as a project file's add has: each file
# uploaded on the library's page is one mint and then one add, so a lower
# limit here would refuse the second half of uploads the first half took.
@limiter.limit(settings.rate_limit_upload_url)
async def add_library_file(
    request: Request,
    body: LibraryFileCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> LibraryFileResponse:
    """Save an upload or one of the caller's session files to their library.

    A name the library already has is refused unless ``replace`` is set,
    or ``keep_both`` keeps the new file beside it under a numbered name; a
    published file is never replaced.
    """
    file = await library_files.add(db, current_user.id, body, meeting_id=body.meeting_id)
    await db.commit()
    await db.refresh(file)
    return LibraryFileResponse.model_validate(file)


@router.get("/library/files/{file_id}")
@limiter.limit("60/minute")
async def get_library_file(
    request: Request,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> LibraryFileResponse:
    """One of the caller's library files or a published one — 404 once a
    published file is taken back, which is how a composer learns that a
    message can no longer attach it."""
    return LibraryFileResponse.seen_by(
        await library_files.get_readable(db, current_user.id, file_id), current_user.id
    )


@router.patch("/library/files/{file_id}")
@limiter.limit("30/minute")
async def rename_library_file(
    request: Request,
    file_id: int,
    body: LibraryFileRename,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> LibraryFileResponse:
    """Rename a library file. A name another file has is refused."""
    file = await library_files.get(db, current_user.id, file_id)
    await library_files.rename(db, file, body.filename)
    await db.commit()
    await db.refresh(file)
    return LibraryFileResponse.model_validate(file)


@router.put("/library/files/{file_id}/public")
@limiter.limit("30/minute")
async def publish_library_file(
    request: Request,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> LibraryFileResponse:
    """Share one of the caller's files with every signed-in user."""
    return await _set_published(db, current_user.id, file_id, published=True)


@router.delete("/library/files/{file_id}/public")
@limiter.limit("30/minute")
async def unpublish_library_file(
    request: Request,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> LibraryFileResponse:
    """Take one of the caller's files back from the public library. Messages
    that already reference it keep the file they were sent with."""
    return await _set_published(db, current_user.id, file_id, published=False)


async def _set_published(
    db: AsyncSession, user_id: int, file_id: int, *, published: bool
) -> LibraryFileResponse:
    file = await library_files.get(db, user_id, file_id)
    library_files.set_published(file, published)
    await db.commit()
    await db.refresh(file)
    return LibraryFileResponse.model_validate(file)


@router.get("/library/files/{file_id}/download-url", response_model=DownloadUrlResponse)
@limiter.limit("60/minute")
async def get_library_file_download_url(
    request: Request,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> DownloadUrlResponse:
    """Mint a presigned GET URL for one of the caller's library files or a
    published one, the same shape a session file's download URL has."""
    file = await library_files.get_readable(db, current_user.id, file_id)
    url, expires_in = file_storage.generate_download_url(
        file_storage.SESSION_FILE_POLICY, file.file_key, file.filename
    )
    return DownloadUrlResponse(download_url=url, file_key=file.file_key, expires_in=expires_in)


@router.get("/library/files/{file_id}/preview-url", response_model=PreviewUrlResponse)
@limiter.limit("60/minute")
async def get_library_file_preview_url(
    request: Request,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PreviewUrlResponse:
    """Mint an inline presigned URL that renders an HTML library file in
    the preview's frame, as a session file's ``preview-url`` does; 415 for
    a type that may not be served inline."""
    file = await library_files.get_readable(db, current_user.id, file_id)
    try:
        url, expires_in = file_storage.generate_inline_url(
            file_storage.SESSION_FILE_POLICY, file.file_key
        )
    except file_storage.InlinePreviewNotAllowedError as exc:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from exc
    return PreviewUrlResponse(preview_url=url, file_key=file.file_key, expires_in=expires_in)


@router.delete("/library/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_library_file(
    request: Request,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Remove a file from the library, and the glossary it is."""
    file = await library_files.get(db, current_user.id, file_id)
    await library_files.remove(db, file)
    await db.commit()
