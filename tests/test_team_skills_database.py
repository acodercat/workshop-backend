"""A team's skills against Postgres: submitting, reviewing, who may see and
pick a team skill, and which skill a shared name resolves to.

Visibility is a subquery over live memberships and the name rules are
partial unique indexes, which a fake cannot check, so these run against a
scratch database (``RUN_DB_TESTS=1``). Storage is stubbed.
"""

import secrets
import uuid
from collections.abc import AsyncIterator, Callable
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import select

from app.api.public import (
    project as project_endpoint,
    session as session_endpoint,
    skill as skill_endpoint,
    team as team_endpoint,
    team_skills as endpoint,
)
from app.database import AsyncSessionLocal
from app.errors import (
    SkillNotFoundError,
    TeamArchivedError,
    TeamPermissionError,
    TeamSkillChangedError,
    TeamSkillConflictError,
    TeamSkillPendingError,
    TeamSkillSubmissionNotFoundError,
    TeamSkillSubmissionSettledError,
    TeamTaskProjectError,
)
from app.models.message import Message, MessageRole
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.session_turn import SessionTurn
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.models.user import User
from app.schemas.project import ProjectCreate
from app.schemas.session import QueuedMessageCreate, SessionUpdate, TeamSkillPick
from app.schemas.session_share import ShareCreate
from app.schemas.skill import SkillUpdate
from app.schemas.team import (
    TeamArchive,
    TeamCreate,
    TeamMembersAdd,
    TeamSkillApproval,
    TeamSkillReject,
    TeamSkillSubmit,
)
from app.services import file_storage
from app.services.session import enqueue
from app.services.session.enqueue import filter_invokable_skills
from app.services.team import skills as team_skills
from tests.conftest import requires_database

pytestmark = requires_database

_RUN = secrets.token_hex(4)


@pytest.fixture(autouse=True)
def _storage(monkeypatch) -> list[str]:
    deleted: list[str] = []
    monkeypatch.setattr(file_storage, "copy", lambda policy, source, key: None)
    monkeypatch.setattr(file_storage, "delete", lambda policy, key: deleted.append(key))
    return deleted


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[..., object]]:
    """Throwaway users; their teams, skills and submissions cascade away."""
    made: list[int] = []

    async def make(**fields: object) -> User:
        # Every account here may start teams: the switch itself is tested in
        # test_team.py.
        fields.setdefault("can_create_teams", True)
        async with AsyncSessionLocal() as db:
            name = f"teamskill-{_RUN}-{secrets.token_hex(3)}"
            user = User(name=name, username=name, email=f"{name}@example.com", **fields)
            db.add(user)
            await db.commit()
            made.append(user.id)
            return user

    yield make
    async with AsyncSessionLocal() as db:
        for user_id in made:
            await db.delete(await db.get(User, user_id))
        await db.commit()


@pytest.fixture
async def official() -> AsyncIterator[Callable[..., object]]:
    """Throwaway OFFICIAL skills, which no user owns."""
    made: list[int] = []

    async def make(name: str) -> Skill:
        skill = await _skill(name, origin=SkillOrigin.OFFICIAL)
        made.append(skill.id)
        return skill

    yield make
    async with AsyncSessionLocal() as db:
        for skill_id in made:
            await db.delete(await db.get(Skill, skill_id))
        await db.commit()


def _name() -> str:
    return f"tsk-{_RUN}-{secrets.token_hex(3)}"


async def _skill(name: str, *, origin: SkillOrigin, user: User | None = None) -> Skill:
    async with AsyncSessionLocal() as db:
        skill = Skill(
            user_id=user.id if user else None,
            origin=origin,
            name=name,
            display_name=name,
            description="d",
            bundle_key=f"user_skills/{_RUN}/{uuid.uuid4()}/{name}.zip",
            bundle_size=1,
            status=SkillStatus.PUBLISHED,
        )
        db.add(skill)
        await db.commit()
        return skill


async def _team(owner: User, *members: User):
    async with AsyncSessionLocal() as db:
        team = await team_endpoint.create_team.__wrapped__(
            request=None, body=TeamCreate(name="Policy"), db=db, current_user=owner
        )
    for member in members:
        async with AsyncSessionLocal() as db:
            await team_endpoint.add_team_members.__wrapped__(
                request=None,
                team_id=team.id,
                body=TeamMembersAdd(emails=[member.email]),
                db=db,
                current_user=owner,
            )
    return team.id


