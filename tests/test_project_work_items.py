"""A project's to-dos: :mod:`app.services.project.work_items`, and starting
a session from one."""

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.api.public import project_work_items as endpoint, session as session_api
from app.errors import (
    ProjectWorkItemChangedError,
    ProjectWorkItemLimitError,
    ProjectWorkItemNotFoundError,
)
from app.models.project_activity import ProjectActivity, ProjectActivityAction
from app.models.project_work_item import ProjectWorkItem, WorkItemPriority, WorkItemStatus
from app.schemas.project import WorkItemCreate, WorkItemUpdate
from app.schemas.session import SessionCreate
from app.services.project import work_items


def _item(**fields) -> ProjectWorkItem:
    defaults = {
        "id": uuid.uuid4(),
        "project_id": uuid.uuid4(),
        "title": "起草",
        "status": WorkItemStatus.TODO,
        "assignee": None,
        "priority": WorkItemPriority.NONE,
        "tags": [],
        "version": 3,
    }
    return ProjectWorkItem(**(defaults | fields))


class TestSchema:
    def test_tags_are_trimmed_and_unique(self) -> None:
        body = WorkItemCreate(title=" 起草 ", tags=[" 法务 ", "法务", "政策"])
        assert (body.title, body.tags) == ("起草", ["法务", "政策"])

    def test_a_blank_title_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            WorkItemCreate(title="​")

    def test_description_limit_on_create_and_update(self) -> None:
        text = "文" * 19_999 + "📌"
        assert WorkItemCreate(title="起草", description=text).description == text
        assert WorkItemUpdate(expected_version=3, description=text).description == text
        with pytest.raises(ValidationError, match="description"):
            WorkItemCreate(title="起草", description=text + "尾")
        with pytest.raises(ValidationError, match="description"):
            WorkItemUpdate(expected_version=3, description=text + "尾")


class TestUpdate:
    def test_applies_the_fields_given_and_bumps_the_version(self) -> None:
        item = _item(assignee="Ann")
        work_items.update(item, WorkItemUpdate(expected_version=3, status=WorkItemStatus.DONE))

        assert (item.status, item.assignee, item.version) == (WorkItemStatus.DONE, "Ann", 4)

    def test_an_empty_assignee_clears_it(self) -> None:
        item = _item(assignee="Ann")
        work_items.update(item, WorkItemUpdate(expected_version=3, assignee=""))
        assert item.assignee is None

    def test_a_due_date_and_a_description_are_set_and_cleared(self) -> None:
        item = _item(due_date=None, description=None)
        work_items.update(
            item,
            WorkItemUpdate(expected_version=3, due_date=date(2026, 12, 31), description=" 细节 "),
        )
        assert (item.due_date, item.description, item.version) == (date(2026, 12, 31), "细节", 4)

        # A date is cleared by a null given; a description, like the assignee, by "".
        work_items.update(item, WorkItemUpdate(expected_version=4, due_date=None, description=""))
        assert (item.due_date, item.description, item.version) == (None, None, 5)

    def test_a_due_date_not_given_is_left_alone(self) -> None:
        item = _item(due_date=date(2026, 12, 31))
        work_items.update(item, WorkItemUpdate(expected_version=3, title="改名"))
        assert item.due_date == date(2026, 12, 31)

    def test_an_edit_that_changes_nothing_keeps_the_version(self) -> None:
        # So it cannot refuse another member's save made on the same read.
        item = _item(assignee="Ann", tags=["法务"])
        changed = work_items.update(
            item, WorkItemUpdate(expected_version=3, title="起草", assignee=" Ann ", tags=["法务"])
        )
        assert (changed, item.version) == (False, 3)

    def test_an_edit_on_a_stale_version_is_refused(self) -> None:
        # Someone else saved since this caller read it.
        item = _item()
        with pytest.raises(ProjectWorkItemChangedError):
            work_items.update(item, WorkItemUpdate(expected_version=2, title="mine"))
        assert (item.title, item.version) == ("起草", 3)


class TestCreate:
    async def test_at_the_cap_it_is_refused(self) -> None:
        db = MagicMock(scalar=AsyncMock(return_value=work_items.MAX_WORK_ITEMS_PER_PROJECT))
        with pytest.raises(ProjectWorkItemLimitError):
            await work_items.create(db, uuid.uuid4(), WorkItemCreate(title="t"))


class TestStart:
    def test_a_to_do_still_to_do_is_now_being_done(self) -> None:
        item = _item(status=WorkItemStatus.TODO, version=3)
        assert work_items.start(item)
        assert (item.status, item.version) == (WorkItemStatus.DOING, 4)

    @pytest.mark.parametrize(
        "status", [WorkItemStatus.DOING, WorkItemStatus.REVIEW, WorkItemStatus.DONE]
    )
    def test_any_other_status_stays(self, status: WorkItemStatus) -> None:
        item = _item(status=status, version=3)
        assert not work_items.start(item)
        assert (item.status, item.version) == (status, 3)


