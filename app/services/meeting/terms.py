"""A user's terms, and correcting meetings by them.

Terms correct what recognition misheard
(:mod:`app.services.meeting.term_correction`) in two places: a live
meeting's captions, as they are shown and summarized — the lines are stored
as heard, so a term added mid-meeting corrects what was already said — and
a finished meeting's transcript, where the user reviews what would change
and saves the lines they choose. The caller commits.
"""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime

from sqlalchemy import select, text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    AppError,
    MeetingChangedError,
    MeetingTermClashError,
    MeetingTermExistsError,
    MeetingTermNotFoundError,
    MeetingTermsFullError,
    MeetingTermVariantsFullError,
)
from app.models.meeting_library import MeetingTerm
from app.schemas.meeting import TermCorrection, TermCorrections
from app.schemas.meeting_library import (
    MAX_TERM_LENGTH,
    MAX_TERMS,
    MAX_VARIANTS,
    SkippedTermLine,
    Term,
    TermDraft,
    TermImportResult,
    TermImportSkipReason,
    TermList,
    TrashedTerm,
    distinct_variants,
)
from app.services.meeting import hosted
from app.services.meeting.context import MeetingContext
from app.services.meeting.term_correction import Corrector, match_key

# Between a pasted line's variants and its spelling, and between variants.
_IMPORT_ARROW = "=>"
_IMPORT_VARIANTS = "|"
# The first key of the two-key advisory lock on a user's terms, the bytes
# ``b"TERM"`` so ``pg_locks`` rows are easy to spot; the second is the user.
_TERMS_LOCK_NAMESPACE = int.from_bytes(b"TERM", "big")


def _term(row: MeetingTerm) -> Term:
    return Term(id=row.id, text=row.text, variants=row.variants, enabled=row.enabled)


async def list_terms(db: AsyncSession, user_id: int) -> TermList:
    rows = (
        await db.execute(
            select(MeetingTerm)
            .where(MeetingTerm.user_id == user_id, MeetingTerm.deleted_at.is_(None))
            .order_by(MeetingTerm.updated_at.desc(), MeetingTerm.id.desc())
        )
    ).scalars()
    return TermList(items=[_term(row) for row in rows], limit=MAX_TERMS)


async def create(db: AsyncSession, user_id: int, draft: TermDraft) -> Term:
    """Add a term. A spelling the user already keeps, in this case or
    another, is the same term: the draft's variants are added to it, as
    pasting such a line adds them, and it is turned on or off as the draft
    says."""
    await _lock_terms(db, user_id)
    others = await _rows(db, user_id)
    row = others.pop(match_key(draft.text), None)
    if row is None and len(others) >= MAX_TERMS:
        raise MeetingTermsFullError("The user keeps as many terms as one may.")
    text = draft.text if row is None else row.text
    variants = (
        draft.variants if row is None else distinct_variants(text, (*row.variants, *draft.variants))
    )
    if len(variants) > MAX_VARIANTS:
        raise MeetingTermVariantsFullError("The term would have too many variants.")
    _require_distinct(others.values(), text, variants)
    if row is None:
        row = MeetingTerm(user_id=user_id, text=text)
        db.add(row)
    else:
        row.updated_at = datetime.now(UTC)
    row.variants = variants
    row.enabled = draft.enabled
    await db.flush()
    return _term(row)


async def update(db: AsyncSession, user_id: int, term_id: int, draft: TermDraft) -> Term:
    await _lock_terms(db, user_id)
    row = await _owned(db, user_id, term_id)
    others = [other for other in (await _rows(db, user_id)).values() if other.id != row.id]
    _require_distinct(others, draft.text, draft.variants)
    row.text = draft.text
    row.variants = draft.variants
    row.enabled = draft.enabled
    row.updated_at = datetime.now(UTC)
    await db.flush()
    return _term(row)


async def remove(db: AsyncSession, user_id: int, term_id: int) -> None:
    """Move a term to the recycle bin. It stops correcting, and stops counting
    toward the cap, until it is restored."""
    await _lock_terms(db, user_id)
    row = await _owned(db, user_id, term_id)
    row.deleted_at = datetime.now(UTC)
    await db.flush()


async def list_trashed(db: AsyncSession, user_id: int) -> list[TrashedTerm]:
    """The user's terms in the recycle bin, most recently deleted first."""
    rows = (
        await db.execute(
            select(MeetingTerm)
            .where(MeetingTerm.user_id == user_id, MeetingTerm.deleted_at.is_not(None))
            .order_by(MeetingTerm.deleted_at.desc(), MeetingTerm.id.desc())
        )
    ).scalars()
    return [_trashed_term(row) for row in rows]