async def _submit(team_id, user: User, skill: Skill, **versions):
    async with AsyncSessionLocal() as db:
        return await endpoint.submit_team_skill.__wrapped__(
            request=None,
            team_id=team_id,
            body=TeamSkillSubmit(skill_id=skill.id, **versions),
            db=db,
            current_user=user,
        )


async def _approve(team_id, user: User, submission_id: int, version: str | None = None):
    async with AsyncSessionLocal() as db:
        return await endpoint.approve_team_skill_submission.__wrapped__(
            request=None,
            team_id=team_id,
            submission_id=submission_id,
            db=db,
            current_user=user,
            body=TeamSkillApproval(replace_version=version),
        )


async def _withdraw(team_id, user: User, submission_id: int) -> BackgroundTasks:
    background = BackgroundTasks()
    async with AsyncSessionLocal() as db:
        await endpoint.withdraw_team_skill_submission.__wrapped__(
            request=None,
            team_id=team_id,
            submission_id=submission_id,
            background=background,
            db=db,
            current_user=user,
        )
    return background


async def _listed(user: User) -> dict[str, object]:
    async with AsyncSessionLocal() as db:
        skills = await skill_endpoint.list_skills(db=db, current_user=user, locale="zh-CN")
    return {skill.name: skill for skill in skills}


async def _picked(user: User, name: str) -> list[int]:
    async with AsyncSessionLocal() as db:
        return [int(s["id"]) for s in await filter_invokable_skills(db, user.id, [name])]


