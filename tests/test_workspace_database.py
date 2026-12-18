"""Workspace locking and grouping against a scratch PostgreSQL database at head."""

import asyncio
import secrets
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from app.api.public import session as sessions, workspace as workspaces
from app.database import AsyncSessionLocal, engine
from app.errors import WorkspaceLimitError, WorkspaceNotFoundError
from app.integrations.im.protocol import Platform
from app.models.project import Project
from app.models.project_member import ProjectMember, ProjectRole
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.workspace import WorkspaceCreate, WorkspaceUpdate
from app.services.workspace import ensure_default_workspace
from tests.conftest import requires_database

pytestmark = requires_database


async def test_two_creates_cannot_both_take_the_last_slot(test_user) -> None:
    async with AsyncSessionLocal() as db:
        owner = await db.get(User, test_user["id"])
        await ensure_default_workspace(db, owner.id)
        db.add_all(Workspace(user_id=owner.id, name=str(i)) for i in range(48))
        await db.commit()

    ready = asyncio.Barrier(2)

    async def create(name: str) -> bool:
        async with AsyncSessionLocal() as db:
            await db.connection()
            await ready.wait()
            try:
                await workspaces.create_workspace.__wrapped__(
                    request=None, body=WorkspaceCreate(name=name), db=db, current_user=owner
                )
            except WorkspaceLimitError:
                return False
            return True

    assert sum(await asyncio.gather(create("one"), create("two"))) == 1
    async with AsyncSessionLocal() as db:
        count = select(func.count(Workspace.id)).where(Workspace.user_id == owner.id)
        assert await db.scalar(count) == 50


async def test_counts_and_project_intersection_agree_on_ownership_and_legacy_tasks() -> None:
    # Endpoint commits release savepoints; closing the connection rolls the fixture back.
    async with engine.connect() as conn:
        await conn.begin()
        async with AsyncSessionLocal(bind=conn, join_transaction_mode="create_savepoint") as db:
            owner = User(name="Owner", username=f"ws-{secrets.token_hex(6)}")
            other = User(name="Other", username=f"ws-{secrets.token_hex(6)}")
            db.add_all([owner, other])
            await db.flush()
            default = await ensure_default_workspace(db, owner.id)
            foreign = await ensure_default_workspace(db, other.id)
            custom = Workspace(user_id=owner.id, name="Custom")
            empty = Workspace(user_id=owner.id, name="Empty")
            project = Project(user_id=owner.id, name="Shared")
            db.add_all([custom, empty, project])
            await db.flush()
            db.add_all(
                [
                    ProjectMember(project_id=project.id, user_id=owner.id, role=ProjectRole.OWNER),
                    ProjectMember(project_id=project.id, user_id=other.id, role=ProjectRole.EDITOR),
                ]
            )

            def task(user, title, **fields):
                return Session(
                    user_id=user.id,
                    title=title,
                    model_id="m",
                    tier=Tier.FAST,
                    agent_type=AgentType.FULL,
                    status=SessionStatus.IDLE,
                    **fields,
                )

            now = datetime.now(UTC)
            db.add_all(
                [
                    task(owner, "legacy", project_id=project.id),
                    task(
                        owner, "pin", project_id=project.id, workspace_id=default.id, pinned_at=now
                    ),
                    task(owner, "IM", workspace_id=default.id, im_platform=Platform.WECOM),
                    task(owner, "custom", project_id=project.id, workspace_id=custom.id),
                    task(owner, "deleted", project_id=project.id, deleted_at=now),
                    task(other, "theirs", project_id=project.id),
                ]
            )
            await db.commit()

            listed = await workspaces.list_workspaces(db=db, current_user=owner)
            assert {w.id: w.task_count for w in listed} == {
                default.id: 3,
                custom.id: 1,
                empty.id: 0,
            }
            detail = await workspaces.get_workspace(default.id, db=db, current_user=owner)
            assert detail.task_count == 3
            renamed = await workspaces.update_workspace.__wrapped__(
                request=None,
                workspace_id=custom.id,
                body=WorkspaceUpdate(name="New"),
                db=db,
                current_user=owner,
            )
            assert renamed.task_count == 1

            async def project_tasks(workspace_id):
                return await sessions.list_sessions(
                    project_id=project.id, workspace_id=workspace_id, db=db, current_user=owner
                )

            for workspace_id, expected in [
                (None, {"legacy", "pin", "custom", "theirs"}),
                (default.id, {"legacy", "pin"}),
                (custom.id, {"custom"}),
            ]:
                page = await project_tasks(workspace_id)
                assert page.meta.total == len(expected)
                assert {item.title for item in page.items} == expected
            with pytest.raises(WorkspaceNotFoundError):
                await project_tasks(foreign.id)

            # Deleting a folder preserves both the task and its position in
            # recent activity, even when it also belongs to a shared project.
            before = (await project_tasks(custom.id)).items[0]
            await workspaces.delete_workspace.__wrapped__(
                request=None, workspace_id=custom.id, db=db, current_user=owner
            )
            after = await project_tasks(default.id)
            moved = next(row for row in after.items if row.id == before.id)
            assert moved.workspace_id == default.id
            assert moved.updated_at == before.updated_at
            listed = await workspaces.list_workspaces(db=db, current_user=owner)
            assert {w.id: w.task_count for w in listed} == {default.id: 4, empty.id: 0}
