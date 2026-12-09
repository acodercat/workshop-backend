"""A glossary's page: its terms, browsed and searched by whoever may open
its library file, and changed by its owner; and the glossary each user
translates with. A glossary comes into being when an e-Glossary export is
saved to the library (``app/services/library/glossary.py``)."""

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.common.pagination import paginate
from app.models.glossary import Glossary
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.schemas.library import (
    GlossaryCategory,
    GlossaryDefaultWrite,
    GlossaryResponse,
    GlossaryTermResponse,
    GlossaryTermWrite,
    LibraryFileResponse,
)
from app.services.library import files as library_files, glossary as glossaries

router = APIRouter(tags=["library"])


@router.get("/library/files/{file_id}/glossary")
async def get_glossary(
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> GlossaryResponse:
    """The glossary a library file the caller may open is."""
    file = await library_files.get_readable(db, current_user.id, file_id)
    glossary = await glossaries.get(db, file)
    categories = await glossaries.categories(db, glossary)
    return GlossaryResponse(
        file=LibraryFileResponse.seen_by(file, current_user.id),
        source_date=glossary.source_date,
        coverage=glossary.coverage,
        term_count=sum(entry.term_count for entry in categories),
        categories=[
            GlossaryCategory(
                code=entry.category.code,
                name=entry.category.name,
                name_zh=entry.category.name_zh,
                term_count=entry.term_count,
            )
            for entry in categories
        ],
        is_default=await glossaries.default_of(db, current_user.id) == file.id,
        in_use=await glossaries.in_use(db, current_user.id) == file.id,
        can_manage=file.user_id == current_user.id,
    )


@router.get("/library/files/{file_id}/glossary/terms")
async def list_glossary_terms(
    file_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    search: str | None = Query(None),
    category: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[GlossaryTermResponse]:
    """The glossary's terms in the order of its export; ``search`` narrows
    them to those whose English or Chinese contains it, ``category`` to one
    category."""
    file = await library_files.get_readable(db, current_user.id, file_id)
    glossary = await glossaries.get(db, file)
    terms = glossaries.terms(glossary, search=search, category_code=category)
    total = await db.scalar(select(func.count()).select_from(terms.subquery())) or 0
    rows = (await db.execute(paginate(terms, page, page_size))).scalars().all()
    return PaginatedResponse(
        items=[GlossaryTermResponse.model_validate(term) for term in rows],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.post("/library/files/{file_id}/glossary/terms", status_code=status.HTTP_201_CREATED)
@limiter.limit("60/minute")
async def add_glossary_term(
    request: Request,
    file_id: int,
    body: GlossaryTermWrite,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> GlossaryTermResponse:
    """Add a term to one of the caller's glossaries."""
    glossary = await _owned(db, current_user.id, file_id)
    term = await glossaries.write_term(db, glossary, None, **body.model_dump())
    await db.commit()
    return GlossaryTermResponse.model_validate(term)


@router.patch("/library/files/{file_id}/glossary/terms/{term_id}")
@limiter.limit("60/minute")
async def change_glossary_term(
    request: Request,
    file_id: int,
    term_id: int,
    body: GlossaryTermWrite,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> GlossaryTermResponse:
    """Change a term of one of the caller's glossaries."""
    glossary = await _owned(db, current_user.id, file_id)
    term = await glossaries.get_term(db, glossary, term_id)
    await glossaries.write_term(db, glossary, term, **body.model_dump())
    await db.commit()
    return GlossaryTermResponse.model_validate(term)


@router.delete(
    "/library/files/{file_id}/glossary/terms/{term_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit("60/minute")
async def delete_glossary_term(
    request: Request,
    file_id: int,
    term_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Delete a term from one of the caller's glossaries; 409
    ``glossary_category_last_term`` for the last of its category."""
    glossary = await _owned(db, current_user.id, file_id)
    await glossaries.delete_term(db, glossary, await glossaries.get_term(db, glossary, term_id))
    await db.commit()


@router.put("/library/default-glossary", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def set_default_glossary(
    request: Request,
    body: GlossaryDefaultWrite,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Translate with a glossary the caller may open, or with none chosen:
    then the one published glossary, if there is exactly one."""
    glossary = None
    if body.library_file_id is not None:
        file = await library_files.get_readable(db, current_user.id, body.library_file_id)
        glossary = await glossaries.get(db, file)
    await glossaries.set_default(db, current_user.id, glossary)
    await db.commit()


async def _owned(db: AsyncSession, user_id: int, file_id: int) -> Glossary:
    file = await library_files.get(db, user_id, file_id)
    return await glossaries.get(db, file)
