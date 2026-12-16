"""Workspace management is opt-in; publication never changes personal files."""

import asyncio
from argparse import Namespace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.dependencies import get_db
from app.api.public import library, platform_library, user as profile
from app.auth import authenticate_and_get_user
from app.database import AsyncSessionLocal
from app.errors import FileNotOwnedError, LibraryFileNotFoundError
from app.exception_handlers import install_error_handlers
from app.models.library_file import LibraryFile, LibraryFileOrigin
from app.models.team import Team
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.library import LibraryFileRename, PlatformFileCreate, PlatformUploadRequest
from app.services import file_storage
from app.services.library import files
from app.services.session.files import assert_files_owned_by
from scripts.manage_public_library import manage
from tests.conftest import requires_database
from tests.db_fakes import refusal

BASE = "/library/platform/files"
UPLOAD = "/library/platform/upload-url"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(library.router)
    app.include_router(platform_library.router)
    app.include_router(profile.router)
    return app


def test_every_management_action_requires_permission(app):
    app.dependency_overrides[get_db] = lambda: MagicMock()
    app.dependency_overrides[authenticate_and_get_user] = lambda: User(
        id=7, can_create_teams=True, can_manage_public_library=False
    )
    client = TestClient(app)
    for method, path in (
        ("GET", BASE),
        ("POST", UPLOAD),
        ("POST", BASE),
        ("DELETE", BASE + "/1"),
        ("PATCH", BASE + "/1"),
        ("GET", BASE + "/1/download-url"),
        ("PUT", BASE + "/1/public"),
        ("DELETE", BASE + "/1/public"),
    ):
        response = client.request(method, path, json={})
        assert response.status_code == 403
        assert response.json()["error"]["type"] == "public_library_management_denied"


def test_managers_cannot_publish_personal_files_or_register_other_uploads(app):
    app.dependency_overrides[get_db] = lambda: MagicMock()
    app.dependency_overrides[authenticate_and_get_user] = lambda: User(
        id=7, can_manage_public_library=True
    )
    client = TestClient(app)
    for method in ("PUT", "DELETE"):
        assert client.request(method, "/library/files/1/public").status_code == 403
    for key in (f"session-files/{uuid4()}/a.pdf", f"platform-library/{uuid4()}/b.pdf"):
        response = client.post(BASE, json={"filename": "a.pdf", "file_key": key})
        assert response.status_code == 403
        assert response.json()["error"]["type"] == "file_not_owned"


@pytest.mark.parametrize("name", ["", "../guide.pdf", "a\\b", "a" * 256])
def test_all_library_names_require_a_safe_basename(name):
    for schema, fields in (
        (LibraryFileRename, {}),
        (PlatformUploadRequest, {"size_bytes": 12}),
        (PlatformFileCreate, {"file_key": "key"}),
    ):
        with pytest.raises(ValidationError):
            schema(filename=name, **fields)


async def test_registration_uses_storage_size_and_creates_a_platform_draft(monkeypatch):
    key = f"platform-library/{uuid4()}/guide.pdf"
    db = MagicMock(scalar=AsyncMock(return_value=None))
    monkeypatch.setattr(file_storage, "confirmed_sizes", AsyncMock(return_value=[4321]))
    monkeypatch.setattr(file_storage, "retain", AsyncMock())
    file = await files.add_platform(db, 9, file_key=key, filename="guide.pdf")
    assert file.is_platform_owned and file.platform_uploader_id == 9
    assert file.user_id is file.team_id is file.published_at is None
    assert file.size_bytes == 4321
    assert file.origin == LibraryFileOrigin.UPLOAD
    db.add.assert_called_once_with(file)
    file_storage.retain.assert_awaited_once_with(files.PLATFORM_POLICY, [key])


async def test_retries_skip_storage_and_never_restore_a_removed_upload(monkeypatch):
    key = f"platform-library/{uuid4()}/guide.pdf"
    file = LibraryFile(is_platform_owned=True, filename="renamed.pdf", file_key=key)
    db = MagicMock(scalar=AsyncMock(return_value=file))
    monkeypatch.setattr(file_storage, "confirmed_sizes", AsyncMock())
    monkeypatch.setattr(file_storage, "retain", AsyncMock())
    assert await files.add_platform(db, 9, file_key=key, filename="guide.pdf") is file
    file.deleted_at = datetime.now(UTC)
    with pytest.raises(LibraryFileNotFoundError):
        await files.add_platform(db, 9, file_key=key, filename="guide.pdf")
    db.add.assert_not_called()
    file_storage.confirmed_sizes.assert_not_awaited()
    file_storage.retain.assert_not_awaited()


