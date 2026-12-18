"""A bundle no skill points at any more is deleted — unless a live turn
pinned it.

A pick snapshots ``bundle_key`` at enqueue — or at steering, on the queue
row — and the worker stages the bundle only when the model invokes the
skill, so removing the object while that turn is queued or running would
fail it. Deleting a skill and replacing its bundle both release this way.
"""

from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.dialects import postgresql

from app.services import skill_registration


async def _release(monkeypatch, *, pinned: bool) -> MagicMock:
    monkeypatch.setattr(
        skill_registration, "_pinned_by_a_live_turn", AsyncMock(return_value=pinned)
    )
    delete = MagicMock()
    monkeypatch.setattr(skill_registration.file_storage, "delete", delete)

    await skill_registration.release_bundle(AsyncMock(), "custom/7/x/u/x.zip")
    return delete


async def test_a_pinned_bundle_is_kept(monkeypatch):
    delete = await _release(monkeypatch, pinned=True)

    delete.assert_not_called()


async def test_an_unpinned_bundle_is_removed(monkeypatch):
    delete = await _release(monkeypatch, pinned=False)

    delete.assert_called_once_with(skill_registration.SKILL_POLICY, "custom/7/x/u/x.zip")


async def test_a_failed_delete_is_not_raised(monkeypatch):
    # The caller's database change has committed; a leftover object only
    # costs storage.
    monkeypatch.setattr(skill_registration, "_pinned_by_a_live_turn", AsyncMock(return_value=False))
    monkeypatch.setattr(
        skill_registration.file_storage, "delete", MagicMock(side_effect=OSError("down"))
    )

    await skill_registration.release_bundle(AsyncMock(), "custom/7/x/u/x.zip")


async def test_only_live_turns_count_as_pinning():
    db = AsyncMock()
    db.scalar.return_value = False

    await skill_registration._pinned_by_a_live_turn(db, "custom/7/x/u/x.zip")

    sql = str(db.scalar.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "session_turn.status IN" in sql
    assert "session_turn.skills @>" in sql


async def test_a_message_steered_into_a_live_turn_pins_too():
    # Its snapshot is on the queue row, not the turn's, until the turn ends.
    db = AsyncMock()
    db.scalar.return_value = False

    await skill_registration._pinned_by_a_live_turn(db, "custom/7/x/u/x.zip")

    sql = str(db.scalar.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "session_turn.id = queued_message.steer_turn_id" in sql
    assert "queued_message.skill_snapshots @>" in sql
