"""Pinning a project: ``PATCH /projects/{id}`` with ``pinned``, which pins
it for the caller alone and is not a change to the project."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.public import project as endpoint
from app.models.project import Project
from app.models.project_member import ProjectMember, ProjectRole
from app.schemas.project import ProjectUpdate
from tests.project_fakes import NOW, access_db, member_of, project_row


async def _patch(
    monkeypatch,
    project: Project,
    body: ProjectUpdate,
    *,
    pinned: bool,
    role: ProjectRole = ProjectRole.OWNER,
) -> SimpleNamespace:
    """Run the handler; return what it was about to write to the project
    row and to the caller's membership."""
    written = SimpleNamespace()
    member = member_of(project, role, pinned_at=NOW if pinned else None)

    async def refresh(row: Project | ProjectMember) -> None:
        # The database resolves the SQL expressions a real refresh reads
        # back; here they are recorded, then replaced.
        if isinstance(row, ProjectMember):
            written.pinned_at = row.pinned_at
            if row.pinned_at is not None:
                row.pinned_at = NOW
            return
        written.updated_at = row.updated_at
        row.updated_at = NOW

    monkeypatch.setattr(endpoint.project_connectors, "configured_ids", AsyncMock(return_value=[]))
    # Past the rate limiter, which wants a live request.
    await endpoint.update_project.__wrapped__(
        request=None,
        project_id=project.id,
        body=body,
        db=access_db(project, member, refresh=refresh),
        current_user=SimpleNamespace(id=member.user_id, name="Member"),
    )
    return written


async def test_pinning_stamps_the_time(monkeypatch) -> None:
    written = await _patch(monkeypatch, project_row(), ProjectUpdate(pinned=True), pinned=False)

    assert str(written.pinned_at) == "now()"


async def test_unpinning_clears_it(monkeypatch) -> None:
    written = await _patch(monkeypatch, project_row(), ProjectUpdate(pinned=False), pinned=True)

    assert written.pinned_at is None


async def test_pinning_a_pinned_project_keeps_its_place(monkeypatch) -> None:
    written = await _patch(monkeypatch, project_row(), ProjectUpdate(pinned=True), pinned=True)

    assert written.pinned_at == NOW


async def test_a_viewer_may_pin_for_themself(monkeypatch) -> None:
    written = await _patch(
        monkeypatch,
        project_row(),
        ProjectUpdate(pinned=True),
        pinned=False,
        role=ProjectRole.VIEWER,
    )

    assert str(written.pinned_at) == "now()"


@pytest.mark.parametrize("pinned", [True, False])
async def test_only_pinning_keeps_updated_at(monkeypatch, pinned: bool) -> None:
    written = await _patch(
        monkeypatch, project_row(), ProjectUpdate(pinned=pinned), pinned=not pinned
    )

    # Set to itself, so ``onupdate`` does not stamp now(): the project
    # would otherwise jump to the top of the list.
    assert written.updated_at is Project.updated_at


async def test_a_rename_sent_with_a_pin_still_counts_as_a_change(monkeypatch) -> None:
    project = project_row()

    written = await _patch(
        monkeypatch, project, ProjectUpdate(name="renamed", pinned=True), pinned=False
    )

    assert project.name == "renamed"
    assert str(written.pinned_at) == "now()"
    assert written.updated_at is not Project.updated_at


async def test_a_rename_alone_leaves_the_pin_alone(monkeypatch) -> None:
    written = await _patch(monkeypatch, project_row(), ProjectUpdate(name="renamed"), pinned=True)

    assert written.pinned_at == NOW
    assert written.updated_at is not Project.updated_at
