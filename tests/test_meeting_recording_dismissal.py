"""Dismissing a failed recording: only a failure goes, and its upload is let
go only once the row is gone."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.errors import RecordingConflictError
from app.models.meeting_recording import RecordingError, RecordingStatus
from app.services.meeting import recordings


def _row(status: RecordingStatus, media_key: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        error=RecordingError.SERVICE_UNAVAILABLE if status == RecordingStatus.FAILED else None,
        media_key=media_key,
    )


@pytest.fixture
def owned(monkeypatch):
    def arrange(row: SimpleNamespace) -> None:
        monkeypatch.setattr(recordings, "_owned", AsyncMock(return_value=row))

    return arrange


@pytest.mark.parametrize(
    "status", [RecordingStatus.RECORDING, RecordingStatus.ARCHIVING, RecordingStatus.ARCHIVED]
)
async def test_only_a_failed_recording_can_be_dismissed(owned, status) -> None:
    owned(_row(status))
    db = AsyncMock()

    with pytest.raises(RecordingConflictError):
        await recordings.dismiss(db, 1, "r")

    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


async def test_a_dismissed_upload_is_deleted_after_the_row(owned, monkeypatch) -> None:
    owned(_row(RecordingStatus.FAILED, media_key="meeting-media/a.mp3"))
    order: list[str] = []
    db = AsyncMock()
    db.delete.side_effect = lambda _row: order.append("delete-row")
    db.commit.side_effect = lambda: order.append("commit")
    storage = MagicMock(side_effect=lambda _policy, key: order.append(f"delete-object {key}"))
    monkeypatch.setattr(recordings.file_storage, "delete", storage)

    await recordings.dismiss(db, 1, "r")

    assert order == ["delete-row", "commit", "delete-object meeting-media/a.mp3"]


async def test_a_storage_failure_does_not_undo_the_dismissal(owned, monkeypatch) -> None:
    owned(_row(RecordingStatus.FAILED, media_key="meeting-media/a.mp3"))
    db = AsyncMock()
    monkeypatch.setattr(
        recordings.file_storage, "delete", MagicMock(side_effect=RuntimeError("down"))
    )

    await recordings.dismiss(db, 1, "r")

    db.commit.assert_awaited_once()


async def test_a_live_recording_has_no_object_to_delete(owned, monkeypatch) -> None:
    owned(_row(RecordingStatus.FAILED))
    storage = MagicMock()
    monkeypatch.setattr(recordings.file_storage, "delete", storage)

    await recordings.dismiss(AsyncMock(), 1, "r")

    storage.assert_not_called()