class TestStartingASessionFromOne:
    async def _create(self, monkeypatch, body: SessionCreate, *, found: bool = True):
        project = SimpleNamespace(id=body.project_id)
        monkeypatch.setattr(
            session_api.connector_ownership, "require_owned_connectors", AsyncMock(return_value=[])
        )
        monkeypatch.setattr(session_api.mail_accounts, "require_owned", AsyncMock(return_value=[]))
        monkeypatch.setattr(
            session_api.project_access,
            "require_project",
            AsyncMock(return_value=(project, SimpleNamespace())),
        )
        get = AsyncMock(
            return_value=_item(),
            side_effect=None if found else ProjectWorkItemNotFoundError("nope"),
        )
        monkeypatch.setattr(session_api.project_work_items, "get", get)
        session = SimpleNamespace(title=None)
        monkeypatch.setattr(session_api, "build_session", AsyncMock(return_value=session))
        monkeypatch.setattr(session_api, "_response", lambda row, _owner, _viewer: row)
        added: list[object] = []
        await session_api.create_session.__wrapped__(
            request=None,
            body=body,
            db=MagicMock(commit=AsyncMock(), refresh=AsyncMock(), add=added.append),
            current_user=SimpleNamespace(id=7, name="Ann"),
        )
        return session, get, added

    async def test_the_session_points_at_its_to_do(self, monkeypatch) -> None:
        item_id = uuid.uuid4()
        body = SessionCreate(project_id=uuid.uuid4(), work_item_id=item_id)

        session, get, added = await self._create(monkeypatch, body)

        assert session.work_item_id == item_id
        assert get.await_args.args[1:] == (body.project_id, item_id)
        assert get.await_args.kwargs == {"for_update": True}
        assert get.return_value.status == WorkItemStatus.DOING
        # Moved to 进行中, which the activity shows beside the new task.
        assert [row.action for row in added if isinstance(row, ProjectActivity)] == [
            ProjectActivityAction.WORK_ITEM_UPDATED,
            ProjectActivityAction.TASK_CREATED,
        ]

    async def test_a_to_do_from_another_project_is_refused(self, monkeypatch) -> None:
        body = SessionCreate(project_id=uuid.uuid4(), work_item_id=uuid.uuid4())
        with pytest.raises(ProjectWorkItemNotFoundError):
            await self._create(monkeypatch, body, found=False)

    def test_a_to_do_needs_a_project(self) -> None:
        with pytest.raises(ValidationError):
            SessionCreate(work_item_id=uuid.uuid4())


class TestEndpoint:
    async def test_a_no_op_edit_records_nothing(self, monkeypatch) -> None:
        project = SimpleNamespace(id=uuid.uuid4())
        item = _item(project_id=project.id)
        monkeypatch.setattr(
            endpoint.project_access,
            "require_project",
            AsyncMock(return_value=(project, SimpleNamespace())),
        )
        monkeypatch.setattr(endpoint.project_work_items, "get", AsyncMock(return_value=item))
        monkeypatch.setattr(
            endpoint.WorkItemResponse, "model_validate", classmethod(lambda c, r: r)
        )
        db = MagicMock(add=MagicMock(), commit=AsyncMock())

        await endpoint.update_work_item.__wrapped__(
            request=None,
            project_id=project.id,
            item_id=item.id,
            body=WorkItemUpdate(expected_version=3, title="起草"),
            db=db,
            current_user=SimpleNamespace(id=7),
        )

        db.add.assert_not_called()
        db.commit.assert_not_awaited()
        assert item.version == 3

    async def test_deleting_one_locks_the_project_first(self, monkeypatch) -> None:
        # Starting a session from a to-do holds that lock; without it a
        # delete could land between the read and the session's insert.
        project = SimpleNamespace(id=uuid.uuid4())
        require = AsyncMock(return_value=(project, SimpleNamespace()))
        monkeypatch.setattr(endpoint.project_access, "require_project", require)
        monkeypatch.setattr(endpoint.project_work_items, "get", AsyncMock(return_value=_item()))

        await endpoint.delete_work_item.__wrapped__(
            request=None,
            project_id=project.id,
            item_id=uuid.uuid4(),
            db=MagicMock(add=MagicMock(), delete=AsyncMock(), commit=AsyncMock()),
            current_user=SimpleNamespace(id=7),
        )

        assert require.await_args.kwargs["for_update"] is True

    async def test_adding_one_is_recorded(self, monkeypatch) -> None:
        project = SimpleNamespace(id=uuid.uuid4())
        monkeypatch.setattr(
            endpoint.project_access,
            "require_project",
            AsyncMock(return_value=(project, SimpleNamespace())),
        )
        item = _item(project_id=project.id, created_at=None, updated_at=None)
        monkeypatch.setattr(endpoint.project_work_items, "create", AsyncMock(return_value=item))
        monkeypatch.setattr(
            endpoint.WorkItemResponse, "model_validate", classmethod(lambda c, r: r)
        )
        added: list[object] = []

        await endpoint.create_work_item.__wrapped__(
            request=None,
            project_id=project.id,
            body=WorkItemCreate(title="起草"),
            db=MagicMock(add=added.append, commit=AsyncMock()),
            current_user=SimpleNamespace(id=7),
        )

        (activity,) = added
        assert isinstance(activity, ProjectActivity)
        assert (activity.action, activity.subject) == (
            ProjectActivityAction.WORK_ITEM_CREATED,
            "起草",
        )
