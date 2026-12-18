"""The meeting library: summary templates and terms.

Under their own prefixes rather than ``/meetings/...``: those paths are
meeting ids, and ``/meetings/templates`` would be read as one.
"""

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.api.uploads import read_capped_body
from app.auth import authenticate_and_get_user
from app.database import release_connection
from app.models.user import User
from app.schemas.meeting_library import (
    DefaultTemplate,
    LibraryRecycleBin,
    LogoAlignment,
    MinutesLogo,
    SummaryTemplate,
    TemplateDraft,
    TemplateList,
    TemplatePreview,
    TemplateUpdate,
    Term,
    TermDraft,
    TermImport,
    TermImportResult,
    TermList,
)
from app.services.meeting import logos, settings, templates, terms
from app.services.meeting.template_import import MAX_UPLOAD_BYTES, import_template, too_large

router = APIRouter()


@router.get("/meeting-library/templates")
async def list_templates(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
    locale: str = templates.DEFAULT_TEMPLATE_LOCALE,
) -> TemplateList:
    return await templates.list_templates(db, user.id, locale)


@router.post("/meeting-library/templates", status_code=status.HTTP_201_CREATED)
async def create_template(
    body: TemplateDraft,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> SummaryTemplate:
    template = await templates.create(db, user.id, body)
    await db.commit()
    return template


@router.put("/meeting-library/templates/default")
async def set_default_template(
    body: DefaultTemplate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
    locale: str = templates.DEFAULT_TEMPLATE_LOCALE,
) -> SummaryTemplate:
    template = await templates.set_default(db, user.id, body.template_id, locale)
    await db.commit()
    return template


@router.post("/meeting-library/templates/imports")
async def preview_template_import(
    request: Request,
    filename: str = Query(min_length=1, max_length=255),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> TemplatePreview:
    """Read a template out of an uploaded document (the raw bytes are the
    body). Nothing is saved as a template: the user reviews the preview and
    creates the template from it. Any extracted header logo is staged as an
    orphan upload until the template is saved."""
    data = await read_capped_body(request, MAX_UPLOAD_BYTES, too_large=too_large())
    model = (await settings.read(db)).model
    # End the read: the model takes seconds, and must not hold a database
    # connection while it does.
    await release_connection(db)

    async def stage_logo(logo_bytes: bytes, alignment: LogoAlignment) -> MinutesLogo:
        return await logos.stage_upload(db, user.id, logo_bytes, alignment=alignment)

    preview = await import_template(filename, data, model=model, stage_logo=stage_logo)
    if preview.draft.options.logo is not None:
        await db.commit()
    return preview


@router.post("/meeting-library/logos", status_code=status.HTTP_201_CREATED)
async def upload_logo(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> MinutesLogo:
    """Stage a header logo image (raw bytes) for use in a summary template.
    Tagged as an orphan upload until retained by saving a template."""
    data = await read_capped_body(request, logos.MAX_LOGO_BYTES, too_large=logos.too_large())
    logo = await logos.stage_upload(db, user.id, data)
    await db.commit()
    return logo


@router.get("/meeting-library/logos/{logo_id}")
async def get_logo(
    logo_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> Response:
    """Serve a user's immutable header logo image."""
    data, content_type = await logos.read_bytes(db, user.id, logo_id)
    return Response(
        content=data,
        media_type=content_type,
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.put("/meeting-library/templates/{template_id}")
async def update_template(
    template_id: str,
    body: TemplateUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> SummaryTemplate:
    template = await templates.update_template(db, user.id, template_id, body)
    await db.commit()
    return template


@router.post("/meeting-library/templates/{template_id}/copies", status_code=status.HTTP_201_CREATED)
async def copy_template(
    template_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
    locale: str = templates.DEFAULT_TEMPLATE_LOCALE,
) -> SummaryTemplate:
    template = await templates.copy(db, user.id, template_id, locale)
    await db.commit()
    return template


@router.delete("/meeting-library/templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_template(
    template_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> None:
    await templates.remove(db, user.id, template_id)
    await db.commit()


@router.get("/meeting-library/terms")
async def list_terms(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> TermList:
    return await terms.list_terms(db, user.id)


@router.post("/meeting-library/terms", status_code=status.HTTP_201_CREATED)
async def create_term(
    body: TermDraft,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> Term:
    term = await terms.create(db, user.id, body)
    await db.commit()
    return term


@router.post("/meeting-library/terms/imports")
async def import_terms(
    body: TermImport,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> TermImportResult:
    result = await terms.import_lines(db, user.id, body.text)
    await db.commit()
    return result


@router.put("/meeting-library/terms/{term_id}")
async def update_term(
    body: TermDraft,
    term_id: int = Path(ge=1),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> Term:
    term = await terms.update(db, user.id, term_id, body)
    await db.commit()
    return term


@router.delete("/meeting-library/terms/{term_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_term(
    term_id: int = Path(ge=1),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> None:
    await terms.remove(db, user.id, term_id)
    await db.commit()


@router.get("/meeting-library/recycle-bin")
async def library_recycle_bin(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> LibraryRecycleBin:
    """Terms and personal templates the user deleted, still recoverable."""
    return LibraryRecycleBin(
        terms=await terms.list_trashed(db, user.id),
        templates=await templates.list_trashed(db, user.id),
    )


@router.post("/meeting-library/recycle-bin/terms/{term_id}/restore")
async def restore_term(
    term_id: int = Path(ge=1),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> Term:
    term = await terms.restore(db, user.id, term_id)
    await db.commit()
    return term


@router.delete(
    "/meeting-library/recycle-bin/terms/{term_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def purge_term(
    term_id: int = Path(ge=1),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> None:
    await terms.purge(db, user.id, term_id)
    await db.commit()


@router.post("/meeting-library/recycle-bin/templates/{template_id}/restore")
async def restore_template(
    template_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> SummaryTemplate:
    template = await templates.restore(db, user.id, template_id)
    await db.commit()
    return template


@router.delete(
    "/meeting-library/recycle-bin/templates/{template_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def purge_template(
    template_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(authenticate_and_get_user),
) -> None:
    await templates.purge(db, user.id, template_id)
    await db.commit()
