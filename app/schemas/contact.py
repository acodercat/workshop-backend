"""Schemas for the /api/contacts surface."""

from datetime import datetime
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    field_validator,
)

from app.common.email import NormalizedEmail
from app.services.contact.matching import distinct, normalize_phone

# The most phone numbers, and the most email addresses, one contact holds.
CONTACT_VALUES_MAX = 10


def _dialable(value: str) -> str:
    phone = normalize_phone(value)
    if not phone:
        raise ValueError("A phone number needs digits")
    return phone


_Phone = Annotated[str, StringConstraints(max_length=50), AfterValidator(_dialable)]
_Email = Annotated[NormalizedEmail, StringConstraints(max_length=320)]


class ContactInput(BaseModel):
    """Everything the user writes about a contact. A save sends all of it:
    ``PUT`` replaces the contact with this, so a field left out is cleared.

    Phone numbers and email addresses are stored in the form duplicates are
    found by (``app/services/contact/matching.py``), each once.
    """

    name: str = Field(min_length=1, max_length=100)
    organization: str | None = Field(None, max_length=200)
    job_title: str | None = Field(None, max_length=200)
    website: str | None = Field(None, max_length=500)
    phones: list[_Phone] = Field(default_factory=list, max_length=CONTACT_VALUES_MAX)
    emails: list[_Email] = Field(default_factory=list, max_length=CONTACT_VALUES_MAX)
    how_we_met: str | None = Field(None, max_length=2000)
    notes: str | None = Field(None, max_length=5000)

    @field_validator("name", mode="before")
    @classmethod
    def _trimmed(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("organization", "job_title", "website", "how_we_met", "notes", mode="before")
    @classmethod
    def _blank_is_absent(cls, value: object) -> object:
        """An optional field left empty is absent, not an empty string."""
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("website")
    @classmethod
    def _http_url(cls, value: str | None) -> str | None:
        """Only an http or https address, kept as typed rather than in the
        form ``HttpUrl`` rewrites it to."""
        if value is not None:
            HttpUrl(value)
        return value

    @field_validator("phones", "emails")
    @classmethod
    def _each_once(cls, values: list[str]) -> list[str]:
        return distinct(values)


class ContactCreate(ContactInput):
    """Body of ``POST /api/contacts``. ``allow_duplicate`` is the user's
    answer to a ``contact_duplicate`` refusal: the person who shares a
    number or an address is someone else."""

    allow_duplicate: bool = False


class ContactSummary(BaseModel):
    """One row of the contacts list."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    organization: str | None
    job_title: str | None


class ContactResponse(ContactSummary):
    """A whole contact."""

    website: str | None
    phones: list[str]
    emails: list[str]
    how_we_met: str | None
    notes: str | None
    created_at: datetime
    updated_at: datetime
