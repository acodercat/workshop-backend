"""Owner and recipient routes against migrated Postgres, with in-memory file bytes."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI

from app.api.dependencies import get_redis
from app.api.public import session as owner, share as public
from app.auth import authenticate_and_get_user
from app.database import AsyncSessionLocal
from app.exception_handlers import install_error_handlers
from app.models.message import Message, MessageRole
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.session_files import SessionFile, SessionFileOrigin
from app.models.session_share import SessionShare
from app.models.user import User
from app.services import file_storage
from app.services.session import sharing
from tests.conftest import requires_database

pytestmark = requires_database


@pytest.fixture
async def client(test_user, monkeypatch):
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(owner.router)
    app.include_router(public.router)
    app.dependency_overrides[authenticate_and_get_user] = lambda: User(id=test_user["id"])
    app.dependency_overrides[get_redis] = lambda: AsyncMock()
    monkeypatch.setattr(owner.limiter, "enabled", False)
    monkeypatch.setattr(owner.credits, "settle_open_for_session", AsyncMock())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        yield api


@pytest.fixture
async def conversation(test_user):
    async with AsyncSessionLocal() as db:
        session = Session(
            user_id=test_user["id"],
            title="A",
            model_id="test",
            agent_type=AgentType.FULL,
            tier=Tier.FAST,
            status=SessionStatus.COMPLETE,
            share_snapshot_required=True,
        )
        db.add(session)
        await db.flush()
        db.add(
            Message(
                session_id=session.id,
                role=MessageRole.USER,
                blocks=[
                    {"type": "text", "content": "report A", "files": [{"file_key": "input.csv"}]}
                ],
            )
        )
        await db.commit()
        return session


async def append(session_id, content, *, status=SessionStatus.COMPLETE):
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id, with_for_update=True)
        session.title = content
        session.status = status
        db.add(
            Message(
                session_id=session_id,
                role=MessageRole.ASSISTANT,
                blocks=[{"type": "text", "content": content}],
            )
        )
        await db.commit()


async def publish(client, path, **body):
    settings = (await client.get(f"{path}/settings")).raise_for_status().json()
    assert settings["snapshot_required"] and settings["latest_message_id"]
    response = await client.post(
        path, json={"expected_message_id": settings["latest_message_id"], **body}
    )
    share = response.raise_for_status().json()
    assert share["is_snapshot"]
    return f"/shares/{share['token']}"


async def test_snapshot_freezes_title_status_messages_and_requires_fresh_confirmation(
    client, conversation
):
    path = f"/sessions/{conversation.id}/share"
    settings = (await client.get(f"{path}/settings")).json()
    assert settings["share"] is None
    assert (await client.post(path, json={})).status_code == 409
    link = await publish(client, path)
    first = (await client.get(link)).raise_for_status().json()
    assert first["title"] == "A" and first["status"] == "COMPLETE"
    assert len(first["messages"]) == 1
    await append(conversation.id, "report B", status=SessionStatus.RUNNING)
    assert (await client.get(link)).json() == first
    stale = {"expected_message_id": settings["latest_message_id"]}
    busy = await client.post(path, json=stale)
    assert busy.status_code == 409 and busy.json()["error"]["type"] == "generation_in_progress"
    await append(conversation.id, "manual reply", status=SessionStatus.FAILED)
    conflict = await client.post(path, json=stale)
    assert (
        conflict.status_code == 409 and conflict.json()["error"]["type"] == "share_snapshot_changed"
    )
    assert (await client.get(link)).json() == first
    updated = await publish(client, path)
    assert (await client.get(link)).status_code == 404
    latest = (await client.get(updated)).json()
    assert latest["status"] == "FAILED" and len(latest["messages"]) == 3
    assert (await client.delete(path)).status_code == 204
    assert (await client.get(updated)).status_code == 404


async def test_live_session_keeps_existing_contract_and_shows_followups(client, conversation):
    path = f"/sessions/{conversation.id}/share"
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, conversation.id)
        session.share_snapshot_required = False
        session.status = SessionStatus.RUNNING
        await db.commit()
    assert (await client.get(path)).json() is None
    assert not (await client.get(f"{path}/settings")).json()["snapshot_required"]
    share = (await client.post(path, json={})).raise_for_status().json()
    assert not share["is_snapshot"]
    await append(conversation.id, "new title")
    current = (await client.get(f"/shares/{share['token']}")).json()
    assert current["title"] == "new title" and len(current["messages"]) == 2
    assert (await client.get(path)).json() == share


async def test_unconfirmed_legacy_link_is_hidden_and_owner_can_replace_it(client, conversation):
    path = f"/sessions/{conversation.id}/share"
    async with AsyncSessionLocal() as db:
        db.add(SessionShare(session_id=conversation.id, token="legacy"))
        await db.commit()
    assert (await client.get("/shares/legacy")).status_code == 404
    assert (await client.get(path)).json() is None
    settings = (await client.get(f"{path}/settings")).json()
    assert settings["previous_link_revoked"] and settings["share"] is None
    await publish(client, path)
    assert not (await client.get(f"{path}/settings")).json()["previous_link_revoked"]


async def test_empty_session_and_nonowner_cannot_publish(client, conversation, test_user):
    path = f"/sessions/{conversation.id}/share"
    async with AsyncSessionLocal() as db:
        empty = Session(
            user_id=test_user["id"],
            model_id="test",
            agent_type=AgentType.FULL,
            tier=Tier.FAST,
            status=SessionStatus.IDLE,
            share_snapshot_required=True,
        )
        db.add(empty)
        await db.commit()
    assert (await client.post(f"/sessions/{empty.id}/share", json={})).status_code == 409
    test_user["id"] = -1
    assert (await client.get(f"{path}/settings")).status_code == 404
    assert (await client.post(path, json={})).status_code == 404


@pytest.fixture
async def objects(conversation, monkeypatch):
    files = {"input.csv": b"data", "report.html": b"A", "queued.html": b"private"}
    async with AsyncSessionLocal() as db:
        for key in files:
            db.add(
                SessionFile(
                    session_id=conversation.id,
                    user_id=conversation.user_id,
                    file_key=key,
                    origin=SessionFileOrigin.DELIVERABLE
                    if key == "report.html"
                    else SessionFileOrigin.UPLOAD,
                )
            )
        db.add(
            Message(
                session_id=conversation.id,
                role=MessageRole.ASSISTANT,
                blocks=[
                    {"type": "tool_use", "args": {"files": [{"file_key": "queued.html"}]}},
                    {
                        "type": "tool_result",
                        "files": [{"file_key": "report.html"}, {"file_key": "unbound"}],
                    },
                ],
            )
        )
        await db.commit()
    monkeypatch.setattr(
        file_storage, "copy", lambda policy, src, dest: files.update({dest: files[src]})
    )
    monkeypatch.setattr(file_storage, "delete", lambda policy, key: files.pop(key, None))
    monkeypatch.setattr(file_storage, "generate_download_url", lambda policy, key, name: (key, 60))
    monkeypatch.setattr(file_storage, "generate_inline_url", lambda policy, key: (key, 60))
    return files


async def test_password_and_file_boundaries_apply_to_both_signers(client, conversation, objects):
    path = f"/sessions/{conversation.id}/share"
    link = await publish(client, path, password="abc")
    assert (await client.get(link)).status_code == 401
    unlock = await client.post(f"{link}/access-tokens", json={"password": "abc"})
    headers = {"Authorization": f"Bearer {unlock.raise_for_status().json()['access_token']}"}
    assert (await client.get(link, headers=headers)).status_code == 200
    objects["report.html"] = b"B"
    async with AsyncSessionLocal() as db:
        db.add(
            SessionFile(
                session_id=conversation.id,
                user_id=conversation.user_id,
                file_key="later.html",
                origin=SessionFileOrigin.DELIVERABLE,
            )
        )
        db.add(
            Message(
                session_id=conversation.id,
                role=MessageRole.ASSISTANT,
                blocks=[{"type": "tool_result", "files": [{"file_key": "later.html"}]}],
            )
        )
        await db.commit()
    for action in ("download", "preview"):
        url = f"{link}/files/{action}-url"
        params = {"file_key": "report.html", "filename": "report.html"}
        assert (await client.get(url, params=params)).status_code == 401
        visible = (await client.get(url, params=params, headers=headers)).raise_for_status().json()
        assert visible["file_key"] == "report.html"
        assert objects[visible[f"{action}_url"]] == b"A"
        for hidden in ("later.html", "queued.html", "unbound"):
            params["file_key"] = hidden
            assert (await client.get(url, params=params, headers=headers)).status_code == 403
    assert len(objects) == 5
    assert (await client.delete(f"/sessions/{conversation.id}")).status_code == 204
    assert (await client.get(link, headers=headers)).status_code == 404
    assert set(objects) == {"input.csv", "report.html", "queued.html"}


async def test_rotation_replaces_file_copies_and_preserves_legacy_preview(
    client, conversation, objects
):
    path = f"/sessions/{conversation.id}/share"
    objects["office.pdf"] = b"preview"
    async with AsyncSessionLocal() as db:
        db.add(
            SessionFile(
                session_id=conversation.id,
                user_id=conversation.user_id,
                file_key="office.pdf",
                origin=SessionFileOrigin.INTERNAL,
            )
        )
        db.add(
            Message(
                session_id=conversation.id,
                role=MessageRole.ASSISTANT,
                blocks=[
                    {
                        "type": "tool_result",
                        "files": [{"file_key": "old.doc", "preview_file_key": "office.pdf"}],
                    }
                ],
            )
        )
        await db.commit()
    original_keys = set(objects)
    first = await publish(client, path)
    first_files = set(objects) - original_keys
    assert len(first_files) == 3
    objects["office.pdf"] = b"updated"
    params = {"filename": "office.pdf", "file_key": "office.pdf"}
    download = await client.get(f"{first}/files/download-url", params=params)
    assert objects[download.json()["download_url"]] == b"preview"
    second = await publish(client, path)
    assert first_files.isdisjoint(objects)
    assert (await client.get(f"{first}/files/download-url", params=params)).status_code == 404
    download = await client.get(f"{second}/files/download-url", params=params)
    assert objects[download.json()["download_url"]] == b"updated"
    assert (await client.delete(path)).status_code == 204
    assert set(objects) == original_keys


async def test_turn_during_copy_cancels_rotation_and_keeps_original_link(
    client, conversation, objects, monkeypatch
):
    path = f"/sessions/{conversation.id}/share"
    link = await publish(client, path)
    before = objects.copy()
    settings = (await client.get(f"{path}/settings")).json()
    copy_files = sharing.copy_snapshot_files

    async def copy_while_chatting(keys):
        # A separate transaction can acquire the session lock during the copy.
        await asyncio.wait_for(append(conversation.id, "next run"), timeout=3)
        return await copy_files(keys)

    monkeypatch.setattr(sharing, "copy_snapshot_files", copy_while_chatting)
    result = await client.post(path, json={"expected_message_id": settings["latest_message_id"]})
    assert result.status_code == 409
    assert objects == before
    assert (await client.get(link)).json()["title"] == "A"


async def test_revoke_during_copy_wins_over_pending_rotation(
    client, conversation, objects, monkeypatch
):
    path = f"/sessions/{conversation.id}/share"
    originals = objects.copy()
    await publish(client, path)
    settings = (await client.get(f"{path}/settings")).json()
    copy_files = sharing.copy_snapshot_files

    async def copy_during_revoke(keys):
        assert (await client.delete(path)).status_code == 204
        return await copy_files(keys)

    monkeypatch.setattr(sharing, "copy_snapshot_files", copy_during_revoke)
    response = await client.post(path, json={"expected_message_id": settings["latest_message_id"]})
    assert response.status_code == 409
    assert (await client.get(path)).json() is None
    assert objects == originals


async def test_copy_failure_rolls_back_partial_files_without_rotating(
    client, conversation, objects, monkeypatch
):
    path = f"/sessions/{conversation.id}/share"
    link = await publish(client, path)
    before = objects.copy()
    settings = (await client.get(f"{path}/settings")).json()

    def fail_report_copy(policy, src, dest):
        if src == "report.html":
            raise ClientError({"Error": {"Code": "InternalError"}}, "CopyObject")
        objects[dest] = objects[src]

    monkeypatch.setattr(file_storage, "copy", fail_report_copy)
    response = await client.post(path, json={"expected_message_id": settings["latest_message_id"]})
    assert response.status_code == 502
    assert objects == before
    assert (await client.get(link)).status_code == 200
