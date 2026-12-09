"""Saving over a meeting's minutes keeps those replaced, and restoring puts
them back — itself a save, so restoring again undoes it."""

import uuid

import pytest

from app.database import AsyncSessionLocal
from app.errors import MeetingMinutesBackupNotFoundError
from app.models.user import User
from app.services.meeting import hosted, minutes_backup
from app.services.meeting.context import MeetingContext
from tests.conftest import requires_database
from tests.meeting_fakes import FakeMeeting, library_holding, meeting_context_for

pytestmark = requires_database


async def _user() -> int:
    async with AsyncSessionLocal() as db:
        name = f"minutes-{uuid.uuid4().hex[:20]}"
        user = User(name=name, username=name)
        db.add(user)
        await db.commit()
        return user.id


async def _revision(ctx: MeetingContext) -> str:
    detail = await hosted.meeting_detail(ctx, library_holding(), "m1")
    assert detail.remote is not None
    return detail.remote.revision


async def test_a_save_keeps_the_minutes_it_replaced() -> None:
    fake = FakeMeeting()
    fake.record["list"][0]["overview_en"] = "Old minutes"
    async with meeting_context_for(fake, user_id=await _user()) as ctx:
        async with AsyncSessionLocal() as db:
            await minutes_backup.save_minutes(
                ctx, db, "m1", content="新紀要", revision=await _revision(ctx)
            )
            await db.commit()
            assert await minutes_backup.read_backup(db, ctx.user_id, "m1") is not None

            await minutes_backup.restore(ctx, db, "m1", revision=await _revision(ctx))
            await db.commit()

    # Every language comes back, not only the one saved over.
    record = fake.record["list"][0]
    assert (record["overview_tc"], record["overview_en"]) == ("舊紀要", "Old minutes")


async def test_restoring_again_undoes_the_restore() -> None:
    fake = FakeMeeting()
    async with meeting_context_for(fake, user_id=await _user()) as ctx:
        async with AsyncSessionLocal() as db:
            await minutes_backup.save_minutes(
                ctx, db, "m1", content="新紀要", revision=await _revision(ctx)
            )
            await minutes_backup.restore(ctx, db, "m1", revision=await _revision(ctx))
            await minutes_backup.restore(ctx, db, "m1", revision=await _revision(ctx))
            await db.commit()

    assert fake.record["list"][0]["overview_tc"] == "新紀要"


async def test_nothing_to_restore_before_a_save() -> None:
    async with meeting_context_for(FakeMeeting(), user_id=await _user()) as ctx:
        async with AsyncSessionLocal() as db:
            assert await minutes_backup.read_backup(db, ctx.user_id, "m1") is None
            with pytest.raises(MeetingMinutesBackupNotFoundError):
                await minutes_backup.restore(ctx, db, "m1", revision=await _revision(ctx))


async def test_a_deleted_meeting_keeps_nothing() -> None:
    async with meeting_context_for(FakeMeeting(), user_id=await _user()) as ctx:
        async with AsyncSessionLocal() as db:
            await minutes_backup.save_minutes(
                ctx, db, "m1", content="新紀要", revision=await _revision(ctx)
            )
            await minutes_backup.forget(db, ctx.user_id, ["m1"])
            await db.commit()

            assert await minutes_backup.read_backup(db, ctx.user_id, "m1") is None
