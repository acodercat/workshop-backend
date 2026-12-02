"""A user's contacts: listing them, creating one, and replacing one.

Every write to a contact goes through here; the endpoints only relay.
Nothing here commits; the caller owns the transaction.

**Creating checks for the same person; replacing does not.** A new contact
that shares a phone number or an email address with a live one is refused
with :class:`~app.errors.ContactDuplicateError` naming those contacts,
unless the body says it is someone else. The check is a read before the
write, not a constraint: it is advice to the user, and two people may
truly share an office number. Editing never asks — the user is looking at
the contact they mean.
"""

from sqlalchemy import ColumnElement, Select, String, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.common.search import ilike_contains
from app.errors import ContactDuplicateError, ContactNotFoundError
from app.models.contact import Contact
from app.schemas.contact import ContactCreate, ContactInput
from app.services.contact.matching import phone_query


def live(user_id: int, *, search: str | None = None) -> Select[tuple[Contact]]:
    """The user's live contacts — those whose name, organization, job
    title, phone numbers or email addresses contain ``search``, when it is
    given — by name.

    A query rather than rows, so the endpoint can page it and count it with
    one definition of "the user's contacts". Phone numbers are stored as
    digits, so a search typed like a number is matched by its digits
    (``9123 4567`` finds ``+85291234567``), and one that is not, never
    against phones.
    """
    contacts = select(Contact).where(Contact.user_id == user_id, Contact.deleted_at.is_(None))
    if search:
        fields = [
            ilike_contains(Contact.name, search),
            ilike_contains(Contact.organization, search),
            ilike_contains(Contact.job_title, search),
            ilike_contains(_joined(Contact.emails), search),
        ]
        if digits := phone_query(search):
            fields.append(ilike_contains(_joined(Contact.phones), digits))
        contacts = contacts.where(or_(*fields))
    return contacts.order_by(Contact.name, Contact.id)


def _joined(values: InstrumentedAttribute[list[str]]) -> ColumnElement[str]:
    """An array column as one string, for a substring search."""
    return func.array_to_string(values, " ", type_=String)


async def get(db: AsyncSession, user_id: int, contact_id: int) -> Contact:
    """A live contact of the user's, or
    :class:`~app.errors.ContactNotFoundError`."""
    contact = await db.scalar(
        select(Contact).where(
            Contact.id == contact_id,
            Contact.user_id == user_id,
            Contact.deleted_at.is_(None),
        )
    )
    if contact is None:
        raise ContactNotFoundError("Contact not found.")
    return contact


async def create(db: AsyncSession, user_id: int, body: ContactCreate) -> Contact:
    """Add a contact, or raise :class:`~app.errors.ContactDuplicateError`
    when it shares a phone number or an email address with live ones and
    ``allow_duplicate`` is not set."""
    if not body.allow_duplicate:
        matches = await _sharing_a_number_or_address(db, user_id, body)
        if matches:
            raise ContactDuplicateError(
                [
                    {"id": match.id, "name": match.name, "organization": match.organization}
                    for match in matches
                ]
            )
    contact = Contact(user_id=user_id, **body.model_dump(exclude={"allow_duplicate"}))
    db.add(contact)
    await db.flush()
    return contact


def replace(contact: Contact, body: ContactInput) -> None:
    """Make the contact what the body says, every field of it."""
    for field, value in body.model_dump().items():
        setattr(contact, field, value)


async def _sharing_a_number_or_address(
    db: AsyncSession, user_id: int, body: ContactInput
) -> list[Contact]:
    """The user's live contacts with any of the body's phone numbers or
    email addresses. Both are stored in the form the body's are, so an
    array overlap is the comparison."""
    shared = [
        column.overlap(values)
        for column, values in ((Contact.phones, body.phones), (Contact.emails, body.emails))
        if values
    ]
    if not shared:
        return []
    return list(await db.scalars(live(user_id).where(or_(*shared))))
