"""A user's terms: keeping them, pasting them in, and correcting a finished
meeting's transcript by them."""

import uuid
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.database import AsyncSessionLocal
from app.errors import (
    MeetingChangedError,
    MeetingTermClashError,
    MeetingTermExistsError,
    MeetingTermsFullError,
    MeetingTermVariantsFullError,
)
from app.models.meeting_library import MeetingTerm
from app.models.user import User
from app.schemas.meeting_library import (
    MAX_TERMS,
    MAX_VARIANTS,
    SkippedTermLine,
    Term,
    TermDraft,
    TermImportResult,
)
from app.services.meeting import hosted, terms
from app.services.meeting.term_correction import Corrector
from tests.conftest import requires_database
from tests.meeting_fakes import FakeMeeting, meeting_context_for


def _transcript(*lines: tuple[str, str]) -> FakeMeeting:
    fake = FakeMeeting()
    fake.record["list"][0]["recognition_message"] = [
        {"content": text, "speaker": {"name": speaker}} for speaker, text in lines
    ]
    return fake


def _by_terms(monkeypatch: pytest.MonkeyPatch, *pairs: tuple[str, list[str]]) -> None:
    monkeypatch.setattr(terms, "corrector", AsyncMock(return_value=Corrector(pairs)))


async def test_the_preview_lists_only_the_lines_that_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _by_terms(monkeypatch, ("HKGAI", ["HK GI"]))
    fake = _transcript(("甲", "大家好"), ("乙", "HK GI 的模型"))
    async with meeting_context_for(fake) as ctx:
        preview = await terms.preview_corrections(ctx, AsyncMock(), "m1")
        revision = (await hosted.read(ctx, "m1")).revision

    assert preview.revision == revision
    [line] = preview.lines
    assert (line.index, line.speaker) == (1, "乙")
    assert [(part.text, part.original) for part in line.parts] == [
        ("HKGAI", "HK GI"),
        (" 的模型", None),
    ]


async def test_applying_corrects_the_chosen_lines_keeping_speakers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _by_terms(monkeypatch, ("HKGAI", ["HK GI"]))
    fake = _transcript(("甲", "HK GI 一"), ("乙", "HK GI 二"), ("丙", "沒有"))
    async with meeting_context_for(fake) as ctx:
        revision = (await hosted.read(ctx, "m1")).revision
        await terms.apply_corrections(ctx, AsyncMock(), "m1", lines=[1, 2], revision=revision)
        saved = await hosted.read(ctx, "m1")

    assert [(s.speaker, s.text) for s in saved.transcript] == [
        ("甲", "HK GI 一"),
        ("乙", "HKGAI 二"),
        ("丙", "沒有"),
    ]


async def test_applying_to_a_changed_meeting_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _by_terms(monkeypatch, ("HKGAI", ["HK GI"]))
    fake = _transcript(("甲", "HK GI"))
    async with meeting_context_for(fake) as ctx:
        with pytest.raises(MeetingChangedError):
            await terms.apply_corrections(ctx, AsyncMock(), "m1", lines=[0], revision="stale")

    assert fake.writes == []


async def test_nothing_to_correct_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _by_terms(monkeypatch)
    fake = _transcript(("甲", "HK GI"))
    async with meeting_context_for(fake) as ctx:
        revision = (await hosted.read(ctx, "m1")).revision
        await terms.apply_corrections(ctx, AsyncMock(), "m1", lines=[0], revision=revision)

    assert fake.writes == []


async def test_changes_to_terms_take_an_advisory_lock_not_the_user_row() -> None:
    # The user row is what credit reservations lock; editing terms must not
    # queue behind a turn being paid for.
    db = AsyncMock()
    await terms._lock_terms(db, 7)
    statement, params = db.execute.await_args.args
    assert "pg_advisory_xact_lock" in str(statement)
    assert params["user_id"] == 7


def test_each_pasted_line_is_read_by_its_number() -> None:
    lines = "\n".join(
        [
            "港科大",
            "",
            "HK GI | HKG AI => HKGAI",
            "=> 沒有變體",
            "x" * 65 + " => y",
            " | ".join(f"v{i}" for i in range(MAX_VARIANTS + 1)) + " => 多",
            "HKGAI => HKGAI",
        ]
    )
    assert list(terms._parse_lines(lines)) == [
        (1, "invalid"),
        (3, ("HKGAI", ["HK GI", "HKG AI"])),
        (4, "invalid"),
        (5, "too_long"),
        (6, "too_many_variants"),
        (7, "invalid"),
    ]


def test_lines_are_numbered_as_the_textarea_shows_them() -> None:
    # A line separator pasted from a PDF is not a line break there.
    assert list(terms._parse_lines("舊 => 甲\u2028乙\n\n=> x")) == [
        (1, ("甲\u2028乙", ["舊"])),
        (3, "invalid"),
    ]


def test_a_drafts_variants_are_kept_once_without_the_spelling() -> None:
    draft = TermDraft(text="HKGAI", variants=["HK GI", "HKGAI", " HK GI ", "HKG AI"])
    assert draft.variants == ["HK GI", "HKG AI"]


def test_a_draft_requires_at_least_one_variant_different_from_text() -> None:
    with pytest.raises(ValidationError):
        TermDraft(text="HKGAI", variants=[])
    with pytest.raises(ValidationError):
        TermDraft(text="HKGAI", variants=["HKGAI", " HKGAI "])
    # Stored terms may still have none.
    stored = Term(id=1, text="HKGAI", variants=[], enabled=True)
    assert stored.variants == []


