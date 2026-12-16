"""Management of platform files by explicitly authorized workspace users."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import file_kind_filter, get_db
from app.auth import authenticate_and_get_user
from app.common.pagination import paginate
from app.errors import PublicLibraryManagementDeniedError
from app.models.library_file import LibraryFile
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.schemas.file import DownloadUrlResponse, UploadUrlResponse
from app.schemas.library import (
    LibraryFileRename,
    LibraryFileResponse,
    PlatformFileCreate,
    PlatformUploadRequest,
)
from app.services import file_storage
from app.services.library import files
from config import settings


async def require_public_library_manager(
    current_user: User = Depends(authenticate_and_get_user),
) -> User:
    if not current_user.can_manage_public_library:
        raise PublicLibraryManagementDeniedError("Public library management is not allowed.")
    return current_user


router = APIRouter(tags=["library"], dependencies=[Depends(require_public_library_manager)])
DbSession = Annotated[AsyncSession, Depends(get_db)]


@router.get("/library/platform/files")
async def list_platform_files(
    db: DbSession,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    kind: str | None = Depends(file_kind_filter),
) -> PaginatedResponse[LibraryFileResponse]:
    query = files.platform(search=search, kind=kind)
    total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
    query = query.order_by(LibraryFile.created_at.desc(), LibraryFile.id.desc())
    rows = await db.scalars(paginate(query, page, page_size))
    return PaginatedResponse(
        items=[LibraryFileResponse.model_validate(row) for row in rows],
        meta=PaginationMeta(total=total, page=page, page_size=page_size),
    )


@router.post("/library/platform/upload-url")
@limiter.limit(settings.rate_limit_upload_url)
async def platform_upload_url(request: Request, body: PlatformUploadRequest) -> UploadUrlResponse:
    return file_storage.generate_upload_url(body.filename, body.size_bytes, files.PLATFORM_POLICY)


@router.post("/library/platform/files", status_code=status.HTTP_201_CREATED)
@limiter.limit(settings.rate_limit_upload_url)
async def add_platform_file(
    request: Request,
    body: PlatformFileCreate,
    db: DbSession,
    manager: User = Depends(require_public_library_manager),
) -> LibraryFileResponse:
    file = await files.add_platform(db, manager.id, file_key=body.file_key, filename=body.filename)
    await db.refresh(file)
    response = LibraryFileResponse.model_validate(file)
    await db.commit()
    return response


@router.get("/library/platform/files/{file_id}/download-url")
@limiter.limit("60/minute")
async def platform_download_url(
    request: Request, file_id: int, db: DbSession
) -> DownloadUrlResponse:
    file = await files.get_platform(db, file_id)
    url, expires_in = file_storage.generate_download_url(
        files.PLATFORM_POLICY, file.file_key, file.filename
    )
    return DownloadUrlResponse(download_url=url, file_key=file.file_key, expires_in=expires_in)


@router.patch("/library/platform/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def rename_platform_file(
    request: Request, file_id: int, body: LibraryFileRename, db: DbSession
) -> None:
    file = await files.get_platform(db, file_id, for_update=True)
    await files.rename(db, file, body.filename)
    await db.commit()


@router.put("/library/platform/files/{file_id}/public", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def publish_platform_file(request: Request, file_id: int, db: DbSession) -> None:
    file = await files.get_platform(db, file_id, for_update=True)
    files.set_published(file, True)
    await db.commit()


@router.delete("/library/platform/files/{file_id}/public", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def withdraw_platform_file(request: Request, file_id: int, db: DbSession) -> None:
    file = await files.get_platform(db, file_id, for_update=True)
    files.set_published(file, False)
    await db.commit()


@router.delete("/library/platform/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_platform_file(request: Request, file_id: int, db: DbSession) -> None:
    file = await files.get_platform(db, file_id, for_update=True)
    await files.remove(db, file)
    await db.commit()
