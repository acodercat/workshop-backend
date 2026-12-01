"""The caller's library: the files they chose to keep.

A library file is uploaded here or saved from one of the caller's sessions,
and is theirs alone. The rules — one live file per name, what a save
checks and in what order — live in :mod:`app.services.library.files`. An
upload's bytes go to OSS through ``POST /sessions/upload-url``, as a
message attachment's and a project file's do; this surface only records
the result.
"""

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.common.pagination import paginate
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.schemas.file import DownloadUrlResponse
from app.schemas.library import LibraryFileCreate, LibraryFileRename, LibraryFileResponse
from app.services import file_storage
from app.services.library import files as library_files
from config import settings

router = APIRouter(tags=["library"])


@router.get("/library/files")
async def list_library_files(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[LibraryFileResponse]:
    """The caller's library files, newest first; ``search`` narrows them to
    the names that contain it."""
    files = library_files.live(current_user.id, search=search)
    total = await db.scalar(select(func.count()).select_from(files.subquery())) or 0
    rows = (await db.execute(paginate(files, page, page_size))).scalars().all()
    return PaginatedResponse(
        items=[LibraryFileResponse.model_validate(file) for file in rows],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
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

    A name the library already has is replaced: it holds the file last
    saved under each name.
    """
    file = await library_files.add(db, current_user.id, body)
    await db.commit()
    await db.refresh(file)
    return LibraryFileResponse.model_validate(file)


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


@router.get("/library/files/{file_id}/download-url", response_model=DownloadUrlResponse)
@limiter.limit("60/minute")
async def get_library_file_download_url(
    request: Request,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> DownloadUrlResponse:
    """Mint a presigned GET URL for a library file, the same shape a session
    file's download URL has."""
    file = await library_files.get(db, current_user.id, file_id)
    url, expires_in = file_storage.generate_download_url(
        file_storage.SESSION_FILE_POLICY, file.file_key, file.filename
    )
    return DownloadUrlResponse(download_url=url, file_key=file.file_key, expires_in=expires_in)


@router.delete("/library/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_library_file(
    request: Request,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Remove a file from the library.

    The OSS object stays, as a deleted session's uploads do: a session or
    a project may bind the same key.
    """
    file = await library_files.get(db, current_user.id, file_id)
    file.deleted_at = func.now()
    await db.commit()
