"""Who may do what in a project: :func:`app.services.project.access.require_project`,
and the places that read a project's contents as a member rather than an
owner."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.public import project as project_api, session as session_api
from app.errors import ProjectArchivedError, ProjectNotFoundError, ProjectPermissionError
from app.models.project import Project
from app.models.project_activity import ProjectActivity, ProjectActivityAction
from app.models.project_member import ProjectMember, ProjectRole
from app.schemas.project import ProjectCreate, ProjectUpdate
from app.services.project import access
from tests.compiled_sql import compiled_sql
from tests.project_fakes import NOW, access_db, member_of, project_row


async def _require(member_role: ProjectRole | None, *, archived: bool = False, **kwargs):
    project = project_row(archived_at=datetime.now(UTC) if archived else None)
    db = (
        access_db(None)
        if member_role is None
        else access_db(project, member_of(project, member_role))
    )
    return await access.require_project(db, user_id=7, project_id=project.id, **kwargs)


class TestRequireProject:
    async def test_a_non_member_cannot_tell_it_exists(self) -> None:
        with pytest.raises(ProjectNotFoundError):
            await _require(None)

    @pytest.mark.parametrize("role", list(ProjectRole))
    async def test_every_member_reads(self, role: ProjectRole) -> None:
        _, member = await _require(role)
        assert member.role is role

    @pytest.mark.parametrize(
        ("role", "needed", "allowed"),
        [
            (ProjectRole.VIEWER, ProjectRole.EDITOR, False),
            (ProjectRole.EDITOR, ProjectRole.EDITOR, True),
            (ProjectRole.EDITOR, ProjectRole.OWNER, False),
            (ProjectRole.OWNER, ProjectRole.EDITOR, True),
            (ProjectRole.OWNER, ProjectRole.OWNER, True),
        ],
    )
    async def test_each_role_includes_the_ones_below(
        self, role: ProjectRole, needed: ProjectRole, allowed: bool
    ) -> None:
        if allowed:
            await _require(role, role=needed)
        else:
            with pytest.raises(ProjectPermissionError):
                await _require(role, role=needed)

    async def test_an_archived_project_takes_nothing_new(self) -> None:
        with pytest.raises(ProjectArchivedError):
            await _require(ProjectRole.OWNER, archived=True, open=True)

    async def test_an_archived_project_is_still_read(self) -> None:
        await _require(ProjectRole.VIEWER, archived=True)

    async def test_the_lock_is_on_the_project_row_only(self) -> None:
        project = project_row()
        db = access_db(project, member_of(project, ProjectRole.OWNER))
        await access.require_project(db, user_id=7, project_id=project.id, for_update=True)

        sql = compiled_sql(db.execute.await_args.args[0])
        assert "FOR UPDATE OF project" in sql
        assert "project_member.user_id = 7" in sql

    async def test_under_the_lock_the_membership_is_read_again(self) -> None:
        # An owner demoted while this request waited for the lock must not
        # act as an owner on the membership read before the wait.
        project = project_row()
        db = access_db(project, member_of(project, ProjectRole.OWNER))
        db.scalar.return_value = member_of(project, ProjectRole.EDITOR)
        with pytest.raises(ProjectPermissionError):
            await access.require_project(
                db, user_id=7, project_id=project.id, role=ProjectRole.OWNER, for_update=True
            )


class TestCreate:
    async def test_the_creator_is_its_owner_and_it_is_recorded(self, monkeypatch) -> None:
        added: list[object] = []

        async def flush() -> None:
            # What the database fills in on insert.
            for row in added:
                if isinstance(row, Project):
                    row.id, row.created_at, row.updated_at = uuid.uuid4(), NOW, NOW

        db = MagicMock(
            add=added.append,
            flush=flush,
            commit=AsyncMock(),
            refresh=AsyncMock(),
            scalar=AsyncMock(return_value=0),
        )
        monkeypatch.setattr(project_api.project_connectors, "replace", AsyncMock())

        response = await project_api.create_project.__wrapped__(
            request=None,
            body=ProjectCreate(name="季度分析"),
            db=db,
            current_user=SimpleNamespace(id=7, name="Ann"),
        )

        (member,) = [row for row in added if isinstance(row, ProjectMember)]
        assert (member.user_id, member.role) == (7, ProjectRole.OWNER)
        (activity,) = [row for row in added if isinstance(row, ProjectActivity)]
        assert (activity.action, activity.subject) == (
            ProjectActivityAction.PROJECT_CREATED,
            "季度分析",
        )
        assert response.role is ProjectRole.OWNER


class TestReadingSessions:
    async def test_a_member_reads_a_session_in_their_project(self) -> None:
        db = MagicMock(scalar=AsyncMock(return_value=SimpleNamespace()))
        await session_api._readable_or_404(db, uuid.uuid4(), 7)

        sql = compiled_sql(db.scalar.await_args.args[0])
        # The owner, or a member of the live project the session is in.
        assert "session.user_id = 7 OR (EXISTS" in sql
        assert "project_member.project_id = session.project_id" in sql
        assert "project_member.user_id = 7" in sql
        assert "project.deleted_at IS NULL" in sql

    async def test_anyone_else_gets_not_found(self) -> None:
        db = MagicMock(scalar=AsyncMock(return_value=None))
        with pytest.raises(session_api.SessionNotFoundError):
            await session_api._readable_or_404(db, uuid.uuid4(), 7)

    @pytest.mark.parametrize(
        ("source", "condition"),
        [
            (None, None),
            ("work_item", "session.work_item_id IS NOT NULL"),
            ("direct", "session.work_item_id IS NULL"),
        ],
    )
    async def test_a_projects_list_is_every_members(
        self, monkeypatch, source: str | None, condition: str | None
    ) -> None:
        require = AsyncMock()
        monkeypatch.setattr(session_api.project_access, "require_project", require)
        result = MagicMock(scalar=MagicMock(return_value=0))
        result.tuples.return_value.all.return_value = []
        db = MagicMock(execute=AsyncMock(return_value=result))
        project_id = uuid.uuid4()

        await session_api.list_sessions(
            page=1,
            page_size=20,
            search=None,
            project_id=project_id,
            source=source,
            db=db,
            current_user=SimpleNamespace(id=7),
        )

        # Membership first: the list is not filtered to the caller's own.
        require.assert_awaited_once()
        page_sql = compiled_sql(db.execute.await_args_list[1].args[0])
        assert "session.user_id = 7" not in page_sql
        assert f"session.project_id = '{project_id}'" in page_sql
        # Every member's, so no one's pin sorts it.
        assert "ORDER BY session.updated_at DESC" in page_sql
        assert "pinned_at DESC" not in page_sql
        if condition is not None:
            assert condition in page_sql


class TestListing:
    async def test_lists_the_projects_the_caller_is_a_member_of(self, monkeypatch) -> None:
        result = MagicMock(all=MagicMock(return_value=[]))
        db = MagicMock(execute=AsyncMock(return_value=result), scalar=AsyncMock(return_value=0))
        monkeypatch.setattr(
            project_api.project_connectors, "configured_ids_by_project", AsyncMock(return_value={})
        )

        await project_api.list_projects(
            page=1, page_size=20, archived=False, db=db, current_user=SimpleNamespace(id=7)
        )

        sql = compiled_sql(db.execute.await_args.args[0])
        assert "project_member.user_id = 7" in sql
        # Not the creator's: a shared project lists for every member.
        assert "project.user_id = 7" not in sql


class TestAnotherMembersSession:
    def test_their_pin_is_not_shown(self) -> None:
        session = SimpleNamespace(
            id=uuid.uuid4(),
            user_id=9,
            title="t",
            status="IDLE",
            tier="STANDARD",
            agent_type="FULL",
            project_id=uuid.uuid4(),
            work_item_id=None,
            expert_id=None,
            created_at=NOW,
            updated_at=NOW,
            pinned_at=NOW,
            im_platform=None,
            mail_conversation=False,
            team_task=False,
            thinking_effort="high",
        )

        assert session_api._response(session, "Bo", 9).pinned_at == NOW
        assert session_api._response(session, "Bo", 7).pinned_at is None

    async def test_the_detail_leaves_out_the_owners_own_settings(self, monkeypatch) -> None:
        session = SimpleNamespace(
            id=uuid.uuid4(),
            user_id=9,
            work_item_id=None,
            title="t",
            status="IDLE",
            tier="STANDARD",
            agent_type="FULL",
            project_id=uuid.uuid4(),
            team_task=False,
            expert_id=None,
            thinking_effort="high",
            created_at=NOW,
            updated_at=NOW,
        )
        monkeypatch.setattr(session_api, "_readable_or_404", AsyncMock(return_value=session))
        monkeypatch.setattr(session_api, "_load_messages", AsyncMock(return_value=([], False)))
        owners = {
            "connectors": (session_api.session_connectors, "configured_ids", [3]),
            "mail_accounts": (session_api.session_mail_accounts, "configured_ids", [4]),
            "queued_messages": (session_api, "list_queued_messages", [SimpleNamespace()]),
            "email_draft_outcomes": (session_api.email_drafts, "list_outcomes", [object()]),
        }
        for target, name, value in owners.values():
            monkeypatch.setattr(target, name, AsyncMock(return_value=value))

        detail = await session_api.get_session(
            session_id=session.id,
            turn_limit=None,
            db=MagicMock(scalar=AsyncMock(return_value="Bo")),
            current_user=SimpleNamespace(id=7, name="Ann"),
        )

        assert detail.owner_name == "Bo"
        for field in owners:
            assert getattr(detail, field) == []
        for target, name, _ in owners.values():
            getattr(target, name).assert_not_awaited()


class TestPatchFieldsSentAsNull:
    @pytest.mark.parametrize(
        ("body", "role"),
        [
            # ``null`` leaves a field alone: it asks for no role.
            ({"archived": None, "pinned": True}, ProjectRole.VIEWER),
            ({"name": None, "pinned": True}, ProjectRole.VIEWER),
            ({"archived": True}, ProjectRole.OWNER),
            ({"name": "n"}, ProjectRole.EDITOR),
        ],
    )
    async def test_only_fields_given_a_value_count(
        self, monkeypatch, body: dict, role: ProjectRole
    ) -> None:
        project = project_row()
        require = AsyncMock(return_value=(project, member_of(project, ProjectRole.OWNER)))
        monkeypatch.setattr(project_api.project_access, "require_project", require)
        monkeypatch.setattr(project_api.project_members, "unpin_for_everyone", AsyncMock())
        monkeypatch.setattr(
            project_api.project_connectors, "configured_ids", AsyncMock(return_value=[])
        )
        monkeypatch.setattr(project_api, "_response", MagicMock())
        added: list[object] = []

        await project_api.update_project.__wrapped__(
            request=None,
            project_id=project.id,
            body=ProjectUpdate(**body),
            db=MagicMock(add=added.append, commit=AsyncMock(), refresh=AsyncMock()),
            current_user=SimpleNamespace(id=7, name="Ann"),
        )

        assert require.await_args.kwargs["role"] is role
        # A ``null`` name is no change either: nothing to record.
        recorded = [row.action for row in added if isinstance(row, ProjectActivity)]
        assert recorded == (
            [ProjectActivityAction.PROJECT_UPDATED] if role is ProjectRole.EDITOR else []
        ) + ([ProjectActivityAction.PROJECT_ARCHIVED] if role is ProjectRole.OWNER else [])


class TestProjectCap:
    async def test_counts_the_projects_the_caller_owns(self) -> None:
        db = MagicMock(scalar=AsyncMock(return_value=0))
        await project_api._assert_headroom(db, 7)

        sql = compiled_sql(db.scalar.await_args.args[0])
        assert "project_member.user_id = 7" in sql
        assert "project_member.role = 'OWNER'" in sql
        assert "project.user_id" not in sql
