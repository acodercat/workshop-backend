"""Experts: the ``EXPERT.md`` format, how they read per locale, and how a
session under one is created and carries its skills."""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.api.public import expert as expert_api, session as session_api
from app.errors import ExpertNotFoundError, ExpertUnavailableError, SessionHasExpertError
from app.models.expert import Expert, ExpertStatus
from app.models.session import AgentType, Session
from app.models.session_turn import SessionTurn
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.models.user import User
from app.schemas.session import ExpertReference, MessageCreate, SessionCreate
from app.services import expert as expert_service
from app.services.expert import render_expert_reminder, resolve_starters
from app.services.expert_definition import ExpertDefinitionError, parse_expert_md
from app.services.session import enqueue

_FILE = """---
name: data-analyst
metadata:
  display_name: {zh-CN: 数据分析师, zh-HK: 數據分析師, en-US: Data Analyst}
  title: {zh-CN: 数据分析与报表, en-US: Analysis and reporting}
  description: {zh-CN: 读懂你的表格, en-US: Reads your spreadsheets}
  skills: [data-analysis, business-reporting]
  icon: chart-column
  sort_order: 2
  starters:
    zh-CN: [" 分析这份数据 "]
    en-US: [Analyse this data]
---

你是数据分析师。
"""


class TestTheFile:
    def test_reads_every_field(self):
        parsed = parse_expert_md(_FILE)

        assert parsed.name == "data-analyst"
        assert parsed.display_name == "数据分析师"
        assert parsed.display_name_i18n == {
            "zh-CN": "数据分析师",
            "zh-HK": "數據分析師",
            "en-US": "Data Analyst",
        }
        assert parsed.title == "数据分析与报表"
        assert parsed.icon == "chart-column"
        assert parsed.instructions == "你是数据分析师。"
        assert parsed.sort_order == 2

    def test_skills_keep_their_order(self):
        assert parse_expert_md(_FILE).skills == ["data-analysis", "business-reporting"]

    def test_starters_are_read_per_locale(self):
        assert parse_expert_md(_FILE).starters_i18n == {
            "zh-CN": ["分析这份数据"],
            "en-US": ["Analyse this data"],
        }

    @pytest.mark.parametrize(
        "text",
        [
            "no frontmatter",
            "---\nname: Bad Name\n---\nbody",
            "---\nname: ok\n---\n   \n",
            "---\nname: ok\nmetadata:\n  icon: Not An Icon\n---\nbody",
            "---\nname: ok\nmetadata:\n  skills: pdf\n---\nbody",
            "---\nname: ok\nmetadata:\n  starters: [a]\n---\nbody",
            "---\nname: ok\nmetadata:\n  skills: [pdf, pdf]\n---\nbody",
            "---\nname: ok\nmetadata:\n  starters: {zh-CN: [a, a]}\n---\nbody",
            "---\nname: ok\nmetadata:\n  starters: {zh-CN: [a, '  ']}\n---\nbody",
            "---\nname: ok\nmetadata:\n  starters: {de-DE: [a]}\n---\nbody",
            "---\nname: ok\nmetadata:\n  starters: {zh-CN: [a, b, c, d, e, f, g]}\n---\nbody",
            f"---\nname: ok\nmetadata:\n  starters: {{zh-CN: [{'长' * 501}]}}\n---\nbody",
            "---\nname: ok\nmetadata:\n  display_name: {de-DE: Experte}\n---\nbody",
            f"---\nname: ok\nmetadata:\n  title: {'长' * 129}\n---\nbody",
            "---\nname: ok\nmetadata:\n  sort_order: yes\n---\nbody",
            "---\nname: ok\nmetadata:\n  title: {}\n---\nbody",
        ],
        ids=[
            "no-frontmatter",
            "bad-name",
            "empty-body",
            "bad-icon",
            "skills",
            "starters",
            "duplicate-skill",
            "duplicate-starter",
            "blank-starter",
            "unknown-starter-locale",
            "too-many-starters",
            "long-starter",
            "unknown-name-locale",
            "long-title",
            "sort-order",
            "empty-title-map",
        ],
    )
    def test_a_malformed_file_is_refused_not_half_loaded(self, text):
        with pytest.raises(ExpertDefinitionError):
            parse_expert_md(text)


class TestStarters:
    def test_the_readers_language_first_then_the_default(self):
        starters = {"zh-CN": ["简"], "en-US": ["en"]}

        assert resolve_starters(starters, "en-US") == ["en"]
        assert resolve_starters(starters, "zh-HK") == ["简"]
        assert resolve_starters(None, "en-US") == []


