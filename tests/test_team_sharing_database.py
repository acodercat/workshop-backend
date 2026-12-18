"""Account grants for team tasks, using real session tokens and disposable users."""

import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import delete

from app.api.public import session as owner_api, share as reader_api
from app.auth import create_share_view_token
from app.database import AsyncSessionLocal
from app.errors import (
    ShareAccessDeniedError,
    ShareLoginRequiredError,
    ShareNotFoundError,
    ShareRecipientsError,
    ShareSnapshotChangedError,
)
from app.models import IdentitySession, Session, SessionFile, User, UserIdentity
from app.models.message import Message, MessageRole
from app.models.session import AgentType, SessionStatus, Tier
from app.models.session_files import SessionFileOrigin
from app.schemas.session_share import ShareAccessTokenRequest, ShareCreate
from app.services.identity.tokens import create_access_token
from tests.conftest import requires_database

pytestmark = requires_database


def _bearer(token):
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


@pytest.fixture
async def accounts():
    users = []
    tokens = []
    async with AsyncSessionLocal() as db:
        for _ in range(3):
            name = f"share-{secrets.token_hex(6)}"
            user = User(name=name, username=name, email=f"{name}@example.com")
            db.add(user)
            await db.flush()
            identity = UserIdentity(user_id=user.id, provider="test", issuer="test", subject=name)
            db.add(identity)
            await db.flush()
            expires_at = datetime.now(UTC) + timedelta(hours=1)
            login = IdentitySession(
                user_id=user.id, identity_id=identity.id, credential="unused", expires_at=expires_at
            )
            db.add(login)
            await db.flush()
            tokens.append(
                _bearer(
                    create_access_token(username=name, session_id=login.id, expires_at=expires_at)
                )
            )
            users.append(user)
        await db.commit()
    yield users, tokens
    async with AsyncSessionLocal() as db:
        await db.execute(delete(User).where(User.id.in_([u.id for u in users])))
        await db.commit()


async def _session(db, owner, *, team_task):
    session = Session(
        user_id=owner.id,
        model_id="m",
        tier=Tier.FAST,
        agent_type=AgentType.FULL,
        status=SessionStatus.COMPLETE,
        team_task=team_task,
    )
    db.add(session)
    await db.flush()
    db.add(
        SessionFile(
            session_id=session.id,
            user_id=owner.id,
            file_key="result.html",
            origin=SessionFileOrigin.DELIVERABLE,
        )
    )
    await db.commit()
    return session


def _request():
    return Request(
        {"type": "http", "app": SimpleNamespace(state=SimpleNamespace(identity_provider=None))}
    )


async def test_recipient_emails_are_the_same_when_creating_and_reopening_a_share(accounts):
    (owner, first, second), _ = accounts
    emails = sorted([first.email, second.email])
    async with AsyncSessionLocal() as db:
        session = await _session(db, owner, team_task=True)
        own = {"session_id": session.id, "current_user": owner, "db": db}
        link = await owner_api.create_share.__wrapped__(
            request=None,
            body=ShareCreate(recipient_emails=[emails[1].upper(), emails[0], emails[1]]),
            **own,
        )
        settings = await owner_api.get_share_settings(**own)
        assert link.recipient_emails == settings.share.recipient_emails == emails


