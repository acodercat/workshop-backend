"""A project's skills, Connectors and experts: what the project endpoints
store, and how a turn in the project picks its skills up."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.public import project as endpoint, session as session_api
from app.errors import ConnectorNotOwnedError, ExpertNotFoundError
from app.models.message import Message
from app.models.project import Project
from app.models.project_member import ProjectRole
from app.models.session import Session
from app.models.user import User
from app.schemas.project import EXPERTS_MAX, ProjectCreate, ProjectUpdate
from app.schemas.session import CONNECTORS_MAX, SKILLS_MAX, MessageCreate, SkillReference
from app.services.session import enqueue
from tests.compiled_sql import compiled_sql
from tests.project_fakes import access_db, member_of, project_row

_NOW = datetime(2026, 12, 1, tzinfo=UTC)

_DECK_I18N = {"zh-CN": "简报", "zh-HK": "簡報", "en-US": "Deck"}


def _skill_row(**over: object) -> SimpleNamespace:
    return SimpleNamespace(
        **{"id": 2, "name": "deck", "display_name": "简报", "display_name_i18n": _DECK_I18N, **over}
    )


def _refs_db(*rows: SimpleNamespace) -> MagicMock:
    return MagicMock(
        execute=AsyncMock(return_value=MagicMock(all=MagicMock(return_value=list(rows))))
    )


class TestSchema:
    def test_a_project_starts_with_none(self) -> None:
        body = ProjectCreate(name="p")
        assert (body.skills, body.connectors, body.experts) == ([], [], [])

    def test_an_update_leaves_them_alone_unless_named(self) -> None:
        body = ProjectUpdate(name="renamed")
        assert (body.skills, body.connectors, body.experts) == (None, None, None)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("skills", ["s"] * (SKILLS_MAX + 1)),
            ("connectors", [1] * (CONNECTORS_MAX + 1)),
            ("experts", [1] * (EXPERTS_MAX + 1)),
        ],
    )
    def test_each_is_capped(self, field: str, value: list) -> None:
        with pytest.raises(ValidationError):
            ProjectCreate(name="p", **{field: value})


def _project() -> Project:
    return project_row()


class TestUpdate:
    async def _patch(
        self,
        monkeypatch,
        project: Project,
        body: ProjectUpdate,
        *,
        require_owned: AsyncMock | None = None,
        configured: list[int] | None = None,
        published: AsyncMock | None = None,
    ) -> tuple[AsyncMock, SimpleNamespace]:
        written = SimpleNamespace()

        async def refresh(row: object) -> None:
            if isinstance(row, Project):
                written.updated_at = row.updated_at
                row.updated_at = _NOW

        db = access_db(project, member_of(project, ProjectRole.EDITOR), refresh=refresh)
        monkeypatch.setattr(
            endpoint.connector_ownership,
            "require_owned_connectors",
            require_owned or AsyncMock(side_effect=lambda _db, *, user_id, ids: ids),
        )
        monkeypatch.setattr(endpoint, "require_published_experts", published or AsyncMock())
        replace = AsyncMock()
        monkeypatch.setattr(endpoint.project_connectors, "replace", replace)
        monkeypatch.setattr(
            endpoint.project_connectors,
            "configured_ids",
            AsyncMock(return_value=[] if configured is None else configured),
        )
        await endpoint.update_project.__wrapped__(
            request=None,
            project_id=project.id,
            body=body,
            db=db,
            current_user=SimpleNamespace(id=project.user_id, name="Editor"),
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

    async def test_an_editor_may_keep_connectors_that_are_not_theirs(self, monkeypatch) -> None:
        # Connectors are someone's own credentials: an editor can add only
        # theirs, but saving the set must not refuse another member's that
        # is already in it.
        project = _project()
        require_owned = AsyncMock(return_value=[5])

        replace, _ = await self._patch(
            monkeypatch,
            project,
            ProjectUpdate(connectors=[3, 5]),
            require_owned=require_owned,
            configured=[3],
        )

        assert require_owned.await_args.kwargs["ids"] == [5]
        assert replace.await_args.args[1:] == (project.id, [3, 5])

    async def test_skills_replace_the_whole_set(self, monkeypatch) -> None:
        project = _project()
        project.skills = ["old"]

        replace, _ = await self._patch(monkeypatch, project, ProjectUpdate(skills=["pdf", "deck"]))

        assert project.skills == ["pdf", "deck"]
        replace.assert_not_awaited()

    async def test_experts_replace_the_whole_set_checking_the_new_ones(self, monkeypatch) -> None:
        project = _project()
        project.experts = [1, 2]
        published = AsyncMock()

        await self._patch(
            monkeypatch, project, ProjectUpdate(experts=[2, 3, 3]), published=published
        )

        assert project.experts == [2, 3]
        # One already in the project stays though retired since.
        assert published.await_args.args[1] == [3]

    async def test_an_expert_not_published_is_refused(self, monkeypatch) -> None:
        project = _project()

        with pytest.raises(ExpertNotFoundError):
            await self._patch(
                monkeypatch,
                project,
                ProjectUpdate(experts=[9]),
                published=AsyncMock(side_effect=ExpertNotFoundError("No expert with id 9.")),
            )
        assert project.experts == []

    async def test_a_rename_leaves_both_alone(self, monkeypatch) -> None:
        project = _project()
        project.skills = ["pdf"]

        replace, _ = await self._patch(monkeypatch, project, ProjectUpdate(name="renamed"))

        assert project.skills == ["pdf"]
        replace.assert_not_awaited()


class TestTurnSkills:
    async def test_a_session_outside_any_project_reads_nothing(self) -> None:
        db = MagicMock(scalar=AsyncMock())

        session = SimpleNamespace(project_id=None, user_id=7)
        assert await enqueue._project_skills(db, session) == []
        db.scalar.assert_not_awaited()

    async def test_a_session_in_a_project_reads_its_skills(self) -> None:
        db = MagicMock(scalar=AsyncMock(return_value=["pdf"]))
        session = SimpleNamespace(project_id=uuid4(), user_id=7)

        assert await enqueue._project_skills(db, session) == ["pdf"]

        # Only while the session's owner is a member, as the worker's claim.
        sql = compiled_sql(db.scalar.await_args.args[0])
        assert "JOIN project_member ON project_member.project_id = project.id" in sql
        assert "project_member.user_id = 7" in sql

    async def test_the_message_names_only_its_own_picks(self) -> None:
        # Shown in the conversation in place of their ``/name``: the
        # project's skills ride along unseen, as before. Names follow
        # ``locale`` (zh-HK here) from ``display_name_i18n``.
        db = _refs_db(
            _skill_row(), _skill_row(id=1, name="pdf", display_name="PDF", display_name_i18n=None)
        )
        snapshots: list[dict[str, str | int]] = [
            {"id": 1, "name": "pdf", "bundle_key": "a"},
            {"id": 2, "name": "deck", "bundle_key": "b"},
            {"id": 3, "name": "sheet", "bundle_key": "c"},
        ]

        assert await enqueue._skill_references(db, snapshots, ["deck", "pdf"], locale="zh-HK") == [
            SkillReference(name="pdf", display_name="PDF"),
            SkillReference(name="deck", display_name="簡報"),
        ]

    async def test_skill_names_follow_the_senders_locale(self) -> None:
        assert await enqueue._skill_references(
            _refs_db(_skill_row()),
            [{"id": 2, "name": "deck", "bundle_key": "b"}],
            ["deck"],
            locale="en-US",
        ) == [SkillReference(name="deck", display_name="Deck")]

    async def test_no_picks_means_no_query(self) -> None:
        db = MagicMock(execute=AsyncMock())

        assert (
            await enqueue._skill_references(
                db, [{"id": 1, "name": "pdf", "bundle_key": "a"}], [], locale="en-US"
            )
            == []
        )
        db.execute.assert_not_awaited()

    @pytest.mark.parametrize(
        "locale,display_name",
        [
            ("en-US", "Deck"),
            # Schedule / IM / queue dispatch omit locale → default language.
            (None, "简报"),
        ],
    )
    async def test_enqueue_stores_skill_names_for_the_locale(
        self, monkeypatch, run_enqueue, locale: str | None, display_name: str
    ) -> None:
        monkeypatch.setattr(
            enqueue,
            "filter_invokable_skills",
            AsyncMock(return_value=[{"id": 2, "name": "deck", "bundle_key": "b"}]),
        )
        db = MagicMock(flush=AsyncMock(), commit=AsyncMock())
        db.execute = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[_skill_row()])))
        options: dict[str, object] = {"skills": ["deck"]}
        if locale is not None:
            options["locale"] = locale

        await run_enqueue(AsyncMock(), db, **options)

        user_messages = [
            call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], Message)
        ]
        assert user_messages[0].blocks[0]["skills"] == [
            {"name": "deck", "display_name": display_name}
        ]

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


class TestCreateMessageLocale:
    """The message endpoint forwards the sender's locale so skill names
    on the message match the composer — same query param experts use."""

    async def _send(self, monkeypatch, *, locale: str) -> AsyncMock:
        session = Session(id=uuid4(), user_id=7)
        queue = AsyncMock()
        monkeypatch.setattr(session_api, "_get_or_404", AsyncMock(return_value=session))
        monkeypatch.setattr(session_api, "queue_user_message", queue)
        await session_api.create_message.__wrapped__(
            request=MagicMock(),
            session_id=session.id,
            body=MessageCreate(content="hi", skills=["deck"]),
            db=MagicMock(),
            redis=AsyncMock(),
            current_user=User(id=7),
            locale=locale,
        )
        return queue

    async def test_forwards_the_senders_locale(self, monkeypatch) -> None:
        queue = await self._send(monkeypatch, locale="en-US")

        assert queue.await_args.kwargs["locale"] == "en-US"
        assert queue.await_args.kwargs["skills"] == ["deck"]

    async def test_an_unsupported_locale_becomes_the_default(self, monkeypatch) -> None:
        queue = await self._send(monkeypatch, locale="de-DE")

        assert queue.await_args.kwargs["locale"] == "zh-CN"