# -- in the database ------------------------------------------------------


async def _user() -> int:
    async with AsyncSessionLocal() as db:
        name = f"terms-{uuid.uuid4().hex[:20]}"
        user = User(name=name, username=name)
        db.add(user)
        await db.commit()
        return user.id


@requires_database
async def test_a_spelling_is_kept_once() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        first = await terms.create(db, user_id, TermDraft(text="HKGAI", variants=["HKG AI"]))
        other = await terms.create(db, user_id, TermDraft(text="港科大", variants=["港可大"]))
        with pytest.raises(MeetingTermExistsError):
            await terms.update(db, user_id, other.id, TermDraft(text="HKGAI", variants=["港可大"]))
        # Keeping its own spelling is no clash.
        updated = await terms.update(
            db, user_id, first.id, TermDraft(text="HKGAI", variants=["HK GI"], enabled=False)
        )

    assert (updated.variants, updated.enabled) == (["HK GI"], False)


@requires_database
async def test_a_term_may_not_share_a_word_with_another() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        await terms.create(db, user_id, TermDraft(text="港科大", variants=["港可大"]))
        off = await terms.create(
            db, user_id, TermDraft(text="HKGAI", variants=["HKG A I"], enabled=False)
        )
        # Another's variant, or another's spelling as a variant — off or on.
        with pytest.raises(MeetingTermClashError):
            await terms.create(db, user_id, TermDraft(text="港大", variants=["港可大"]))
        with pytest.raises(MeetingTermClashError):
            await terms.create(db, user_id, TermDraft(text="港大", variants=["HKGAI"]))
        with pytest.raises(MeetingTermClashError):
            await terms.update(db, user_id, off.id, TermDraft(text="HKGAI", variants=["港可大"]))
        result = await terms.import_lines(
            db, user_id, "港可大 => 港大\nHK GI => HKGAI\n港科 => 港科大\nhkgai"
        )
        listed = {term.text: term.variants for term in (await terms.list_terms(db, user_id)).items}

    # ``hkgai`` has no variant and is skipped as invalid.
    assert result == TermImportResult(
        added=0,
        updated=2,
        skipped=[
            SkippedTermLine(line=1, reason="clash"),
            SkippedTermLine(line=4, reason="invalid"),
        ],
    )
    assert listed == {"港科大": ["港可大", "港科"], "HKGAI": ["HKG A I", "HK GI"]}


@requires_database
async def test_adding_a_kept_spelling_adds_to_that_term() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        kept = await terms.create(
            db, user_id, TermDraft(text="HKGAI", variants=["HK GI"], enabled=False)
        )
        await terms.create(db, user_id, TermDraft(text="港科大", variants=["港可大"]))
        # In another case it is the same term, kept as first spelt.
        again = await terms.create(db, user_id, TermDraft(text="hkgai", variants=["HKG AI"]))
        # A variant of another term is still refused, as are too many; the
        # term stays as it was.
        with pytest.raises(MeetingTermClashError):
            await terms.create(db, user_id, TermDraft(text="HKGAI", variants=["港可大"]))
        with pytest.raises(MeetingTermVariantsFullError):
            await terms.create(
                db,
                user_id,
                TermDraft(text="HKGAI", variants=[f"v{i}" for i in range(MAX_VARIANTS - 1)]),
            )
        listed = (await terms.list_terms(db, user_id)).items

    assert again == Term(id=kept.id, text="HKGAI", variants=["HK GI", "HKG AI"], enabled=True)
    assert listed[0] == again
    assert [term.text for term in listed] == ["HKGAI", "港科大"]


@requires_database
async def test_a_user_keeps_no_more_than_the_limit() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        db.add_all(MeetingTerm(user_id=user_id, text=f"t{i}") for i in range(MAX_TERMS))
        await db.flush()
        with pytest.raises(MeetingTermsFullError):
            await terms.create(db, user_id, TermDraft(text="one more", variants=["one mo"]))
        with pytest.raises(MeetingTermsFullError):
            await terms.import_lines(db, user_id, "one mo => one more")


@requires_database
async def test_pasting_adds_terms_and_variants_to_those_kept() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        await terms.create(db, user_id, TermDraft(text="HKGAI", variants=["HK GI"]))
        result = await terms.import_lines(
            db,
            user_id,
            "\n".join(
                [
                    "鋼科大 => 港科大",
                    "HKG AI | HK GI => HKGAI",
                    "  ",
                    "=> 沒有變體",
                    "鋼科大 =>",
                    "x" * 65 + " => y",
                    "港科大",
                ]
            ),
        )
        kept = {term.text: term.variants for term in (await terms.list_terms(db, user_id)).items}

    assert (result.added, result.updated) == (1, 1)
    assert [(skip.line, skip.reason) for skip in result.skipped] == [
        (4, "invalid"),
        (5, "invalid"),
        (6, "too_long"),
        (7, "invalid"),
    ]
    assert kept == {"港科大": ["鋼科大"], "HKGAI": ["HK GI", "HKG AI"]}


@requires_database
async def test_only_enabled_terms_correct() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        await terms.create(db, user_id, TermDraft(text="HKGAI", variants=["HK GI"]))
        await terms.create(
            db, user_id, TermDraft(text="港科大", variants=["鋼科大"], enabled=False)
        )
        corrector = await terms.corrector(db, user_id)

    assert corrector.correct("HK GI 在鋼科大") == "HKGAI 在鋼科大"
