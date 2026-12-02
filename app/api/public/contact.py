"""The caller's contacts: the people they keep a record of.

A contact is the caller's alone. The rules — what the list searches, the
duplicate check a new contact meets — live in
:mod:`app.services.contact.contacts`; this surface only relays.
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
from app.schemas.contact import ContactCreate, ContactInput, ContactResponse, ContactSummary
from app.services.contact import contacts

router = APIRouter(tags=["contacts"])


@router.get("/contacts")
async def list_contacts(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    search: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[ContactSummary]:
    """The caller's contacts by name; ``search`` narrows them to those whose
    name, organization, job title, phone numbers or email addresses contain
    it."""
    found = contacts.live(current_user.id, search=search)
    total = await db.scalar(select(func.count()).select_from(found.subquery())) or 0
    rows = (await db.execute(paginate(found, page, page_size))).scalars().all()
    return PaginatedResponse(
        items=[ContactSummary.model_validate(contact) for contact in rows],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.get("/contacts/{contact_id}")
async def get_contact(
    contact_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ContactResponse:
    """One of the caller's contacts, whole."""
    contact = await contacts.get(db, current_user.id, contact_id)
    return ContactResponse.model_validate(contact)


@router.post("/contacts", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def create_contact(
    request: Request,
    body: ContactCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ContactResponse:
    """Add a contact. One sharing a phone number or an email address with
    the caller's contacts is refused with those contacts named, unless
    ``allow_duplicate`` says it is someone else."""
    contact = await contacts.create(db, current_user.id, body)
    await db.commit()
    await db.refresh(contact)
    return ContactResponse.model_validate(contact)


@router.put("/contacts/{contact_id}")
@limiter.limit("30/minute")
async def replace_contact(
    request: Request,
    contact_id: int,
    body: ContactInput,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ContactResponse:
    """Replace a contact with the body: a field left out is cleared."""
    contact = await contacts.get(db, current_user.id, contact_id)
    contacts.replace(contact, body)
    await db.commit()
    await db.refresh(contact)
    return ContactResponse.model_validate(contact)


@router.delete("/contacts/{contact_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_contact(
    request: Request,
    contact_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Remove a contact."""
    contact = await contacts.get(db, current_user.id, contact_id)
    contact.deleted_at = func.now()
    await db.commit()