async def test_a_members_skill_reaches_the_team_once_an_admin_approves_it(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    bob = await make_user()
    stranger = await make_user()
    team_id = await _team(owner, ann, bob)
    name = _name()
    own = await _skill(name, origin=SkillOrigin.CUSTOM, user=ann)

    submitted = await _submit(team_id, ann, own)
    assert submitted.status == "PENDING" and submitted.mine
    assert name not in await _listed(bob)

    approved = await _approve(team_id, owner, submitted.id)
    assert approved.status == "APPROVED" and not approved.mine
    team_skill = (await _listed(bob))[name]
    assert team_skill.origin == SkillOrigin.TEAM and team_skill.team_id == team_id
    # On for every member until they turn it off: the team chose to share it.
    assert team_skill.enabled
    assert await _picked(bob, name) == [team_skill.id]
    assert name not in await _listed(stranger)
    assert await _picked(stranger, name) == []


async def test_an_admins_own_submission_is_approved_as_it_is_made(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    team_id = await _team(owner, ann)
    name = _name()

    submitted = await _submit(
        team_id, owner, await _skill(name, origin=SkillOrigin.CUSTOM, user=owner)
    )

    assert submitted.status == "APPROVED"
    assert name in await _listed(ann)


async def test_a_new_approval_replaces_the_skill_in_place_keeping_switches(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    team_id = await _team(owner, ann)
    name = _name()
    first = await _submit(team_id, owner, await _skill(name, origin=SkillOrigin.CUSTOM, user=owner))
    team_skill = (await _listed(ann))[name]
    async with AsyncSessionLocal() as db:
        await skill_endpoint.update_skill(
            skill_id=team_skill.id, body=SkillUpdate(enabled=False), db=db, current_user=ann
        )

    async with AsyncSessionLocal() as db:
        await endpoint.retire_team_skill.__wrapped__(
            request=None,
            team_id=team_id,
            skill_id=team_skill.id,
            version=team_skill.version,
            db=db,
            current_user=owner,
        )
    assert name not in await _listed(ann)

    second = await _submit(team_id, ann, await _skill(name, origin=SkillOrigin.CUSTOM, user=ann))
    await _approve(team_id, owner, second.id)
    again = (await _listed(ann))[name]
    assert first.id != second.id
    assert again.id == team_skill.id and not again.enabled


async def test_a_direct_publish_and_a_review_must_confirm_the_exact_version(make_user) -> None:
    owner, member = await make_user(), await make_user()
    team = await _team(owner, member)
    name = _name()
    source = await _skill(name, origin=SkillOrigin.CUSTOM, user=owner)
    with pytest.raises(TeamSkillChangedError):
        await _submit(team, owner, source, source_version="0" * 64)
    await _submit(team, owner, source, source_version=source.version)
    first = (await _listed(member))[name]
    with pytest.raises(TeamSkillChangedError):
        await _submit(team, owner, source)
    await _submit(team, owner, source, replace_version=first.version)
    second = (await _listed(member))[name]
    assert second.id == first.id and first.version != second.version
    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamSkillChangedError):
            await endpoint.retire_team_skill.__wrapped__(
                request=None,
                team_id=team,
                skill_id=first.id,
                version=first.version,
                db=db,
                current_user=owner,
            )
    assert (await _listed(member))[name].version == second.version
    pending = await _submit(
        team, member, await _skill(name, origin=SkillOrigin.CUSTOM, user=member)
    )
    for version in (None, first.version):
        with pytest.raises(TeamSkillChangedError):
            await _approve(team, owner, pending.id, version)
    await _approve(team, owner, pending.id, second.version)
    async with AsyncSessionLocal() as db:
        row = await db.get(Skill, first.id)
        assert row.version not in (first.version, second.version)


async def test_exact_team_pick_survives_namesakes_but_not_changes_or_loss_of_access(
    make_user,
) -> None:
    owner, member, stranger = await make_user(), await make_user(), await make_user()
    first, second = await _team(owner, member), await _team(owner, member)
    name = _name()
    source = await _skill(name, origin=SkillOrigin.CUSTOM, user=owner)
    personal = await _skill(name, origin=SkillOrigin.CUSTOM, user=member)
    for team in (first, second):
        await _submit(team, owner, source)
    async with AsyncSessionLocal() as db:
        catalog = await skill_endpoint.list_skills(db=db, current_user=member, locale="zh-CN")
    picks = {
        s.team_id: TeamSkillPick.model_validate(s, from_attributes=True)
        for s in catalog
        if s.team_id in (first, second)
    }
    chosen = picks[second]
    assert await _picked(member, name) == [personal.id]
    async with AsyncSessionLocal() as db:
        (result,) = await filter_invokable_skills(db, member.id, [chosen])
        assert result["id"] == chosen.id and result["version"] == chosen.version
        assert result["team_id"] == str(second) and str(second) in result["bundle_key"]
        assert await filter_invokable_skills(db, member.id, [chosen, chosen]) == [result]
        assert await filter_invokable_skills(db, member.id, [name, chosen, name]) == [result]
        stale = chosen.model_copy(update={"version": "0" * 64})
        with pytest.raises(TeamSkillChangedError):
            await filter_invokable_skills(db, member.id, [chosen, stale])
        with pytest.raises(TeamSkillChangedError):
            await filter_invokable_skills(db, stranger.id, [chosen])
        with pytest.raises(TeamSkillConflictError):
            await filter_invokable_skills(db, member.id, list(picks.values()))
        with pytest.raises(TeamSkillChangedError):
            await filter_invokable_skills(
                db, member.id, [chosen.model_copy(update={"team_id": first})]
            )
    await _submit(second, owner, source, replace_version=chosen.version)
    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamSkillChangedError):
            await filter_invokable_skills(db, member.id, [chosen])
    async with AsyncSessionLocal() as db:
        await team_endpoint.set_team_archive.__wrapped__(
            request=None, team_id=first, body=TeamArchive(archived=True), db=db, current_user=owner
        )
    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamSkillChangedError):
            await filter_invokable_skills(db, member.id, [picks[first]])