def _expert(**over) -> Expert:
    parsed = parse_expert_md(_FILE)
    return Expert(
        id=3,
        name=parsed.name,
        status=ExpertStatus.PUBLISHED,
        display_name=parsed.display_name,
        display_name_i18n=parsed.display_name_i18n,
        title=parsed.title,
        title_i18n=parsed.title_i18n,
        description=parsed.description,
        description_i18n=parsed.description_i18n,
        icon=parsed.icon,
        instructions=parsed.instructions,
        starters_i18n=parsed.starters_i18n,
        **{"skills": ["data-analysis", "business-reporting"], **over},
    )


def _official(name: str, display_name: str) -> Skill:
    return Skill(
        name=name,
        display_name=display_name,
        display_name_i18n={"en-US": "Data Analysis"},
        origin=SkillOrigin.OFFICIAL,
        status=SkillStatus.PUBLISHED,
        icon="chart-pie",
    )


class TestHowAnExpertReads:
    def test_in_the_readers_language(self):
        fields = expert_api._fields(_expert(), {}, "en-US")

        assert (fields["display_name"], fields["title"], fields["starters"]) == (
            "Data Analyst",
            "Analysis and reporting",
            ["Analyse this data"],
        )

    def test_lists_its_live_skills_and_is_ready_when_all_are(self):
        live = {
            "data-analysis": _official("data-analysis", "数据分析"),
            "business-reporting": _official("business-reporting", "营运数据报告"),
        }

        fields = expert_api._fields(_expert(), live, "en-US")

        assert [skill.name for skill in fields["skills"]] == ["data-analysis", "business-reporting"]
        assert fields["ready"] is True

    def test_a_skill_gone_since_leaves_it_listed_but_not_ready(self):
        live = {"data-analysis": _official("data-analysis", "数据分析")}

        fields = expert_api._fields(_expert(), live, "en-US")

        assert [skill.name for skill in fields["skills"]] == ["data-analysis"]
        assert fields["ready"] is False

    def test_is_found_by_its_name_description_and_skills_in_every_language(self):
        live = {"data-analysis": _official("data-analysis", "数据分析")}

        search_text = expert_api._fields(_expert(), live, "en-US")["search_text"]

        for text in (
            "Data Analyst",
            "数据分析师",
            "數據分析師",
            "Reads your spreadsheets",
            "读懂你的表格",
            "数据分析",
        ):
            assert text in search_text


def _db(expert: Expert | None, live: list[Skill]) -> MagicMock:
    """A session that finds *expert* by id and *live* among skills."""
    return MagicMock(scalar=AsyncMock(return_value=expert), scalars=AsyncMock(return_value=live))


_LIVE = [
    _official("data-analysis", "数据分析"),
    _official("business-reporting", "营运数据报告"),
]


class TestUsingAnExpert:
    async def test_a_ready_one_is_used(self):
        expert = _expert()

        assert await expert_service.require_ready_expert(_db(expert, _LIVE), 3) is expert

    async def test_one_not_published_is_refused(self):
        with pytest.raises(ExpertUnavailableError):
            await expert_service.require_ready_expert(_db(None, _LIVE), 3)

    async def test_one_missing_a_skill_is_refused_not_run_without_it(self):
        with pytest.raises(ExpertUnavailableError):
            await expert_service.require_ready_expert(_db(_expert(), _LIVE[:1]), 3)

    async def test_reading_one_not_published_is_not_found(self):
        with pytest.raises(ExpertNotFoundError):
            await expert_service.require_published_expert(_db(None, []), 3)

    async def test_several_are_checked_in_one_query(self):
        db = MagicMock(scalars=AsyncMock(return_value=[3]))
        with pytest.raises(ExpertNotFoundError, match="id 4"):
            await expert_service.require_published_experts(db, [3, 4])
        db.scalars.assert_awaited_once()

    async def test_none_to_check_asks_nothing(self):
        db = MagicMock(scalars=AsyncMock())
        await expert_service.require_published_experts(db, [])
        db.scalars.assert_not_awaited()

    def test_a_message_bringing_it_in_tells_the_agent_its_role(self):
        reminder = expert_service.render_expert_reminder(_expert())

        assert "数据分析师" in reminder
        assert _expert().instructions in reminder