async def restore(db: AsyncSession, user_id: int, term_id: int) -> Term:
    """Put a trashed term back. Refused when it would pass the cap or clash
    with a term the user keeps now — including one added while this sat in
    the bin."""
    await _lock_terms(db, user_id)
    row = await _trashed(db, user_id, term_id)
    live = await _rows(db, user_id)
    if len(live) >= MAX_TERMS:
        raise MeetingTermsFullError("The user keeps as many terms as one may.")
    _require_distinct(live.values(), row.text, row.variants)
    row.deleted_at = None
    row.updated_at = datetime.now(UTC)
    await db.flush()
    return _term(row)


async def purge(db: AsyncSession, user_id: int, term_id: int) -> None:
    """Delete a trashed term for good."""
    await _lock_terms(db, user_id)
    await db.delete(await _trashed(db, user_id, term_id))
    await db.flush()


async def import_lines(db: AsyncSession, user_id: int, text: str) -> TermImportResult:
    """Add pasted terms: a spelling not yet kept becomes a term, and the
    variants of one already kept, in this case or another, are added to it.
    A line that would clash with another term is skipped. All or nothing —
    more terms than a user may keep refuses the whole paste."""
    await _lock_terms(db, user_id)
    rows = await _rows(db, user_id)
    owners = _owners((row.text, row.variants) for row in rows.values())
    added = updated = 0
    skipped: list[SkippedTermLine] = []
    for line, parsed in _parse_lines(text):
        if isinstance(parsed, str):
            skipped.append(SkippedTermLine(line=line, reason=parsed))
            continue
        spelling, variants = parsed
        row = rows.get(match_key(spelling))
        if row is None:
            if _clash(owners, spelling, variants) is not None:
                skipped.append(SkippedTermLine(line=line, reason="clash"))
                continue
            if len(rows) >= MAX_TERMS:
                raise MeetingTermsFullError("The user keeps as many terms as one may.")
            row = MeetingTerm(user_id=user_id, text=spelling, variants=variants, enabled=True)
            db.add(row)
            rows[match_key(spelling)] = row
            owners.update(_owners([(spelling, variants)]))
            added += 1
            continue
        merged = distinct_variants(row.text, (*row.variants, *variants))
        if len(merged) > MAX_VARIANTS:
            skipped.append(SkippedTermLine(line=line, reason="too_many_variants"))
        elif any(owners.get(match_key(variant), row.text) != row.text for variant in variants):
            skipped.append(SkippedTermLine(line=line, reason="clash"))
        elif merged != row.variants:
            owners.update(_owners([(row.text, variants)]))
            row.variants = merged
            row.updated_at = datetime.now(UTC)
            updated += 1
    await db.flush()
    return TermImportResult(added=added, updated=updated, skipped=skipped)


def _parse_lines(
    text: str,
) -> Iterator[tuple[int, tuple[str, list[str]] | TermImportSkipReason]]:
    """Each non-blank line, numbered from 1, as a spelling and its variants
    — or why it cannot be one."""
    # Split as the textarea shows it: ``splitlines`` also breaks at form
    # feeds and Unicode line separators, which would shift the numbers.
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        heard, arrow, spelling = line.rpartition(_IMPORT_ARROW)
        spelling = spelling.strip()
        variants = [variant.strip() for variant in heard.split(_IMPORT_VARIANTS)]
        variants = [variant for variant in variants if variant]
        if not arrow or not spelling or not variants:
            yield number, "invalid"
            continue
        if any(len(word) > MAX_TERM_LENGTH for word in [spelling, *variants]):
            yield number, "too_long"
            continue
        if len(variants) > MAX_VARIANTS:
            yield number, "too_many_variants"
            continue
        distinct = distinct_variants(spelling, variants)
        yield number, "invalid" if not distinct else (spelling, distinct)


async def corrector(db: AsyncSession, user_id: int) -> Corrector:
    """A corrector by the user's enabled terms."""
    rows = (
        await db.execute(
            select(MeetingTerm.text, MeetingTerm.variants).where(
                MeetingTerm.user_id == user_id,
                MeetingTerm.enabled,
                MeetingTerm.deleted_at.is_(None),
            )
        )
    ).all()
    return Corrector((text, variants) for text, variants in rows)