@pytest.mark.parametrize("context", ["private", "existing", "shared", "project"])
async def test_team_task_privacy_is_set_on_first_send_only(make_user, monkeypatch, context):
    owner, member = await make_user(), await make_user()
    team = await _team(owner, member)
    source = await _skill(_name(), origin=SkillOrigin.CUSTOM, user=owner)
    await _submit(team, owner, source)
    monkeypatch.setattr(enqueue.credits, "reserve_for_turn", AsyncMock())
    monkeypatch.setattr(enqueue.credits, "settle_open_for_user", AsyncMock())
    async with AsyncSessionLocal() as db:
        skill = await db.scalar(select(Skill).where(Skill.team_id == team))
        pick = TeamSkillPick.model_validate(skill, from_attributes=True)
        project = await project_endpoint.create_project.__wrapped__(
            request=None, db=db, current_user=member, body=ProjectCreate(name="Work")
        )
        session = Session(
            user_id=member.id,
            model_id="m",
            tier=Tier.FAST,
            agent_type=AgentType.FULL,
            status=SessionStatus.COMPLETE,
            project_id=project.id if context == "project" else None,
        )
        db.add(session)
        await db.flush()
        if context == "existing":
            db.add(Message(session_id=session.id, role=MessageRole.USER, blocks=[]))
        await db.commit()
        params = {"db": db, "current_user": member, "session_id": session.id}
        if context == "shared":
            link = await session_endpoint.create_share.__wrapped__(
                request=None, body=ShareCreate(), **params
            )
        await enqueue.queue_user_message(
            db, AsyncMock(), session, content="brief", files=[], skills=[pick], thinking_effort=None
        )
        await db.refresh(session)
        policy = await session_endpoint.get_share_settings(**params)
        assert policy.team_task == (context == "private")
        assert policy.in_project == (context == "project")
        if context == "shared":
            assert policy.share.token == link.token
        turn = await db.scalar(select(SessionTurn).where(SessionTurn.session_id == session.id))
        assert turn.skills[0]["version"] == pick.version
        message = await db.scalar(
            select(Message).where(Message.session_id == session.id).order_by(Message.id.desc())
        )
        assert message.blocks[0]["skills"][0]["team_skill"] == pick.model_dump(mode="json")
        if context == "private":
            with pytest.raises(TeamTaskProjectError):
                await session_endpoint.update_session.__wrapped__(
                    request=None,
                    redis=AsyncMock(),
                    body=SessionUpdate(project_id=project.id),
                    **params,
                )


async def test_steering_keeps_the_team_bundle_already_used_by_a_turn(make_user, monkeypatch):
    owner = await make_user()
    source = await _skill(_name(), origin=SkillOrigin.CUSTOM, user=owner)
    team = await _team(owner)
    await _submit(team, owner, source)
    monkeypatch.setattr(enqueue.credits, "reserve_for_turn", AsyncMock())
    monkeypatch.setattr(enqueue.credits, "settle_open_for_user", AsyncMock())
    async with AsyncSessionLocal() as db:
        session = Session(
            user_id=owner.id,
            model_id="m",
            tier=Tier.FAST,
            agent_type=AgentType.FULL,
            status=SessionStatus.COMPLETE,
        )
        db.add(session)
        await db.commit()
        await enqueue.queue_user_message(
            db, AsyncMock(), session, content="begin", files=[], thinking_effort=None
        )
        params = {"request": None, "db": db, "current_user": owner, "session_id": session.id}
        skill = await db.scalar(select(Skill).where(Skill.team_id == team))
        pick = TeamSkillPick.model_validate(skill, from_attributes=True)

        async def add(selected):
            return await session_endpoint.create_queued_message.__wrapped__(
                body=QueuedMessageCreate(content="follow up", skills=[selected]),
                locale="en-US",
                **params,
            )

        first = await add(pick)
        await session_endpoint.steer_with_queued_message.__wrapped__(
            queued_message_id=first.id, **params
        )
        assert first.skill_snapshots[0]["version"] == pick.version
        personal = await add(source.name)
        with pytest.raises(TeamSkillConflictError):
            await session_endpoint.steer_with_queued_message.__wrapped__(
                queued_message_id=personal.id, **params
            )
        assert personal.steer_turn_id is None
        same = await add(pick)
        await session_endpoint.steer_with_queued_message.__wrapped__(
            queued_message_id=same.id, **params
        )
        assert same.steer_turn_id == first.steer_turn_id


