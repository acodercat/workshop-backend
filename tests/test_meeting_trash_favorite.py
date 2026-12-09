"""Trash hides favorites; restore brings favorite back when it was on at trash time."""

import uuid

from app.database import AsyncSessionLocal
from app.models.meeting_trash_favorite import MeetingTrashFavorite
from app.models.user import User
from app.services.meeting import hosted, trash_favorite
from app.services.meeting.context import MeetingContext
from tests.conftest import requires_database
from tests.meeting_fakes import FakeMeeting, meeting_context_for

pytestmark = requires_database


async def _user() -> int:
    async with AsyncSessionLocal() as db:
        name = f"trash-fav-{uuid.uuid4().hex[:20]}"
        user = User(name=name, username=name)
        db.add(user)
        await db.commit()
        return user.id


async def _favorite(ctx: MeetingContext) -> None:
    async with AsyncSessionLocal() as db:
        await hosted.set_favorite(ctx, db, "m1", True)
        await db.commit()


async def test_trashing_a_favorite_unfavorites_and_remembers() -> None:
    fake = FakeMeeting()
    async with meeting_context_for(fake, user_id=await _user()) as ctx:
        await _favorite(ctx)
        async with AsyncSessionLocal() as db:
            await hosted.set_trashed(ctx, db, "m1", True)
            await db.commit()
            assert await trash_favorite.kept(db, ctx.user_id, "m1")

    assert fake.record["meeting_info"]["trash"] == 1
    assert fake.record["meeting_info"]["favorite"] == 0


async def test_restoring_brings_favorite_back() -> None:
    fake = FakeMeeting()
    async with meeting_context_for(fake, user_id=await _user()) as ctx:
        await _favorite(ctx)
        async with AsyncSessionLocal() as db:
            await hosted.set_trashed(ctx, db, "m1", True)
            await db.commit()
            await hosted.set_trashed(ctx, db, "m1", False)
            await db.commit()
            assert not await trash_favorite.kept(db, ctx.user_id, "m1")

    assert fake.record["meeting_info"]["trash"] == 0
    assert fake.record["meeting_info"]["favorite"] == 1


async def test_trashing_without_favorite_does_not_remember() -> None:
    fake = FakeMeeting()
    async with meeting_context_for(fake, user_id=await _user()) as ctx:
        async with AsyncSessionLocal() as db:
            await hosted.set_trashed(ctx, db, "m1", True)
            await db.commit()
            assert not await trash_favorite.kept(db, ctx.user_id, "m1")

    assert fake.record["meeting_info"]["favorite"] == 0


async def test_unfavorite_in_bin_clears_restore() -> None:
    fake = FakeMeeting()
    async with meeting_context_for(fake, user_id=await _user()) as ctx:
        await _favorite(ctx)
        async with AsyncSessionLocal() as db:
            await hosted.set_trashed(ctx, db, "m1", True)
            await hosted.set_favorite(ctx, db, "m1", False)
            await db.commit()
            assert not await trash_favorite.kept(db, ctx.user_id, "m1")
            await hosted.set_trashed(ctx, db, "m1", False)
            await db.commit()

    assert fake.record["meeting_info"]["favorite"] == 0


async def test_forget_drops_rows_for_deleted_meetings() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        db.add(MeetingTrashFavorite(user_id=user_id, meeting_id="gone"))
        await db.commit()
        await trash_favorite.forget(db, user_id, ["gone"])
        await db.commit()
        assert await db.get(MeetingTrashFavorite, (user_id, "gone")) is None
