"""Archiving a project: ``PATCH /projects/{id}`` with ``archived``, and what
an archived project refuses (``access.require_project(open=True)``)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.api.public import project as endpoint, schedule as schedule_api
from app.errors import ProjectArchivedError
from app.models.project import Project
from app.models.project_member import ProjectMember, ProjectRole
from app.schemas.project import ProjectUpdate
from app.schemas.schedule import ScheduleUpdate
from tests.project_fakes import access_db, member_of, project_row

_NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _project(*, archived: bool = False) -> Project:
    return project_row(archived_at=_NOW if archived else None)


async def _patch(
    monkeypatch, project: Project, body: ProjectUpdate, *, pinned: bool = False
) -> SimpleNamespace:
    """Run the handler as the project's owner; return what it was about to
    write to the project row and to the owner's membership."""
    written = SimpleNamespace()
    member = member_of(project, ProjectRole.OWNER, pinned_at=_NOW if pinned else None)

    async def refresh(row: Project | ProjectMember) -> None:
        # The SQL expressions a real refresh would read back, recorded.
        if isinstance(row, ProjectMember):
            written.pinned_at = row.pinned_at
            row.pinned_at = None if row.pinned_at is None else _NOW
            return
        written.updated_at = row.updated_at
        written.archived_at = row.archived_at
        row.updated_at = _NOW
        row.archived_at = None if row.archived_at is None else _NOW

    db = access_db(project, member, refresh=refresh)
    monkeypatch.setattr(endpoint.project_connectors, "configured_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(endpoint.project_members, "unpin_for_everyone", AsyncMock())
    await endpoint.update_project.__wrapped__(
        request=None,
        project_id=project.id,
        body=body,
        db=db,
        current_user=SimpleNamespace(id=member.user_id, name="Owner"),
    )
    written.unpinned_for_everyone = endpoint.project_members.unpin_for_everyone.await_count > 0
    return written


async def test_archiving_stamps_the_time_and_unpins_for_everyone(monkeypatch) -> None:
    written = await _patch(monkeypatch, _project(), ProjectUpdate(archived=True), pinned=True)

    assert str(written.archived_at) == "now()"
    # Pinning is for the projects in use.
    assert written.pinned_at is None
    assert written.unpinned_for_everyone


async def test_restoring_clears_it(monkeypatch) -> None:
    written = await _patch(monkeypatch, _project(archived=True), ProjectUpdate(archived=False))

    assert written.archived_at is None


@pytest.mark.parametrize("archived", [True, False])
async def test_archiving_or_restoring_keeps_updated_at(monkeypatch, archived: bool) -> None:
    written = await _patch(
        monkeypatch, _project(archived=not archived), ProjectUpdate(archived=archived)
    )

    # Not a change to the project: it would otherwise jump to the top.
    assert written.updated_at is Project.updated_at


async def test_an_archived_project_cannot_be_pinned(monkeypatch) -> None:
    with pytest.raises(ProjectArchivedError):
        await _patch(monkeypatch, _project(archived=True), ProjectUpdate(pinned=True))


async def test_restoring_and_pinning_in_one_request_pins(monkeypatch) -> None:
    written = await _patch(
        monkeypatch, _project(archived=True), ProjectUpdate(archived=False, pinned=True)
    )

    assert written.archived_at is None
    assert str(written.pinned_at) == "now()"


async def test_an_archived_project_can_still_be_renamed(monkeypatch) -> None:
    project = _project(archived=True)

    written = await _patch(monkeypatch, project, ProjectUpdate(name="renamed"))

    assert project.name == "renamed"
    assert written.updated_at is not Project.updated_at


async def test_an_archived_projects_instructions_cannot_change(monkeypatch) -> None:
    # Its sessions would work with them; a project's name is only how it reads.
    with pytest.raises(ProjectArchivedError):
        await _patch(monkeypatch, _project(archived=True), ProjectUpdate(instructions="new"))


async def test_restoring_with_new_instructions_takes_them(monkeypatch) -> None:
    project = _project(archived=True)

    await _patch(monkeypatch, project, ProjectUpdate(archived=False, instructions="new"))

    assert project.instructions == "new"


class TestScheduleNamingAnArchivedProject:
    """The schedule form sends ``project_id`` on every save, so keeping an
    archived project named must pass, and only a move into one is refused."""

    async def _edit(self, monkeypatch, schedule, body: ScheduleUpdate) -> None:
        archived = _project(archived=True)
        monkeypatch.setattr(schedule_api, "_get_or_404", AsyncMock(return_value=schedule))
        monkeypatch.setattr(
            schedule_api.lifecycle, "apply_owner_edit", MagicMock(return_value=False)
        )
        monkeypatch.setattr(schedule_api, "_schedule_responses", AsyncMock(return_value=[None]))
        await schedule_api.update_schedule.__wrapped__(
            request=None,
            schedule_id=1,
            body=body,
            db=access_db(archived, member_of(archived, ProjectRole.EDITOR)),
            current_user=SimpleNamespace(id=7),
        )

    async def test_keeping_it_named_is_an_ordinary_edit(self, monkeypatch) -> None:
        project_id = uuid4()
        schedule = SimpleNamespace(id=1, project_id=project_id, prompt="old")

        await self._edit(monkeypatch, schedule, ScheduleUpdate(prompt="new", project_id=project_id))

        assert schedule.prompt == "new"
        assert schedule.project_id == project_id

    async def test_moving_into_it_is_refused(self, monkeypatch) -> None:
        schedule = SimpleNamespace(id=1, project_id=None, prompt="old")

        with pytest.raises(ProjectArchivedError):
            await self._edit(monkeypatch, schedule, ScheduleUpdate(project_id=uuid4()))
