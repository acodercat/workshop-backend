"""Trash hides favorites; restore brings favorite back when it was on at trash time."""

import uuid

import pytest

from app.database import AsyncSessionLocal
from app.models.meeting_trash_favorite import MeetingTrashFavorite
from app.models.user import User
from app.services.meeting import hosted, trash_favorite
from tests.conftest import requires_database
from tests.meeting_fakes import FakeMeeting, meeting_context_for


class _Kept:
    """:mod:`trash_favorite` over a set, for the rules ``hosted`` applies."""

    def __init__(self) -> None:
        self.ids: set[str] = set()

    async def keep(self, db: object, user_id: int, remote_id: str) -> None:
        self.ids.add(remote_id)

    async def kept(self, db: object, user_id: int, remote_id: str) -> bool:
        return remote_id in self.ids

    async def forget(self, db: object, user_id: int, remote_ids: list[str]) -> None:
        self.ids.difference_update(remote_ids)


@pytest.fixture
def kept(monkeypatch: pytest.MonkeyPatch) -> _Kept:
    store = _Kept()
    for name in ("keep", "kept", "forget"):
        monkeypatch.setattr(hosted.trash_favorite, name, getattr(store, name))
    return store


async def test_trashing_a_favorite_unfavorites_and_remembers(kept: _Kept) -> None:
    fake = FakeMeeting()
    async with meeting_context_for(fake) as ctx:
        await hosted.set_favorite(ctx, None, "m1", True)
        await hosted.set_trashed(ctx, None, "m1", True)

    assert kept.ids == {"m1"}
    assert fake.record["meeting_info"]["trash"] == 1
    assert fake.record["meeting_info"]["favorite"] == 0


async def test_restoring_brings_favorite_back(kept: _Kept) -> None:
    fake = FakeMeeting()
    async with meeting_context_for(fake) as ctx:
        await hosted.set_favorite(ctx, None, "m1", True)
        await hosted.set_trashed(ctx, None, "m1", True)
        await hosted.set_trashed(ctx, None, "m1", False)

    assert kept.ids == set()
    assert fake.record["meeting_info"]["trash"] == 0
    assert fake.record["meeting_info"]["favorite"] == 1


async def test_trashing_without_favorite_does_not_remember(kept: _Kept) -> None:
    fake = FakeMeeting()
    async with meeting_context_for(fake) as ctx:
        await hosted.set_trashed(ctx, None, "m1", True)

    assert kept.ids == set()
    assert fake.record["meeting_info"]["favorite"] == 0


async def test_unfavorite_in_bin_clears_restore(kept: _Kept) -> None:
    fake = FakeMeeting()
    async with meeting_context_for(fake) as ctx:
        await hosted.set_favorite(ctx, None, "m1", True)
        await hosted.set_trashed(ctx, None, "m1", True)
        await hosted.set_favorite(ctx, None, "m1", False)
        assert kept.ids == set()
        await hosted.set_trashed(ctx, None, "m1", False)

    assert fake.record["meeting_info"]["favorite"] == 0


async def _user() -> int:
    async with AsyncSessionLocal() as db:
        name = f"trash-fav-{uuid.uuid4().hex[:20]}"
        user = User(name=name, username=name)
        db.add(user)
        await db.commit()
        return user.id


@requires_database
async def test_keeping_twice_keeps_one_row_and_forget_drops_it() -> None:
    user_id = await _user()
    async with AsyncSessionLocal() as db:
        await trash_favorite.keep(db, user_id, "m1")
        await trash_favorite.keep(db, user_id, "m1")
        await db.commit()
        assert await trash_favorite.kept(db, user_id, "m1")
        await trash_favorite.forget(db, user_id, ["m1"])
        await db.commit()
        assert await db.get(MeetingTrashFavorite, (user_id, "m1")) is None
