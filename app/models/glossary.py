"""Glossaries: library files that are official term lists.

A library file uploaded as an e-Glossary export (``GlossaryInterface`` XML,
the format the HKSAR Government publishes its official English and
Traditional Chinese terms in) is read into these tables when it is saved
(``app/services/library/glossary.py``): its terms become rows, so they can
be browsed, searched and edited on the library's pages and matched against
a text the agent translates. The file stays as it was uploaded; the rows
are what the glossary holds now.

A glossary is visible to whoever may open its file — its owner, or anyone
once it is published — and changed only by its owner. It goes with its
file: removing or replacing the file deletes it.

Which glossary translation uses is each user's choice
(:class:`GlossaryDefault`); without one, the single published glossary.
"""

from datetime import date

from sqlalchemy import BigInteger, Date, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

# Column widths an export's text is held to when it is read.
COVERAGE_CHARS = 20
CATEGORY_CODE_CHARS = 100
CATEGORY_NAME_CHARS = 200
CATEGORY_NAME_ZH_CHARS = 100


class Glossary(Base):
    __tablename__ = "glossary"

    library_file_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("library_file.id", ondelete="CASCADE"), primary_key=True
    )
    # The export's ``CreateDate`` and ``Output`` (``FULL`` / ``PARTIAL``):
    # when it was taken and how much of the government's list it holds.
    source_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    coverage: Mapped[str | None] = mapped_column(String(COVERAGE_CHARS), nullable=True)


class GlossaryTerm(Base):
    """One official pairing. Either side may hold several equally official
    forms, separated by ``；`` as the export writes them."""

    __tablename__ = "glossary_term"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    library_file_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("glossary.library_file_id", ondelete="CASCADE"),
        nullable=False,
    )
    category_code: Mapped[str] = mapped_column(String(CATEGORY_CODE_CHARS), nullable=False)
    category_name: Mapped[str] = mapped_column(String(CATEGORY_NAME_CHARS), nullable=False)
    category_name_zh: Mapped[str] = mapped_column(String(CATEGORY_NAME_ZH_CHARS), nullable=False)
    eng: Mapped[str] = mapped_column(Text, nullable=False)
    chi: Mapped[str] = mapped_column(Text, nullable=False)

    # A glossary's terms in the order of its export, which is how they are
    # listed and paged.
    __table_args__ = (Index("ix_glossary_term_library_file_id_id", "library_file_id", "id"),)


class GlossaryDefault(Base):
    """The glossary a user translates with, chosen on its page."""

    __tablename__ = "glossary_default"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    library_file_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("glossary.library_file_id", ondelete="CASCADE"),
        nullable=False,
    )