async def test_one_submission_of_a_name_waits_at_a_time(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    bob = await make_user()
    team_id = await _team(owner, ann, bob)
    name = _name()
    await _submit(team_id, ann, await _skill(name, origin=SkillOrigin.CUSTOM, user=ann))

    with pytest.raises(TeamSkillPendingError):
        await _submit(team_id, bob, await _skill(name, origin=SkillOrigin.CUSTOM, user=bob))


async def test_only_ones_own_live_skill_is_submitted(make_user, official) -> None:
    owner = await make_user()
    ann = await make_user()
    team_id = await _team(owner, ann)

    with pytest.raises(SkillNotFoundError):
        await _submit(team_id, ann, await official(_name()))
    with pytest.raises(SkillNotFoundError):
        await _submit(team_id, ann, await _skill(_name(), origin=SkillOrigin.CUSTOM, user=owner))


async def test_a_rejection_is_kept_for_its_author_and_settles_the_submission(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    team_id = await _team(owner, ann)
    submitted = await _submit(
        team_id, ann, await _skill(_name(), origin=SkillOrigin.CUSTOM, user=ann)
    )

    async with AsyncSessionLocal() as db:
        rejected = await endpoint.reject_team_skill_submission.__wrapped__(
            request=None,
            team_id=team_id,
            submission_id=submitted.id,
            body=TeamSkillReject(note="  Needs a README  "),
            db=db,
            current_user=owner,
        )
    assert (rejected.status, rejected.review_note) == ("REJECTED", "Needs a README")

    async with AsyncSessionLocal() as db:
        mine = await endpoint.list_my_skill_submissions(db=db, current_user=ann)
    assert [(s.id, s.review_note) for s in mine] == [(submitted.id, "Needs a README")]
    with pytest.raises(TeamSkillSubmissionSettledError):
        await _approve(team_id, owner, submitted.id)


async def test_archiving_freezes_a_pending_submission_until_restore(make_user):
    owner, author = await make_user(), await make_user()
    team = await _team(owner, author)
    skill = await _skill(_name(), origin=SkillOrigin.CUSTOM, user=author)
    pending = await _submit(team, author, skill)

    async def archive(value):
        async with AsyncSessionLocal() as db:
            await team_endpoint.set_team_archive.__wrapped__(
                request=None,
                team_id=team,
                body=TeamArchive(archived=value),
                db=db,
                current_user=owner,
            )
            return await endpoint.list_my_skill_submissions(db=db, current_user=author)

    assert await archive(True) == []
    with pytest.raises(TeamArchivedError):
        await _withdraw(team, author, pending.id)
    assert [row.id for row in await archive(False)] == [pending.id]
    await _withdraw(team, author, pending.id)


async def test_pending_submissions_remain_withdrawable_beyond_recent_history(
    make_user, monkeypatch
) -> None:
    monkeypatch.setattr(team_skills, "_LIST_LIMIT", 1)
    owner, author = await make_user(), await make_user()
    first, second = await _team(owner, author), await _team(author)
    skill = await _skill(_name(), origin=SkillOrigin.CUSTOM, user=author)
    pending = await _submit(first, author, skill)
    recent = await _submit(second, author, skill)

    async with AsyncSessionLocal() as db:
        mine = await endpoint.list_my_skill_submissions(db=db, current_user=author)
    assert [row.id for row in mine] == [recent.id, pending.id]
    await _withdraw(first, author, pending.id)


async def test_only_its_author_withdraws_a_waiting_submission(make_user, _storage) -> None:
    owner = await make_user()
    ann = await make_user()
    bob = await make_user()
    team_id = await _team(owner, ann, bob)
    submitted = await _submit(
        team_id, ann, await _skill(_name(), origin=SkillOrigin.CUSTOM, user=ann)
    )

    with pytest.raises(TeamPermissionError):
        await _withdraw(team_id, owner, submitted.id)
    with pytest.raises(TeamSkillSubmissionNotFoundError):
        await _withdraw(team_id, bob, submitted.id)

    background = await _withdraw(team_id, ann, submitted.id)
    await background()
    assert len(_storage) == 1


async def test_a_name_resolves_to_ones_own_then_a_teams_then_the_platforms(
    make_user, official
) -> None:
    owner = await make_user()
    ann = await make_user()
    team_id = await _team(owner, ann)
    name = _name()
    platform = await official(name)
    assert await _picked(ann, name) == [platform.id]

    await _submit(team_id, owner, await _skill(name, origin=SkillOrigin.CUSTOM, user=owner))
    async with AsyncSessionLocal() as db:
        team_skill = await db.scalar(select(Skill).where(Skill.team_id == team_id))
        (snapshot,) = await filter_invokable_skills(db, ann.id, [name])
        assert snapshot == {
            "id": team_skill.id,
            "name": name,
            "bundle_key": team_skill.bundle_key,
            "description": team_skill.description,
        }

    own = await _skill(name, origin=SkillOrigin.CUSTOM, user=ann)
    assert await _picked(ann, name) == [own.id]


async def test_a_member_who_leaves_loses_the_teams_skills(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    team_id = await _team(owner, ann)
    name = _name()
    await _submit(team_id, owner, await _skill(name, origin=SkillOrigin.CUSTOM, user=owner))
    assert name in await _listed(ann)

    async with AsyncSessionLocal() as db:
        await team_endpoint.remove_team_member.__wrapped__(
            request=None, team_id=team_id, user_id=ann.id, db=db, current_user=ann
        )

    assert name not in await _listed(ann)
    assert await _picked(ann, name) == []
