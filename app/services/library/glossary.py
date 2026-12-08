"""Glossaries (``app/models/glossary.py``): reading an e-Glossary export
when it is saved to the library, and what its page reads and changes.

An export is recognized by its root element, ``GlossaryInterface``; any
other file, XML or not, is an ordinary library file. One that is an
export but cannot be read is refused rather than kept as a file nobody can
use as a glossary. The export's own counts (``NumOfCategory``,
``NumOfGlossary``) are checked against what it holds, so a truncated file
is not taken for the whole list.

Nothing here commits; the caller owns the transaction.
"""

import asyncio
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Select, delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.search import ilike_contains
from app.errors import GlossaryInvalidError, GlossaryNotFoundError
from app.models.glossary import Glossary, GlossaryDefault, GlossaryTerm
from app.models.library_file import LibraryFile
from app.services import file_storage

# An export of the whole government list is about 120,000 terms in 8 MB.
_MAX_TERMS = 500_000
_MAX_BYTES = 64 * 1024 * 1024
# What precedes the root element: an export is read only if this much of
# it names ``GlossaryInterface``, so an ordinary XML file is not parsed.
_HEAD_BYTES = 1024
# Entity declarations are how an XML file expands to far more than its
# size; an export has none.
_UNSAFE = re.compile(rb"<!DOCTYPE|<!ENTITY", re.IGNORECASE)


@dataclass(frozen=True)
class Category:
    code: str
    name: str
    name_zh: str


@dataclass(frozen=True)
class ParsedGlossary:
    source_date: date | None
    coverage: str | None
    terms: list[tuple[Category, str, str]]


def parse(data: bytes) -> ParsedGlossary | None:
    """The export in ``data``, or ``None`` when it is not one. Raises
    :class:`~app.errors.GlossaryInvalidError` for an export that cannot be
    read."""
    if b"<GlossaryInterface" not in data[:_HEAD_BYTES]:
        return None
    if _UNSAFE.search(data):
        raise GlossaryInvalidError("The glossary declares a DOCTYPE or entities.")
    try:
        root = ET.fromstring(data.decode("utf-8"))
    except (UnicodeDecodeError, ET.ParseError) as exc:
        raise GlossaryInvalidError("The glossary is not well-formed UTF-8 XML.") from exc
    if root.tag != "GlossaryInterface":
        raise GlossaryInvalidError("The glossary's root is not GlossaryInterface.")

    terms: list[tuple[Category, str, str]] = []
    categories = root.findall("Category")
    for element in categories:
        category = Category(
            code=_field(element, "CatCode"),
            name=_field(element, "CatName"),
            name_zh=_field(element, "ChiName"),
        )
        entries = element.findall("Glossary")
        if len(entries) != _count(element, "NumOfGlossary"):
            raise GlossaryInvalidError(f"Category {category.code!r} is incomplete.")
        terms.extend((category, _field(entry, "Eng"), _field(entry, "Chi")) for entry in entries)
        if len(terms) > _MAX_TERMS:
            raise GlossaryInvalidError(f"A glossary holds at most {_MAX_TERMS} terms.")
    if not terms or len(categories) != _count(root, "NumOfCategory"):
        raise GlossaryInvalidError("The glossary is empty or incomplete.")
    return ParsedGlossary(
        source_date=_date(root.get("CreateDate")),
        coverage=root.get("Output") or None,
        terms=terms,
    )


def _field(element: ET.Element, name: str) -> str:
    value = (element.get(name) or "").strip()
    if not value:
        raise GlossaryInvalidError(f"A {element.tag} has no {name}.")
    return value


def _count(element: ET.Element, name: str) -> int:
    value = _field(element, name)
    if not value.isdigit():
        raise GlossaryInvalidError(f"{element.tag}.{name} is not a count.")
    return int(value)


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


async def read_into(db: AsyncSession, file: LibraryFile) -> None:
    """Make ``file`` a glossary if it is an e-Glossary export. Only an XML
    file's bytes are read; the file's row must have been flushed."""
    if not file.filename.lower().endswith(".xml") or file.size_bytes > _MAX_BYTES:
        return
    data = await asyncio.to_thread(
        file_storage.download, file_storage.SESSION_FILE_POLICY, file.file_key
    )
    parsed = parse(data)
    if parsed is None:
        return
    db.add(
        Glossary(
            library_file_id=file.id,
            source_date=parsed.source_date,
            coverage=parsed.coverage,
        )
    )
    await db.flush()
    await db.execute(
        insert(GlossaryTerm),
        [
            {
                "library_file_id": file.id,
                "category_code": category.code,
                "category_name": category.name,
                "category_name_zh": category.name_zh,
                "eng": eng,
                "chi": chi,
            }
            for category, eng, chi in parsed.terms
        ],
    )


