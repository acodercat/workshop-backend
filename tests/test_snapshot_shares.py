"""Snapshot invariants that run without PostgreSQL or external storage."""

import asyncio
import threading
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.errors import FileNotInSessionError, GenerationInProgressError, ShareSnapshotChangedError
from app.models.session import Session, SessionStatus
from app.models.session_share import SessionShare
from app.services import file_storage
from app.services.session import sharing


@pytest.mark.parametrize("expected", [None, "9", "11"])
async def test_snapshot_cannot_silently_accept_a_different_boundary(expected):
    db = AsyncMock()
    db.scalar.return_value = 10
    session = Session(id=uuid4(), status=SessionStatus.COMPLETE)
    with pytest.raises(ShareSnapshotChangedError):
        await sharing.confirm_snapshot(db, session, expected)


async def test_running_is_refused_even_if_the_prompt_was_confirmed():
    session = Session(id=uuid4(), status=SessionStatus.RUNNING)
    with pytest.raises(GenerationInProgressError):
        await sharing.confirm_snapshot(AsyncMock(), session, "10")


async def test_snapshot_uses_exact_bigint_id():
    db = AsyncMock()
    db.scalar.return_value = 9007199254740993
    session = Session(id=uuid4(), status=SessionStatus.CANCELLED)
    assert await sharing.confirm_snapshot(db, session, "9007199254740993") == 9007199254740993


async def test_same_session_binding_alone_grants_only_live_links(monkeypatch):
    bound = AsyncMock()
    monkeypatch.setattr(sharing, "assert_file_belongs_to_session", bound)
    db = AsyncMock()
    session_id = uuid4()
    live = SessionShare(session_id=session_id)
    frozen = SessionShare(session_id=session_id, snapshot_message_id=10, snapshot_files={})
    assert await sharing.shared_file_key(db, live, "later.pdf") == "later.pdf"
    with pytest.raises(FileNotInSessionError):
        await sharing.shared_file_key(db, frozen, "later.pdf")
    bound.assert_awaited_with(db, session_id=session_id, file_key="later.pdf")


async def test_storage_copies_are_private_unique_and_keep_preview_extensions(monkeypatch):
    storage = Mock()
    monkeypatch.setattr(file_storage, "_ops_client", lambda: storage)
    keys = [f"outputs/{i}/report.html" for i in range(19)]
    copies = await sharing.copy_snapshot_files(keys)
    assert set(copies) == set(keys) and len(set(copies.values())) == len(keys)
    assert all(
        key.startswith("share-snapshots/") and key.endswith(".html") for key in copies.values()
    )
    assert {
        call.kwargs["CopySource"]["Key"]: call.kwargs["Key"]
        for call in storage.copy_object.call_args_list
    } == copies
    await sharing.discard_snapshot_files(copies)
    assert {call.kwargs["Key"] for call in storage.delete_object.call_args_list} == set(
        copies.values()
    )


async def test_cancelled_copy_finishes_before_cleanup(monkeypatch):
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    operations = []

    def copy(policy, source, target):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=3)
        operations.append(("copy", target))

    monkeypatch.setattr(file_storage, "copy", copy)
    monkeypatch.setattr(
        file_storage, "delete", lambda policy, key: operations.append(("delete", key))
    )
    task = asyncio.create_task(sharing.copy_snapshot_files(["a.pdf"]))
    await asyncio.wait_for(started.wait(), timeout=3)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [action for action, _ in operations] == ["copy", "delete"]
    assert operations[0][1] == operations[1][1] != "a.pdf"
