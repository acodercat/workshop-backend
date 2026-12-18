"""A team's skills against Postgres: submitting, reviewing, who may see and
pick a team skill, and which skill a shared name resolves to.

Visibility is a subquery over live memberships and the name rules are
partial unique indexes, which a fake cannot check, so these run against a
scratch database (``RUN_DB_TESTS=1``). Storage is stubbed.
"""

import secrets
import uuid
from collections.abc import AsyncIterator, Callable

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import select

from app.api.public import skill as skill_endpoint, team as team_endpoint, team_skills as endpoint
from app.database import AsyncSessionLocal
from app.errors import (
    SkillNotFoundError,
    TeamPermissionError,
    TeamSkillPendingError,
    TeamSkillSubmissionNotFoundError,
    TeamSkillSubmissionSettledError,
)
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.models.user import User
from app.schemas.skill import SkillUpdate
from app.schemas.team import TeamCreate, TeamMembersAdd, TeamSkillReject, TeamSkillSubmit
from app.services import file_storage
from app.services.session.enqueue import filter_invokable_skills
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


async def _submit(team_id, user: User, skill: Skill):
    async with AsyncSessionLocal() as db:
        return await endpoint.submit_team_skill.__wrapped__(
            request=None,
            team_id=team_id,
            body=TeamSkillSubmit(skill_id=skill.id),
            db=db,
            current_user=user,
        )


async def _approve(team_id, user: User, submission_id: int):
    async with AsyncSessionLocal() as db:
        return await endpoint.approve_team_skill_submission.__wrapped__(
            request=None, team_id=team_id, submission_id=submission_id, db=db, current_user=user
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
            request=None, team_id=team_id, skill_id=team_skill.id, db=db, current_user=owner
        )
    assert name not in await _listed(ann)

    second = await _submit(team_id, ann, await _skill(name, origin=SkillOrigin.CUSTOM, user=ann))
    await _approve(team_id, owner, second.id)
    again = (await _listed(ann))[name]
    assert first.id != second.id
    assert again.id == team_skill.id and not again.enabled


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
        team_skill = await db.scalar(select(Skill.id).where(Skill.team_id == team_id))
    assert await _picked(ann, name) == [team_skill]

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