@pytest.mark.parametrize(
    "constraint", ["uq_library_file_platform_file_key", "uq_library_file_platform_filename_live"]
)
async def test_either_unique_index_can_refuse_a_concurrent_retry(monkeypatch, constraint):
    key = f"platform-library/{uuid4()}/guide.pdf"
    winner = LibraryFile(is_platform_owned=True, file_key=key)
    db = MagicMock(scalar=AsyncMock(side_effect=[None, winner]))
    db.begin_nested.return_value.__aexit__.side_effect = refusal(constraint)
    monkeypatch.setattr(file_storage, "confirmed_sizes", AsyncMock(return_value=[12]))
    monkeypatch.setattr(file_storage, "retain", AsyncMock())
    assert await files.add_platform(db, 9, file_key=key, filename="guide.pdf") is winner
    file_storage.retain.assert_not_awaited()


async def test_script_refuses_missing_or_ambiguous_email():
    for matches in ([], [User(id=1), User(id=2)]):
        db = MagicMock(scalars=AsyncMock(), commit=AsyncMock())
        db.scalars.return_value.all = MagicMock(return_value=matches)
        args = Namespace(list=False, email="same@example.com", user_id=None, grant=True)
        assert await manage(db, args) == 1
        db.commit.assert_not_awaited()
        assert all(not user.can_manage_public_library for user in matches)


@requires_database
async def test_platform_file_lifecycle(app, monkeypatch):
    """Real DB, stubbed storage. Run only on a scratch database at head."""
    monkeypatch.setattr(file_storage, "confirmed_sizes", AsyncMock(return_value=[12]))
    monkeypatch.setattr(file_storage, "retain", AsyncMock())
    monkeypatch.setattr(
        file_storage,
        "_signing_client",
        lambda: MagicMock(
            generate_presigned_url=MagicMock(return_value="https://storage.test/file")
        ),
    )
    name = f"{uuid4()}.pdf"
    reader = User(username=uuid4().hex[:20], name="Reader")
    uploader = User(username=uuid4().hex[:20], name="Uploader", email=f"{uuid4()}@example.com")
    editor = User(username=uuid4().hex[:20], name="Editor", can_manage_public_library=True)
    async with AsyncSessionLocal() as db:
        db.add_all([reader, uploader, editor])
        await db.flush()
        private = LibraryFile(
            user_id=reader.id,
            filename=name,
            file_key=f"session-files/{uuid4()}/{name}",
            size_bytes=12,
            origin=LibraryFileOrigin.UPLOAD,
        )
        db.add(private)
        await db.commit()
        assert not reader.can_manage_public_library and not uploader.can_manage_public_library
        args = Namespace(list=False, email=uploader.email.upper(), user_id=None, grant=True)
        assert await manage(db, args) == 0
    actor = uploader

    async def current_user(db=Depends(get_db)):
        return await db.get(User, actor.id)

    app.dependency_overrides[authenticate_and_get_user] = current_user
    public = "/library/public-files"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/me")).json()["can_manage_public_library"]
        assert (await client.put(f"{BASE}/{private.id}/public")).status_code == 404
        signed = await client.post(UPLOAD, json={"filename": name, "size_bytes": 5})
        key = signed.json()["file_key"]
        upload = {"filename": name, "file_key": key}
        draft = await client.post(BASE, json=upload)
        assert draft.status_code == 201, draft.text
        file_id = draft.json()["id"]
        item = f"{BASE}/{file_id}"
        read = f"/library/files/{file_id}"
        assert (await client.get(BASE, params={"search": name})).json()["meta"]["total"] == 1
        assert (await client.get(item + "/download-url")).status_code == 200
        assert (await client.get(public, params={"search": name})).json()["items"] == []
        assert (await client.get(read)).status_code == 404
        async with AsyncSessionLocal() as db:
            with pytest.raises(FileNotOwnedError):
                await assert_files_owned_by(db, user_id=reader.id, file_keys=[key])
            args.grant = False
            assert await manage(db, args) == 0
        profile_update = await client.patch("/me", json={"can_manage_public_library": True})
        assert profile_update.json()["can_manage_public_library"] is False
        assert (await client.put(item + "/public")).status_code == 403
        assert (await client.get(item + "/download-url")).status_code == 403
        assert (await client.post(BASE, json=upload)).status_code == 403
        actor = editor
        another = {"filename": name, "file_key": f"platform-library/{uuid4()}/{name}"}
        assert (await client.post(BASE, json=another)).status_code == 409
        assert (await client.put(item + "/public")).status_code == 204
        async with AsyncSessionLocal() as db:
            await db.delete(uploader)
            await db.commit()
            assert (await db.get(LibraryFile, file_id)).platform_uploader_id is None
            await assert_files_owned_by(db, user_id=reader.id, file_keys=[key])
        actor = reader
        (row,) = (await client.get(public, params={"search": name})).json()["items"]
        assert row["publisher"] == "HKGAI Office" and not row["mine"]
        assert "platform_uploader_id" not in row
        assert (await client.get(read + "/download-url")).status_code == 200
        assert (await client.patch(read, json={"filename": "renamed.pdf"})).status_code == 404
        assert (await client.delete(read)).status_code == 404
        actor = editor
        assert (await client.delete(item)).status_code == 409
        assert (await client.patch(item, json={"filename": f"new-{name}"})).status_code == 204
        retry = await client.post(BASE, json=upload)
        assert retry.status_code == 201
        assert retry.json()["id"] == file_id
        assert retry.json()["filename"] == f"new-{name}"
        assert retry.json()["published_at"] == row["published_at"]
        file_storage.retain.assert_awaited_once()
        assert (await client.delete(item + "/public")).status_code == 204
        assert (await client.get(read)).status_code == 404
        assert (await client.delete(item)).status_code == 204
        assert (await client.put(item + "/public")).status_code == 404
        assert (await client.post(BASE, json=upload)).status_code == 404
        assert (await client.post(BASE, json=another)).status_code == 201