async def preview_corrections(
    ctx: MeetingContext, db: AsyncSession, remote_id: str
) -> TermCorrections:
    """The transcript lines the user's terms would correct, with what
    would change in each."""
    record = await hosted.read(ctx, remote_id)
    by_terms = await corrector(db, ctx.user_id)
    lines: list[TermCorrection] = []
    for index, segment in enumerate(record.transcript):
        parts = by_terms.parts(segment.text)
        if any(part.original is not None for part in parts):
            lines.append(
                TermCorrection(
                    index=index,
                    speaker=segment.speaker,
                    parts=parts,
                )
            )
    return TermCorrections(revision=record.revision, lines=lines)


async def apply_corrections(
    ctx: MeetingContext, db: AsyncSession, remote_id: str, *, lines: list[int], revision: str
) -> None:
    """Correct the chosen transcript lines by the user's terms, as the
    preview at ``revision`` showed them."""
    record = await hosted.read(ctx, remote_id)
    if record.revision != revision:
        raise MeetingChangedError("The meeting changed since it was read.")
    by_terms = await corrector(db, ctx.user_id)
    contents = {
        index: corrected
        for index in sorted(set(lines))
        if index < len(record.transcript)
        and (corrected := by_terms.correct(record.transcript[index].text))
        != record.transcript[index].text
    }
    if contents:
        await hosted.save_transcript_text(ctx, remote_id, contents, revision=revision)


async def _lock_terms(db: AsyncSession, user_id: int) -> None:
    """Take the user's terms lock for the rest of the transaction, so changes
    to their terms run one at a time: the limit and the clash checks read
    terms no one else is adding meanwhile. An advisory lock rather than the
    ``user`` row, which credit reservations lock."""
    await db.execute(
        sql_text("SELECT pg_advisory_xact_lock(:namespace, :user_id)"),
        {"namespace": _TERMS_LOCK_NAMESPACE, "user_id": user_id},
    )


async def _rows(db: AsyncSession, user_id: int) -> dict[str, MeetingTerm]:
    """The user's terms by the match key of their spelling — one each, as
    :func:`_clash` keeps them."""
    rows = (
        await db.execute(
            select(MeetingTerm).where(
                MeetingTerm.user_id == user_id, MeetingTerm.deleted_at.is_(None)
            )
        )
    ).scalars()
    return {match_key(row.text): row for row in rows}


def _require_distinct(others: Iterable[MeetingTerm], text: str, variants: Sequence[str]) -> None:
    """Refuse a term of ``text`` and ``variants`` if it clashes with the
    user's other terms — all of them, on or off, so turning one on never
    makes a clash."""
    error = _clash(_owners((other.text, other.variants) for other in others), text, variants)
    if error is not None:
        raise error


def _owners(terms: Iterable[tuple[str, Sequence[str]]]) -> dict[str, str]:
    """The match key of each term's spelling and variants, and the spelling
    of the term it belongs to."""
    owners: dict[str, str] = {}
    for text, variants in terms:
        for word in (text, *variants):
            owners.setdefault(match_key(word), text)
    return owners


def _clash(owners: Mapping[str, str], text: str, variants: Sequence[str]) -> AppError | None:
    """Why a term of ``text`` and ``variants`` cannot join the terms
    ``owners`` describes: another spells it the same, in any case and
    spacing; or a word of it is another's spelling or variant, so
    correcting could not tell which is meant."""
    spelling = match_key(text)
    owner = owners.get(spelling)
    if owner is not None and match_key(owner) == spelling:
        return MeetingTermExistsError("The user already has a term of that spelling.")
    if any(match_key(word) in owners for word in (text, *variants)):
        return MeetingTermClashError("A word of the term belongs to another term.")
    return None


async def _owned(db: AsyncSession, user_id: int, term_id: int) -> MeetingTerm:
    return await _by_id(db, user_id, term_id, trashed=False)


async def _trashed(db: AsyncSession, user_id: int, term_id: int) -> MeetingTerm:
    return await _by_id(db, user_id, term_id, trashed=True)


async def _by_id(db: AsyncSession, user_id: int, term_id: int, *, trashed: bool) -> MeetingTerm:
    deleted = MeetingTerm.deleted_at.is_not(None) if trashed else MeetingTerm.deleted_at.is_(None)
    row = (
        await db.execute(
            select(MeetingTerm).where(
                MeetingTerm.id == term_id, MeetingTerm.user_id == user_id, deleted
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise MeetingTermNotFoundError("No such term.")
    return row


def _trashed_term(row: MeetingTerm) -> TrashedTerm:
    assert row.deleted_at is not None
    return TrashedTerm(
        id=row.id,
        text=row.text,
        variants=row.variants,
        enabled=row.enabled,
        deleted_at=row.deleted_at,
    )
