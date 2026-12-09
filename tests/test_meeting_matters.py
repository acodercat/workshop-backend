"""Linking meetings as one matter: what is suggested, and what linking,
unlinking and forgetting a meeting leave behind."""

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.errors import (
    MeetingMatterFullError,
    MeetingMatterNotFoundError,
    MeetingMatterSelfLinkError,
)
from app.models.meeting_matter import MeetingMatter
from app.models.user import User
from app.schemas.meeting import (
    MatterLink,
    MeetingLabel,
    MeetingRef,
    MeetingStatus,
    MeetingSummary,
    MinutesVariants,
)
from app.services.meeting import matters
from app.services.meeting.topic_matching import TopicSeed
from tests.conftest import requires_database
from tests.meeting_fakes import FakeMeeting, meeting_context_for


def _summary(
    remote_id: str, title: str, summary: str = "", status: MeetingStatus = "complete"
) -> MeetingSummary:
    return MeetingSummary(
        id=f"meeting-{remote_id}",
        title=title,
        time=None,
        summary=summary,
        summaries=MinutesVariants(tc="", sc="", en=""),
        status=status,
        favorite=False,
        trashed=False,
        saved_to_library=False,
    )


def test_suggestions_are_by_meeting_with_the_lines_that_match() -> None:
    candidates = [
        _summary("a", "計費方案週會", summary="- 下季度计费方案的调整计划"),
        _summary("b", "團建"),
        _summary("c", "計費方案覆盤", summary="- 计费方案调整完成"),
        _summary("d", "計費方案", summary="- 计费方案调整", status="processing"),
    ]

    suggested = matters.suggest([TopicSeed("計費方案調整", "")], candidates, {"meeting-c"})

    # Excluded and unfinished meetings are not offered.
    assert [(item.meeting.id, [m.note for m in item.matches]) for item in suggested] == [
        ("meeting-a", ["下季度计费方案的调整计划"])
    ]


async def test_suggestions_read_one_page_and_name_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(matters.topics, "read_topics", AsyncMock(return_value=None))
    monkeypatch.setattr(
        matters, "read_matters", AsyncMock(return_value=matters.MatterList(items=[]))
    )
    fake = FakeMeeting()
    # The meeting's own minutes give its topics; no analysis is needed.
    fake.record["list"][0]["overview_tc"] = "- 計費方案調整"
    fake.list_pages = {
        0: {
            "total": 45,
            "meeting_infos": [
                {"meeting_id": "m1", "meeting_name": "週會", "overview_tc": "- 計費方案調整"},
                {"meeting_id": "m2", "meeting_name": "覆盤", "overview_tc": "- 计费方案调整完成"},
            ],
        }
    }
    async with meeting_context_for(fake) as ctx:
        suggested = await matters.find_suggestions(ctx, AsyncMock(), "m1", 1)

    # The meeting itself is not suggested to itself.
    assert [item.meeting.id for item in suggested.items] == ["meeting-m2"]
    assert (suggested.scanned, suggested.next_page) == (2, 2)


async def test_a_meeting_with_no_text_suggests_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(matters.topics, "read_topics", AsyncMock(return_value=None))
    fake = FakeMeeting()
    fake.record["list"][0]["overview_tc"] = ""
    fake.record["list"][0]["recognition_message"] = []
    fake.record["meeting_info"]["meeting_name"] = "會議_20261207"
    async with meeting_context_for(fake) as ctx:
        suggested = await matters.find_suggestions(ctx, AsyncMock(), "m1", 1)

    assert (suggested.items, suggested.next_page) == ([], None)


# -- in the database ------------------------------------------------------


def _ref(remote_id: str) -> MeetingRef:
    return MeetingRef(id=f"meeting-{remote_id}", title=f"Meeting {remote_id}")


def _link(title: str, *others: str, meeting: str = "m1") -> MatterLink:
    return MatterLink(
        title=title,
        meeting=MeetingLabel(title=f"Meeting {meeting}"),
        meetings=[_ref(o) for o in others],
    )


async def test_a_meeting_is_not_linked_to_itself() -> None:
    # Refused before anything is written: a matter of the meeting alone
    # would link nothing.
    db = AsyncMock()
    with pytest.raises(MeetingMatterSelfLinkError):
        await matters.link(db, 1, "m1", _link("計費", "m2", "m1"))
    db.execute.assert_not_awaited()


async def _user() -> int:
    async with AsyncSessionLocal() as db:
        name = f"matters-{uuid.uuid4().hex[:20]}"
        user = User(name=name, username=name)
        db.add(user)
        await db.commit()
        return user.id


@requires_database
async def test_linking_under_a_name_joins_the_matter_of_that_name() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        await matters.link(db, user_id, "m1", _link("計費", "m2"))
        await matters.link(db, user_id, "m3", _link("計費", "m2", meeting="m3"))
        await db.commit()

        [matter] = (await matters.read_matters(db, user_id, "m3")).items

    assert matter.title == "計費"
    assert sorted(m.id for m in matter.meetings) == ["meeting-m1", "meeting-m2", "meeting-m3"]


@requires_database
async def test_a_matter_holds_no_more_than_the_limit() -> None:
    user_id = await _user()
    others = [f"x{i}" for i in range(matters.MATTER_LIMIT - 1)]
    async with AsyncSessionLocal() as db:
        await matters.link(db, user_id, "m1", _link("滿", *others))
        await db.commit()
        with pytest.raises(MeetingMatterFullError):
            await matters.link(db, user_id, "m2", _link("滿", "x0", meeting="m2"))


@requires_database
async def test_a_matter_left_with_one_meeting_goes() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        await matters.link(db, user_id, "m1", _link("計費", "m2"))
        await db.commit()
        [matter] = (await matters.read_matters(db, user_id, "m1")).items

        await matters.unlink(db, user_id, "m1", matter.id)
        await db.commit()

        assert (await matters.read_matters(db, user_id, "m2")).items == []
        assert await db.scalar(select(MeetingMatter).where(MeetingMatter.id == matter.id)) is None


@requires_database
async def test_only_the_owner_unlinks_a_matter() -> None:
    owner, other = await _user(), await _user()
    async with AsyncSessionLocal() as db:
        await matters.link(db, owner, "m1", _link("計費", "m2"))
        await db.commit()
        [matter] = (await matters.read_matters(db, owner, "m1")).items

        with pytest.raises(MeetingMatterNotFoundError):
            await matters.unlink(db, other, "m1", matter.id)


@requires_database
async def test_a_deleted_meeting_leaves_its_matters() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        await matters.link(db, user_id, "m1", _link("計費", "m2", "m3"))
        await matters.link(db, user_id, "m1", _link("定價", "m2"))
        await db.commit()

        await matters.forget(db, user_id, ["m2"])
        await db.commit()

        [left] = (await matters.read_matters(db, user_id, "m1")).items

    assert left.title == "計費"
    assert [m.id for m in left.meetings] == ["meeting-m1", "meeting-m3"]


@requires_database
async def test_a_rename_shows_in_the_matter() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        await matters.link(db, user_id, "m1", _link("計費", "m2"))
        await matters.rename(db, user_id, "m2", "新名字")
        await db.commit()

        [matter] = (await matters.read_matters(db, user_id, "m1")).items

    assert {m.id: m.title for m in matter.meetings}["meeting-m2"] == "新名字"