@requires_database
async def test_publish_and_delete_cannot_both_win(app):
    name = f"{uuid4()}.pdf"
    draft = LibraryFile(
        is_platform_owned=True,
        filename=name,
        file_key=f"platform-library/{uuid4()}/{name}",
        size_bytes=12,
        origin=LibraryFileOrigin.UPLOAD,
    )
    async with AsyncSessionLocal.begin() as db:
        db.add(draft)

    barrier = asyncio.Barrier(2)

    async def manager(request: Request):
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return User(id=1 if request.method == "PUT" else 2, can_manage_public_library=True)

    app.dependency_overrides[authenticate_and_get_user] = manager
    item = f"{BASE}/{draft.id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        publish, delete = await asyncio.gather(client.put(item + "/public"), client.delete(item))

    assert (publish.status_code, delete.status_code) in {(204, 409), (404, 204)}
    async with AsyncSessionLocal() as db:
        stored = await db.get(LibraryFile, draft.id)
        assert (stored.published_at is not None) == (publish.status_code == 204)
        assert (stored.deleted_at is not None) == (delete.status_code == 204)


@requires_database
async def test_concurrent_registration_keeps_one_row_and_allows_other_libraries(monkeypatch):
    name = f"{uuid4()}.pdf"
    key = f"platform-library/{uuid4()}/{name}"
    manager = User(username=uuid4().hex[:20], name="Manager", can_manage_public_library=True)
    async with AsyncSessionLocal.begin() as db:
        db.add(manager)

    # Neither transaction can insert until both have observed an unused key.
    barrier = asyncio.Barrier(2)

    async def sizes(policy, keys):
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return [12]

    monkeypatch.setattr(file_storage, "confirmed_sizes", sizes)
    monkeypatch.setattr(file_storage, "retain", AsyncMock())

    async def register():
        async with AsyncSessionLocal.begin() as db:
            file = await files.add_platform(db, manager.id, file_key=key, filename=name)
            return file.id

    first, second = await asyncio.gather(register(), register())
    assert first == second
    file_storage.retain.assert_awaited_once()

    async with AsyncSessionLocal() as db:
        platform = await files.get_platform(db, first)
        assert platform.platform_uploader_id == manager.id
        files.set_published(platform, True)
        team = Team(name="Team", created_by=manager.id)
        db.add(team)
        await db.flush()
        for team_id in (None, team.id):
            db.add(
                LibraryFile(
                    user_id=manager.id,
                    team_id=team_id,
                    filename=name,
                    file_key=key,
                    size_bytes=12,
                    origin=LibraryFileOrigin.UPLOAD,
                )
            )
        await db.flush()
        rows = (await db.scalars(select(LibraryFile).where(LibraryFile.file_key == key))).all()
        assert len(rows) == 3
        assert [row.id for row in rows if row.is_platform_owned] == [first]
        files.set_published(platform, False)
        await files.remove(db, platform)
        await db.flush()
        with pytest.raises(IntegrityError, match="uq_library_file_platform_file_key"):
            db.add(
                LibraryFile(
                    is_platform_owned=True,
                    filename=f"other-{name}",
                    file_key=key,
                    size_bytes=12,
                    origin=LibraryFileOrigin.UPLOAD,
                )
            )
            await db.flush()
