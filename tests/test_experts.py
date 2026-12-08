"""Experts: the ``EXPERT.md`` format, how they read per locale, and how a
session under one is created and carries its skills."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.api.public import expert as expert_api
from app.errors import ExpertNotFoundError
from app.models.expert import Expert, ExpertStatus
from app.models.session import AgentType
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.schemas.session import SessionCreate
from app.services import expert as expert_service
from app.services.expert import resolve_starters
from app.services.expert_definition import ExpertDefinitionError, parse_expert_md
from app.services.session import enqueue
from tests.compiled_sql import compiled_sql

_FILE = """---
name: data-analyst
metadata:
  display_name: {zh-CN: 数据分析师, zh-HK: 數據分析師, en-US: Data Analyst}
  title: {zh-CN: 数据分析与报表, en-US: Analysis and reporting}
  description: {zh-CN: 读懂你的表格, en-US: Reads your spreadsheets}
  skills: [data-analysis, xlsx]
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
        assert parse_expert_md(_FILE).skills == ["data-analysis", "xlsx"]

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
        **{"skills": ["xlsx", "data-analysis", "gone"], **over},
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

    def test_lists_only_skills_a_user_can_find_on_the_skills_page(self):
        # ``xlsx`` is an agent-only SYSTEM skill and ``gone`` is no listed
        # skill: neither is anything the user could look up.
        listed = {"data-analysis": _official("data-analysis", "数据分析")}

        fields = expert_api._fields(_expert(), listed, "en-US")

        assert [skill.display_name for skill in fields["skills"]] == ["Data Analysis"]


class TestOnlyAPublishedExpertIsRead:
    def test_the_lookup_reads_published_rows_only(self):
        sql = compiled_sql(expert_service.published_expert_query(3))

        assert "expert.id = 3" in sql
        assert "expert.status = 'PUBLISHED'" in sql

    async def test_starting_under_a_retired_or_staged_expert_is_refused(self):
        db = MagicMock(scalar=AsyncMock(return_value=None))

        with pytest.raises(ExpertNotFoundError):
            await expert_service.require_published_expert(db, 3)

    async def test_a_retired_experts_conversations_carry_no_skills(self):
        db = MagicMock(scalar=AsyncMock(return_value=None))

        assert await enqueue._expert_skills(db, 3) == []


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
        db = MagicMock(scalar=AsyncMock(return_value=_expert(skills=["pdf"])))

        assert await enqueue._expert_skills(db, 3) == ["pdf"]

    async def test_they_follow_the_project_through_the_same_filter(
        self, monkeypatch, run_enqueue
    ) -> None:
        resolved = AsyncMock(return_value=[])
        monkeypatch.setattr(enqueue, "filter_invokable_skills", resolved)
        monkeypatch.setattr(enqueue, "_project_skills", AsyncMock(return_value=["deck"]))
        monkeypatch.setattr(enqueue, "_expert_skills", AsyncMock(return_value=["sheet"]))

        await run_enqueue(AsyncMock(), skills=["pdf"])

        assert resolved.await_args.args[2] == ["pdf", "deck", "sheet"]
