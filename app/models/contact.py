"""The people a user keeps in their contacts.

A contact is a record the user wrote by hand: who someone is, how to reach
them, how they met, and what the user wants to remember. It is the user's
alone — nothing else in the product reads it, and the agent is not told
about it.

**A name is not an identity.** Two people may share one, so nothing here
is unique. What does single a person out is a phone number or an email
address, and creating a contact with one the user already holds is
refused unless the user says it is a different person
(``app/services/contact/contacts.py``). ``phones`` and ``emails`` are
stored in the form that comparison reads (``app/services/contact/matching.py``).
"""

from datetime import datetime

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class Contact(Base):
    __tablename__ = "contact"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    organization: Mapped[str | None] = mapped_column(String(200), nullable=True)
    job_title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    website: Mapped[str | None] = mapped_column(String(500), nullable=True)
    phones: Mapped[list[str]] = mapped_column(
        ARRAY(String(50)), server_default=text("'{}'"), nullable=False
    )
    emails: Mapped[list[str]] = mapped_column(
        ARRAY(String(320)), server_default=text("'{}'"), nullable=False
    )
    how_we_met: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    # Soft-delete tombstone. NULL = live.
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        # The list: one owner's live contacts by name. Leading with
        # ``user_id``, it also serves the reference check that deleting a
        # ``user`` row runs.
        Index(
            "ix_contact_user_id_name_live",
            "user_id",
            "name",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    def __repr__(self) -> str:
        return f"<Contact(id={self.id}, user_id={self.user_id}, name={self.name!r})>"