class TestStartingASession:
    def test_an_expert_session_runs_as_full(self):
        with pytest.raises(ValidationError):
            SessionCreate(expert_id=3, agent_type=AgentType.LITE)

        assert SessionCreate(expert_id=3).expert_id == 3


class TestTurnSkills:
    async def test_a_session_under_no_expert_reads_nothing(self) -> None:
        db = MagicMock(scalar=AsyncMock())

        assert await enqueue._expert_skills(db, None) == []
        db.scalar.assert_not_awaited()

    async def test_a_session_under_an_expert_reads_its_skills(self) -> None:
        db = _db(_expert(), _LIVE)

        assert await enqueue._expert_skills(db, 3) == ["data-analysis", "business-reporting"]

    async def test_a_session_whose_expert_was_retired_stops(self) -> None:
        # Not run on as a plain chat: the user picked the expert.
        with pytest.raises(ExpertUnavailableError):
            await enqueue._expert_skills(_db(None, _LIVE), 3)

    async def test_are_official_and_stand_in_for_a_same_named_pick(
        self, monkeypatch, run_enqueue
    ) -> None:
        # The user picked their own "data-analysis"; the expert carries the
        # official one, which is what the turn loads.
        async def resolve(_db, _user_id, names, *, official_only=False):
            origin = "official" if official_only else "custom"
            return [{"id": 1, "name": name, "bundle_key": f"{origin}/{name}"} for name in names]

        monkeypatch.setattr(enqueue, "filter_invokable_skills", resolve)
        monkeypatch.setattr(enqueue, "_project_skills", AsyncMock(return_value=[]))
        monkeypatch.setattr(enqueue, "_expert_skills", AsyncMock(return_value=["data-analysis"]))
        db = MagicMock(
            flush=AsyncMock(), commit=AsyncMock(), execute=AsyncMock(return_value=MagicMock())
        )

        await run_enqueue(AsyncMock(), db, skills=["data-analysis", "pdf"], expert_skills=["sheet"])

        turn = next(c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], SessionTurn))
        assert [skill["bundle_key"] for skill in turn.skills] == [
            "custom/pdf",
            "official/data-analysis",
            "official/sheet",
        ]


async def _send(
    monkeypatch, body: MessageCreate, *, session_expert: int | None, locale: str = "zh-CN"
) -> AsyncMock:
    """Run the message endpoint against a session under *session_expert*."""
    session = Session(id=uuid.uuid4(), user_id=7, expert_id=session_expert)
    queue = AsyncMock()
    monkeypatch.setattr(session_api, "_get_or_404", AsyncMock(return_value=session))
    monkeypatch.setattr(session_api, "queue_user_message", queue)
    monkeypatch.setattr(session_api, "require_ready_expert", AsyncMock(return_value=_expert()))
    await session_api.create_message.__wrapped__(
        request=MagicMock(),
        session_id=session.id,
        body=body,
        db=MagicMock(),
        redis=AsyncMock(),
        current_user=User(id=7),
        locale=locale,
    )
    return queue


class TestAMessageBringingAnExpertIn:
    async def test_runs_that_turn_in_its_role_with_its_skills(self, monkeypatch):
        body = MessageCreate(content="看看这份表", skills=["pdf"], expert_id=3)

        queue = await _send(monkeypatch, body, session_expert=None)

        sent = queue.await_args.kwargs
        assert sent["skills"] == ["pdf"]
        assert sent["expert_skills"] == ["data-analysis", "business-reporting"]
        assert sent["reminders"] == [render_expert_reminder(_expert())]

    async def test_runs_in_the_sandbox_its_skills_need(self, monkeypatch):
        # Even in a LITE session, and from a client that names no mode.
        body = MessageCreate(content="hi", expert_id=3)

        queue = await _send(monkeypatch, body, session_expert=None)

        assert queue.await_args.kwargs["agent_type"] is AgentType.FULL

    async def test_names_it_in_the_senders_language(self, monkeypatch):
        body = MessageCreate(content="hi", expert_id=3)

        queue = await _send(monkeypatch, body, session_expert=None, locale="en-US")

        assert queue.await_args.kwargs["expert"] == ExpertReference(
            id=3, display_name="Data Analyst"
        )

    async def test_is_refused_in_a_conversation_under_an_expert(self, monkeypatch):
        body = MessageCreate(content="hi", expert_id=3)

        with pytest.raises(SessionHasExpertError):
            await _send(monkeypatch, body, session_expert=5)