async def forget(db: AsyncSession, file_ids: list[int]) -> None:
    """Delete the glossaries of files leaving the library — removed, or
    replaced by a file saved under their name."""
    if file_ids:
        await db.execute(delete(Glossary).where(Glossary.library_file_id.in_(file_ids)))


async def get(db: AsyncSession, file: LibraryFile) -> Glossary:
    """The glossary ``file`` is, or :class:`~app.errors.GlossaryNotFoundError`."""
    glossary = await db.get(Glossary, file.id)
    if glossary is None:
        raise GlossaryNotFoundError("The library file is not a glossary.")
    return glossary


@dataclass(frozen=True)
class CategoryCount:
    category: Category
    term_count: int


async def categories(db: AsyncSession, glossary: Glossary) -> list[CategoryCount]:
    """The glossary's categories, in the order of its export, with how many
    terms each holds."""
    rows = await db.execute(
        select(
            GlossaryTerm.category_code,
            GlossaryTerm.category_name,
            GlossaryTerm.category_name_zh,
            func.count(),
        )
        .where(GlossaryTerm.library_file_id == glossary.library_file_id)
        .group_by(
            GlossaryTerm.category_code,
            GlossaryTerm.category_name,
            GlossaryTerm.category_name_zh,
        )
        .order_by(func.min(GlossaryTerm.id))
    )
    return [
        CategoryCount(Category(code, name, name_zh), count) for code, name, name_zh, count in rows
    ]


def terms(
    glossary: Glossary, *, search: str | None = None, category_code: str | None = None
) -> Select[tuple[GlossaryTerm]]:
    """The glossary's terms in the order of its export — narrowed, when
    they are given, to those whose English or Chinese contains ``search``
    and to one category."""
    query = select(GlossaryTerm).where(GlossaryTerm.library_file_id == glossary.library_file_id)
    if search:
        query = query.where(
            ilike_contains(GlossaryTerm.eng, search) | ilike_contains(GlossaryTerm.chi, search)
        )
    if category_code:
        query = query.where(GlossaryTerm.category_code == category_code)
    return query.order_by(GlossaryTerm.id)


async def get_term(db: AsyncSession, glossary: Glossary, term_id: int) -> GlossaryTerm:
    term = await db.scalar(
        select(GlossaryTerm).where(
            GlossaryTerm.id == term_id,
            GlossaryTerm.library_file_id == glossary.library_file_id,
        )
    )
    if term is None:
        raise GlossaryNotFoundError("No such term in the glossary.")
    return term


async def write_term(
    db: AsyncSession,
    glossary: Glossary,
    term: GlossaryTerm | None,
    *,
    category_code: str,
    eng: str,
    chi: str,
) -> GlossaryTerm:
    """Add a term to the glossary (``term`` is ``None``) or change one, in
    one of the glossary's categories — a category is named by its terms, so
    the new one takes its names from another of them."""
    category = (
        await db.execute(
            select(GlossaryTerm.category_name, GlossaryTerm.category_name_zh)
            .where(
                GlossaryTerm.library_file_id == glossary.library_file_id,
                GlossaryTerm.category_code == category_code,
            )
            .limit(1)
        )
    ).first()
    if category is None:
        raise GlossaryNotFoundError(f"The glossary has no category {category_code!r}.")
    if term is None:
        term = GlossaryTerm(library_file_id=glossary.library_file_id)
        db.add(term)
    term.category_code = category_code
    term.category_name, term.category_name_zh = category
    term.eng = eng
    term.chi = chi
    await db.flush()
    return term


async def default_of(db: AsyncSession, user_id: int) -> int | None:
    """The library file id of the glossary the user chose to translate
    with, if they chose one."""
    return await db.scalar(
        select(GlossaryDefault.library_file_id).where(GlossaryDefault.user_id == user_id)
    )


async def set_default(db: AsyncSession, user_id: int, glossary: Glossary | None) -> None:
    """Translate with ``glossary`` from now on, or with no chosen one."""
    await db.execute(delete(GlossaryDefault).where(GlossaryDefault.user_id == user_id))
    if glossary is not None:
        db.add(GlossaryDefault(user_id=user_id, library_file_id=glossary.library_file_id))
