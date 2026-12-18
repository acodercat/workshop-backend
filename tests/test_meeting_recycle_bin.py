"""Deleting a term or a personal template keeps it, for the recycle bin."""

import uuid

import pytest

from app.database import AsyncSessionLocal
from app.errors import (
    MeetingTemplateNotFoundError,
    MeetingTermClashError,
    MeetingTermExistsError,
    MeetingTermNotFoundError,
    MeetingTermsFullError,
)
from app.models.meeting_library import MeetingTerm
from app.models.user import User
from app.schemas.meeting_library import MAX_TERMS, TemplateDraft, TemplateUpdate, TermDraft
from app.services.meeting import templates, terms
from tests.conftest import requires_database


async def _user() -> int:
    async with AsyncSessionLocal() as db:
        name = f"bin-{uuid.uuid4().hex[:20]}"
        user = User(name=name, username=name)
        db.add(user)
        await db.commit()
        return user.id


@requires_database
async def test_a_deleted_term_waits_in_the_bin_and_stops_correcting() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        kept = await terms.create(db, user_id, TermDraft(text="HKGAI", variants=["HK GI"]))
        await terms.remove(db, user_id, kept.id)
        # The same spelling can be added again while the old one waits.
        again = await terms.create(db, user_id, TermDraft(text="HKGAI", variants=["HKG AI"]))
        listed = [term.text for term in (await terms.list_terms(db, user_id)).items]
        trashed = await terms.list_trashed(db, user_id)
        corrector = await terms.corrector(db, user_id)
        with pytest.raises(MeetingTermNotFoundError):
            await terms.remove(db, user_id, kept.id)
        with pytest.raises(MeetingTermExistsError):
            await terms.restore(db, user_id, kept.id)

    assert listed == ["HKGAI"]
    assert again.id != kept.id
    assert [term.id for term in trashed] == [kept.id]
    assert corrector.correct("HK GI 发布了") == "HK GI 发布了"


@requires_database
async def test_restoring_a_term_puts_it_back_unless_it_would_clash() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        first = await terms.create(db, user_id, TermDraft(text="港科大", variants=["港可大"]))
        await terms.remove(db, user_id, first.id)
        restored = await terms.restore(db, user_id, first.id)
        assert restored == first
        await terms.remove(db, user_id, first.id)
        await terms.create(db, user_id, TermDraft(text="港大", variants=["港可大"]))
        with pytest.raises(MeetingTermClashError):
            await terms.restore(db, user_id, first.id)
        await terms.purge(db, user_id, first.id)
        assert await terms.list_trashed(db, user_id) == []
        with pytest.raises(MeetingTermNotFoundError):
            await terms.restore(db, user_id, first.id)


@requires_database
async def test_a_trashed_term_does_not_count_toward_the_cap() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        db.add_all(
            MeetingTerm(user_id=user_id, text=f"t{i}", variants=["v"]) for i in range(MAX_TERMS)
        )
        await db.flush()
        victim = (await terms.list_terms(db, user_id)).items[-1]
        await terms.remove(db, user_id, victim.id)
        await terms.create(db, user_id, TermDraft(text="one more", variants=["one mo"]))
        with pytest.raises(MeetingTermsFullError):
            await terms.restore(db, user_id, victim.id)


@requires_database
async def test_a_deleted_template_waits_in_the_bin_and_gives_up_being_default() -> None:
    user_id = await _user()
    draft = TemplateDraft(title="周会", description="每周", sections=["议题"])
    async with AsyncSessionLocal() as db:
        created = await templates.create(db, user_id, draft)
        await templates.set_default(db, user_id, created.id)
        await templates.remove(db, user_id, created.id)
        listed = await templates.list_templates(db, user_id)
        trashed = await templates.list_trashed(db, user_id)
        with pytest.raises(MeetingTemplateNotFoundError):
            await templates.update_template(
                db,
                user_id,
                created.id,
                TemplateUpdate(title="周会", sections=["议题"], expected_version=created.version),
            )
        restored = await templates.restore(db, user_id, created.id)
        with pytest.raises(MeetingTemplateNotFoundError):
            await templates.purge(db, user_id, created.id)
        await templates.remove(db, user_id, created.id)
        await templates.purge(db, user_id, created.id)
        gone = await templates.list_trashed(db, user_id)

    assert [item.id for item in listed.personal] == []
    assert any(
        item.is_default and item.id == templates.DEFAULT_TEMPLATE_ID for item in listed.public
    )
    assert [(item.id, item.title) for item in trashed] == [(created.id, "周会")]
    assert restored.is_default is False
    assert gone == []
