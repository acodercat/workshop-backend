"""Unit tests for workspaces CRUD and session-workspace assignment."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.api.public import session as session_api, workspace as workspace_api
from app.errors import (
    DefaultWorkspaceDeleteError,
    WorkspaceLimitError,
    WorkspaceNotFoundError,
)
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.session import SessionCreate, SessionUpdate
from app.schemas.workspace import WorkspaceCreate, WorkspaceUpdate
from app.services import workspace as workspace_service
from app.services.session.creation import build_session

USER = User(id=42, username="hkgai_42", name="Test User")


def _make_workspace(
    *,
    name: str = "",
    is_default: bool = False,
    user_id: int = 42,
) -> Workspace:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    return Workspace(
        id=uuid.uuid4(),
        user_id=user_id,
        name=name,
        is_default=is_default,
        created_at=now,
        updated_at=now,
    )


def _make_session(workspace_id: uuid.UUID | None = None) -> Session:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    return Session(
        id=uuid.uuid4(),
        user_id=USER.id,
        title="Task",
        model_id="hkgai-v3",
        tier=Tier.FAST,
        agent_type=AgentType.FULL,
        thinking_effort="high",
        status=SessionStatus.IDLE,
        project_id=None,
        team_task=False,
        workspace_id=workspace_id,
        expert_id=None,
        mail_conversation=False,
        created_at=now,
        updated_at=now,
    )


class TestWorkspaceSchemas:
    def test_trims_valid_name(self) -> None:
        assert WorkspaceCreate(name="  研发工作区  ").name == "研发工作区"
        assert WorkspaceUpdate(name="  Design  ").name == "Design"

    @pytest.mark.parametrize("bad", ["", "   ", "\u200b", "a\x00b", "x" * 101])
    @pytest.mark.parametrize("schema", [WorkspaceCreate, WorkspaceUpdate])
    def test_rejects_invalid_names(self, schema, bad: str) -> None:
        with pytest.raises(ValidationError):
            schema(name=bad)


class TestLocalizedWorkspaceName:
    @pytest.mark.parametrize(
        ("locale", "expected"),
        [
            ("zh-CN", "默认工作区"),
            ("zh-HK", "預設工作區"),
            ("en-US", "Default Workspace"),
            (None, "默认工作区"),
        ],
    )
    def test_unrenamed_default_follows_locale(self, locale: str | None, expected: str) -> None:
        ws = _make_workspace(name="", is_default=True)
        assert workspace_service.localized_workspace_name(ws, locale) == expected

    def test_renamed_default_keeps_custom_name(self) -> None:
        ws = _make_workspace(name="我的主工作区", is_default=True)
        assert workspace_service.localized_workspace_name(ws, "en-US") == "我的主工作区"


class TestWorkspaceEndpoints:
    async def test_list_workspaces_ensures_default_and_localizes(self, monkeypatch) -> None:
        default_ws = _make_workspace(name="", is_default=True)
        custom_ws = _make_workspace(name="项目规划", is_default=False)
        ensure = AsyncMock(return_value=default_ws)
        monkeypatch.setattr(workspace_service, "ensure_default_workspace", ensure)
        rows = MagicMock()
        rows.tuples.return_value.all.return_value = [(default_ws, 105), (custom_ws, 0)]
        db = MagicMock(execute=AsyncMock(return_value=rows), commit=AsyncMock())

        result = await workspace_api.list_workspaces(locale="zh-HK", db=db, current_user=USER)

        ensure.assert_awaited_once_with(db, USER.id)
        db.commit.assert_awaited_once()
        db.execute.assert_awaited_once()
        stmt = db.execute.await_args.args[0]
        sql = str(stmt)
        assert "LEFT OUTER JOIN session" in sql and "GROUP BY workspace.id" in sql
        assert "session.deleted_at IS NULL" in sql and "session.user_id =" in sql
        assert "coalesce(session.workspace_id," in sql
        assert default_ws.id in stmt.compile().params.values()
        assert [item.name for item in result] == ["預設工作區", "项目规划"]
        assert [item.is_default for item in result] == [True, False]
        assert [item.task_count for item in result] == [105, 0]

    async def test_create_workspace_enforces_limit(self, monkeypatch) -> None:
        monkeypatch.setattr(
            workspace_service,
            "ensure_default_workspace",
            AsyncMock(return_value=_make_workspace(is_default=True)),
        )
        db = MagicMock(
            execute=AsyncMock(),
            scalar=AsyncMock(return_value=workspace_api._MAX_WORKSPACES_PER_USER),
            add=MagicMock(),
            commit=AsyncMock(),
        )

        with pytest.raises(WorkspaceLimitError):
            await workspace_api.create_workspace.__wrapped__(
                request=MagicMock(),
                body=WorkspaceCreate(name="Too Many"),
                locale="zh-CN",
                db=db,
                current_user=USER,
            )
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_create_workspace_persists_non_default(self, monkeypatch) -> None:
        monkeypatch.setattr(
            workspace_service,
            "ensure_default_workspace",
            AsyncMock(return_value=_make_workspace(is_default=True)),
        )

        def fake_add(row: Workspace) -> None:
            row.id = uuid.uuid4()
            now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
            row.created_at = now
            row.updated_at = now

        db = MagicMock(
            execute=AsyncMock(),
            scalar=AsyncMock(return_value=49),
            add=MagicMock(side_effect=fake_add),
            commit=AsyncMock(),
            refresh=AsyncMock(),
        )

        created = await workspace_api.create_workspace.__wrapped__(
            request=MagicMock(),
            body=WorkspaceCreate(name="数据分析"),
            locale="zh-CN",
            db=db,
            current_user=USER,
        )

        assert created.name == "数据分析"
        assert created.is_default is False
        assert created.task_count == 0
        assert [call[0] for call in db.mock_calls[:4]] == ["execute", "scalar", "add", "commit"]
        lock = db.execute.await_args.args[0].compile(dialect=postgresql.dialect())
        assert "FOR NO KEY UPDATE" in str(lock)
        assert list(lock.params.values()) == [USER.id]
        db.commit.assert_awaited_once()

    async def test_get_workspace_counts_legacy_tasks_only_in_default(self, monkeypatch) -> None:
        ws = _make_workspace(is_default=True)
        monkeypatch.setattr(workspace_service, "require_workspace", AsyncMock(return_value=ws))
        db = MagicMock(execute=AsyncMock())
        db.execute.return_value.scalar_one = MagicMock(return_value=17)

        result = await workspace_api.get_workspace(ws.id, db=db, current_user=USER)

        assert result.task_count == 17
        sql = str(db.execute.await_args.args[0])
        assert "session.workspace_id IS NULL" in sql
        assert "session.user_id =" in sql and "session.deleted_at IS NULL" in sql

    async def test_update_workspace_renames(self, monkeypatch) -> None:
        ws = _make_workspace(name="旧名字")
        monkeypatch.setattr(
            workspace_service,
            "require_workspace",
            AsyncMock(return_value=ws),
        )
        db = MagicMock(execute=AsyncMock(), commit=AsyncMock(), refresh=AsyncMock())
        db.execute.return_value.scalar_one = MagicMock(return_value=3)

        updated = await workspace_api.update_workspace.__wrapped__(
            request=MagicMock(),
            workspace_id=ws.id,
            body=WorkspaceUpdate(name="新名字"),
            locale="zh-CN",
            db=db,
            current_user=USER,
        )

        assert ws.name == "新名字"
        assert updated.name == "新名字"
        assert updated.task_count == 3
        assert "session.workspace_id IS NULL" not in str(db.execute.await_args.args[0])
        db.commit.assert_awaited_once()

    async def test_delete_default_workspace_refused(self, monkeypatch) -> None:
        default_ws = _make_workspace(name="", is_default=True)
        monkeypatch.setattr(
            workspace_service,
            "require_workspace",
            AsyncMock(return_value=default_ws),
        )
        db = MagicMock(execute=AsyncMock(), delete=AsyncMock(), commit=AsyncMock())

        with pytest.raises(DefaultWorkspaceDeleteError):
            await workspace_api.delete_workspace.__wrapped__(
                request=MagicMock(),
                workspace_id=default_ws.id,
                db=db,
                current_user=USER,
            )
        db.delete.assert_not_awaited()

    async def test_delete_workspace_moves_sessions_to_default(self, monkeypatch) -> None:
        default_ws = _make_workspace(name="", is_default=True)
        target_ws = _make_workspace(name="临时工作区", is_default=False)
        monkeypatch.setattr(
            workspace_service,
            "require_workspace",
            AsyncMock(return_value=target_ws),
        )
        monkeypatch.setattr(
            workspace_service,
            "ensure_default_workspace",
            AsyncMock(return_value=default_ws),
        )
        db = MagicMock(execute=AsyncMock(), delete=AsyncMock(), commit=AsyncMock())

        response = await workspace_api.delete_workspace.__wrapped__(
            request=MagicMock(),
            workspace_id=target_ws.id,
            db=db,
            current_user=USER,
        )

        assert response.status_code == 204
        db.execute.assert_awaited_once()
        db.delete.assert_awaited_once_with(target_ws)
        db.commit.assert_awaited_once()


class TestSessionWorkspaceIntegration:
    async def test_build_session_defaults_to_default_workspace(self, monkeypatch) -> None:
        default_ws = _make_workspace(is_default=True)
        monkeypatch.setattr(
            workspace_service,
            "ensure_default_workspace",
            AsyncMock(return_value=default_ws),
        )
        monkeypatch.setattr("app.services.session.creation.resolve_tier", lambda _t: "hkgai-v3")
        monkeypatch.setattr("app.services.session.creation.session_connectors.replace", AsyncMock())
        monkeypatch.setattr(
            "app.services.session.creation.session_mail_accounts.replace", AsyncMock()
        )
        added: list[Session] = []

        def fake_add(row: Session) -> None:
            row.id = uuid.uuid4()
            added.append(row)

        db = MagicMock(add=fake_add, flush=AsyncMock())

        session = await build_session(
            db,
            user_id=USER.id,
            title="Hello",
            tier=Tier.FAST,
            agent_type=AgentType.FULL,
            thinking_effort="high",
            connector_ids=[],
            mail_account_ids=[],
            project_id=None,
            expert_id=None,
            mail_conversation=False,
        )

        assert session.workspace_id == default_ws.id

    async def test_create_session_validates_explicit_workspace(self, monkeypatch) -> None:
        target_ws = _make_workspace(name="市场调研")
        require = AsyncMock(return_value=target_ws)
        monkeypatch.setattr(workspace_service, "require_workspace", require)
        monkeypatch.setattr(
            session_api.connector_ownership,
            "require_owned_connectors",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(session_api.mail_accounts, "require_owned", AsyncMock(return_value=[]))
        build = AsyncMock(return_value=_make_session(workspace_id=target_ws.id))
        monkeypatch.setattr(session_api, "build_session", build)
        db = MagicMock(commit=AsyncMock(), refresh=AsyncMock())

        res = await session_api.create_session.__wrapped__(
            request=MagicMock(),
            body=SessionCreate(workspace_id=target_ws.id),
            db=db,
            current_user=USER,
        )

        require.assert_awaited_once_with(
            db, user_id=USER.id, workspace_id=target_ws.id, for_update=True
        )
        assert build.await_args.kwargs["workspace_id"] == target_ws.id
        assert res.workspace_id == target_ws.id

    async def test_create_session_rejects_unknown_workspace(self, monkeypatch) -> None:
        monkeypatch.setattr(
            workspace_service,
            "require_workspace",
            AsyncMock(side_effect=WorkspaceNotFoundError("Workspace not found.")),
        )
        monkeypatch.setattr(
            session_api.connector_ownership,
            "require_owned_connectors",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(session_api.mail_accounts, "require_owned", AsyncMock(return_value=[]))
        db = MagicMock(commit=AsyncMock(), refresh=AsyncMock())

        with pytest.raises(WorkspaceNotFoundError):
            await session_api.create_session.__wrapped__(
                request=MagicMock(),
                body=SessionCreate(workspace_id=uuid.uuid4()),
                db=db,
                current_user=USER,
            )

    @pytest.mark.parametrize("team_task", [False, True])
    async def test_update_session_moves_workspace_and_preserves_updated_at(
        self, monkeypatch, team_task
    ) -> None:
        old_ws = _make_workspace(name="旧")
        new_ws = _make_workspace(name="新")
        session = _make_session(workspace_id=old_ws.id)
        session.team_task = team_task
        original_updated_at = session.updated_at
        monkeypatch.setattr(workspace_service, "require_workspace", AsyncMock(return_value=new_ws))
        monkeypatch.setattr(session_api, "_get_or_404", AsyncMock(return_value=session))
        published = AsyncMock()
        monkeypatch.setattr(session_api, "publish_session_update", published)

        async def fake_refresh(row: Session) -> None:
            # Verify update_session assigned the SQL self-reference to keep updated_at unchanged.
            assert row.updated_at is Session.updated_at
            row.updated_at = original_updated_at

        db = MagicMock(commit=AsyncMock(), refresh=AsyncMock(side_effect=fake_refresh))

        res = await session_api.update_session.__wrapped__(
            request=MagicMock(),
            session_id=session.id,
            body=SessionUpdate(workspace_id=new_ws.id),
            db=db,
            redis=MagicMock(),
            current_user=USER,
        )

        assert session.workspace_id == new_ws.id
        assert res.workspace_id == new_ws.id
        assert res.team_task is team_task
        assert res.updated_at == original_updated_at
        published.assert_awaited_once()

    async def test_update_session_null_workspace_moves_to_default(self, monkeypatch) -> None:
        default_ws = _make_workspace(is_default=True)
        other_ws = _make_workspace(name="自定义")
        session = _make_session(workspace_id=other_ws.id)
        original_updated_at = session.updated_at
        monkeypatch.setattr(
            workspace_service,
            "ensure_default_workspace",
            AsyncMock(return_value=default_ws),
        )
        monkeypatch.setattr(session_api, "_get_or_404", AsyncMock(return_value=session))
        monkeypatch.setattr(session_api, "publish_session_update", AsyncMock())

        async def fake_refresh(row: Session) -> None:
            row.updated_at = original_updated_at

        db = MagicMock(commit=AsyncMock(), refresh=AsyncMock(side_effect=fake_refresh))

        res = await session_api.update_session.__wrapped__(
            request=MagicMock(),
            session_id=session.id,
            body=SessionUpdate(workspace_id=None),
            db=db,
            redis=MagicMock(),
            current_user=USER,
        )

        assert session.workspace_id == default_ws.id
        assert res.workspace_id == default_ws.id

    @pytest.mark.parametrize("in_project", [False, True])
    @pytest.mark.parametrize("is_default", [False, True])
    async def test_workspace_filter_applies_to_rows_and_total(
        self, monkeypatch, in_project, is_default
    ) -> None:
        ws = _make_workspace(is_default=is_default)
        project_id = uuid.uuid4() if in_project else None
        require_workspace = AsyncMock(return_value=ws)
        require_project = AsyncMock()
        monkeypatch.setattr(workspace_service, "require_workspace", require_workspace)
        monkeypatch.setattr(session_api.project_access, "require_project", require_project)
        exec_result = MagicMock()
        exec_result.scalar.return_value = 0
        exec_result.tuples.return_value.all.return_value = []
        db = MagicMock(execute=AsyncMock(return_value=exec_result))

        res = await session_api.list_sessions(
            page=1,
            page_size=20,
            search=None,
            project_id=project_id,
            workspace_id=ws.id,
            db=db,
            current_user=USER,
        )

        assert res.items == []
        require_workspace.assert_awaited_once_with(db, user_id=USER.id, workspace_id=ws.id)
        if in_project:
            require_project.assert_awaited_once_with(db, user_id=USER.id, project_id=project_id)
        assert db.execute.await_count == 2
        for call in db.execute.await_args_list:
            stmt = call.args[0]
            where = str(stmt.whereclause)
            assert "session.user_id =" in where and "session.deleted_at IS NULL" in where
            assert "session.workspace_id =" in where
            assert ("session.workspace_id IS NULL" in where) == is_default
            assert ("session.project_id =" in where) == in_project
            params = stmt.compile().params.values()
            assert USER.id in params and ws.id in params
            if in_project:
                assert project_id in params