async def test_only_granted_accounts_can_open_the_session_or_its_files(accounts, monkeypatch):
    (owner, recipient, other), tokens = accounts
    monkeypatch.setattr(
        reader_api.file_storage, "generate_download_url", lambda *a: ("download", 60)
    )
    monkeypatch.setattr(reader_api.file_storage, "generate_inline_url", lambda *a: ("preview", 60))
    async with AsyncSessionLocal() as db:
        session = await _session(db, owner, team_task=True)
        own = {"session_id": session.id, "current_user": owner, "db": db}
        policy = await owner_api.get_share_settings(**own)
        assert policy.team_task and policy.share is None

        async def create(**kwargs):
            return await owner_api.create_share.__wrapped__(
                request=None, body=ShareCreate(**kwargs), **own
            )

        for body in (
            {},
            {"password": "123"},
            {"recipient_emails": [owner.email]},
            {"recipient_emails": ["missing@example.com"]},
        ):
            with pytest.raises(ShareRecipientsError):
                await create(**body)
        link = await create(recipient_emails=[recipient.email, recipient.email.upper()])
        assert (await owner_api.get_session_share(**own)).recipient_emails == [recipient.email]
        common = {"request": _request(), "token": link.token, "db": db}
        with pytest.raises(ShareAccessDeniedError):
            await reader_api.create_share_access_token.__wrapped__(
                body=ShareAccessTokenRequest(password="123"), **common
            )
        for read, fields in (
            (reader_api.get_share, {}),
            (
                reader_api.get_share_file_url.__wrapped__,
                {"file_key": "result.html", "filename": "result.html"},
            ),
            (reader_api.get_share_file_preview_url.__wrapped__, {"file_key": "result.html"}),
        ):
            with pytest.raises(ShareLoginRequiredError):
                await read(**common, **fields)
            with pytest.raises(ShareLoginRequiredError):
                await read(
                    **common, **fields, credentials=_bearer(create_share_view_token(link.token)[0])
                )
            with pytest.raises(ShareAccessDeniedError):
                await read(**common, **fields, credentials=tokens[2])
            for token in tokens[:2]:
                assert await read(**common, **fields, credentials=token)
        with pytest.raises(ShareRecipientsError):
            await create(recipient_emails=[recipient.email], password="pass")
        assert (await owner_api.get_session_share(**own)).token == link.token
        replacement = await create(recipient_emails=[other.email])
        with pytest.raises(ShareNotFoundError):
            await reader_api.get_share(**common, credentials=tokens[1])
        common["token"] = replacement.token
        with pytest.raises(ShareAccessDeniedError):
            await reader_api.get_share(**common, credentials=tokens[1])
        assert await reader_api.get_share(**common, credentials=tokens[2])
        await owner_api.delete_share.__wrapped__(request=None, **own)
        with pytest.raises(ShareNotFoundError):
            await reader_api.get_share_file_preview_url.__wrapped__(
                **common, credentials=tokens[2], file_key="result.html"
            )


async def test_a_reused_team_task_requires_both_a_recipient_and_a_snapshot(accounts):
    (owner, recipient, _), tokens = accounts
    async with AsyncSessionLocal() as db:
        session = await _session(db, owner, team_task=True)
        session.share_snapshot_required = True
        own = {"session_id": session.id, "db": db, "current_user": owner}

        async def append(content):
            db.add(
                Message(
                    session_id=session.id,
                    role=MessageRole.USER,
                    blocks=[{"type": "text", "content": content}],
                )
            )
            await db.commit()

        await append("first")
        settings = await owner_api.get_share_settings(**own)
        assert settings.team_task and settings.snapshot_required
        body = ShareCreate(expected_message_id=settings.latest_message_id)
        with pytest.raises(ShareRecipientsError):
            await owner_api.create_share.__wrapped__(request=None, body=body, **own)
        body.recipient_emails = [recipient.email]
        link = await owner_api.create_share.__wrapped__(request=None, body=body, **own)
        assert link.is_snapshot and link.recipient_emails == [recipient.email]

        await append("second")
        with pytest.raises(ShareSnapshotChangedError):
            await owner_api.create_share.__wrapped__(request=None, body=body, **own)
        assert (await owner_api.get_share_settings(**own)).share == link
        read = {"request": _request(), "token": link.token, "db": db}
        with pytest.raises(ShareAccessDeniedError):
            await reader_api.get_share(**read, credentials=tokens[2])
        snapshot = await reader_api.get_share(**read, credentials=tokens[1])
        assert [m.blocks[0]["content"] for m in snapshot.messages] == ["first"]


async def test_personal_links_still_allow_public_or_password_access(accounts):
    (owner, recipient, _), tokens = accounts
    async with AsyncSessionLocal() as db:
        session = await _session(db, owner, team_task=False)
        own = {"request": None, "session_id": session.id, "db": db, "current_user": owner}
        with pytest.raises(ShareRecipientsError):
            await owner_api.create_share.__wrapped__(
                body=ShareCreate(recipient_emails=[recipient.email]), **own
            )
        public = await owner_api.create_share.__wrapped__(body=ShareCreate(), **own)
        assert await reader_api.get_share(request=None, token=public.token, db=db)
        locked = await owner_api.create_share.__wrapped__(body=ShareCreate(password="123"), **own)
        with pytest.raises(HTTPException) as exc:
            await reader_api.get_share(
                request=None, token=locked.token, credentials=tokens[0], db=db
            )
        assert exc.value.status_code == 401
        access = await reader_api.create_share_access_token.__wrapped__(
            request=None, token=locked.token, body=ShareAccessTokenRequest(password="123"), db=db
        )
        assert await reader_api.get_share(
            request=None, token=locked.token, credentials=_bearer(access.access_token), db=db
        )
