"""A project's skills and Connectors: what the project endpoints store, and
how a turn in the project picks its skills up."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.public import project as endpoint
from app.errors import ConnectorNotOwnedError
from app.models.project import Project
from app.schemas.project import ProjectCreate, ProjectUpdate
from app.schemas.session import CONNECTORS_MAX, SKILLS_MAX
from app.services.session import enqueue

_NOW = datetime(2026, 12, 1, tzinfo=UTC)


class TestSchema:
    def test_a_project_starts_with_neither(self) -> None:
        body = ProjectCreate(name="p")
        assert (body.skills, body.connectors) == ([], [])

    def test_an_update_leaves_both_alone_unless_named(self) -> None:
        body = ProjectUpdate(name="renamed")
        assert (body.skills, body.connectors) == (None, None)

    @pytest.mark.parametrize(
        ("field", "value"),
        [("skills", ["s"] * (SKILLS_MAX + 1)), ("connectors", [1] * (CONNECTORS_MAX + 1))],
    )
    def test_each_is_capped_as_a_turns_picks_are(self, field: str, value: list) -> None:
        with pytest.raises(ValidationError):
            ProjectCreate(name="p", **{field: value})


def _project() -> Project:
    return Project(
        id=uuid4(),
        user_id=7,
        name="p",
        instructions="",
        icon=None,
        skills=[],
        created_at=_NOW,
        updated_at=_NOW,
        pinned_at=None,
    )


class TestUpdate:
    async def _patch(
        self,
        monkeypatch,
        project: Project,
        body: ProjectUpdate,
        *,
        require_owned: AsyncMock | None = None,
    ) -> tuple[AsyncMock, SimpleNamespace]:
        written = SimpleNamespace()

        async def refresh(row: Project) -> None:
            written.updated_at = row.updated_at
            row.updated_at = _NOW

        db = MagicMock(commit=AsyncMock(), refresh=refresh)
        monkeypatch.setattr(
            endpoint.project_ownership, "require_owned_project", AsyncMock(return_value=project)
        )
        monkeypatch.setattr(
            endpoint.connector_ownership,
            "require_owned_connectors",
            require_owned or AsyncMock(side_effect=lambda _db, *, user_id, ids: ids),
        )
        replace = AsyncMock()
        monkeypatch.setattr(endpoint.project_connectors, "replace", replace)
        monkeypatch.setattr(
            endpoint.project_connectors, "configured_ids", AsyncMock(return_value=[3])
        )
        await endpoint.update_project.__wrapped__(
            request=None,
            project_id=project.id,
            body=body,
            db=db,
            current_user=SimpleNamespace(id=project.user_id),
        )
        return replace, written

    async def test_replaces_the_connectors_with_the_owned_set(self, monkeypatch) -> None:
        project = _project()

        replace, written = await self._patch(
            monkeypatch,
            project,
            ProjectUpdate(connectors=[3, 3]),
            require_owned=AsyncMock(return_value=[3]),
        )

        assert replace.await_args.args[1:] == (project.id, [3])
        # The rows changed, not the project's own: stamped by hand, or the
        # list would not move it up.
        assert str(written.updated_at) == "now()"

    async def test_a_connector_not_the_callers_is_refused(self, monkeypatch) -> None:
        project = _project()

        with pytest.raises(ConnectorNotOwnedError):
            await self._patch(
                monkeypatch,
                project,
                ProjectUpdate(connectors=[9]),
                require_owned=AsyncMock(side_effect=ConnectorNotOwnedError("Unknown: [9]")),
            )

    async def test_skills_replace_the_whole_set(self, monkeypatch) -> None:
        project = _project()
        project.skills = ["old"]

        replace, _ = await self._patch(monkeypatch, project, ProjectUpdate(skills=["pdf", "deck"]))

        assert project.skills == ["pdf", "deck"]
        replace.assert_not_awaited()

    async def test_a_rename_leaves_both_alone(self, monkeypatch) -> None:
        project = _project()
        project.skills = ["pdf"]

        replace, _ = await self._patch(monkeypatch, project, ProjectUpdate(name="renamed"))

        assert project.skills == ["pdf"]
        replace.assert_not_awaited()


class TestTurnSkills:
    async def test_a_session_outside_any_project_reads_nothing(self) -> None:
        db = MagicMock(scalar=AsyncMock())

        assert await enqueue._project_skills(db, None) == []
        db.scalar.assert_not_awaited()

    async def test_a_session_in_a_project_reads_its_skills(self) -> None:
        db = MagicMock(scalar=AsyncMock(return_value=["pdf"]))

        assert await enqueue._project_skills(db, uuid4()) == ["pdf"]

    async def test_they_follow_the_turns_own_picks_through_the_same_filter(
        self, monkeypatch, run_enqueue
    ) -> None:
        # Through the filter, so a project skill retired since stops loading
        # like a stale pick does; after the turn's picks, which keep their
        # order in the agent's reminder.
        resolved = AsyncMock(return_value=[])
        monkeypatch.setattr(enqueue, "filter_invokable_skills", resolved)
        monkeypatch.setattr(enqueue, "_project_skills", AsyncMock(return_value=["deck", "pdf"]))

        await run_enqueue(AsyncMock(), skills=["pdf"])

        picks = resolved.await_args_list[0]
        assert picks.args[2] == ["pdf", "deck", "pdf"]
        assert "official_only" not in picks.kwargs
