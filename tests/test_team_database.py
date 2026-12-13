"""Teams against Postgres: matching addresses to accounts, the listing's
counts, and the owner and size rules as the endpoints apply them.

The address match (``DISTINCT ON`` the lower-cased email, most recent
sign-in first) and the bulk insert are SQL a fake cannot check, so these run
against a scratch database (``RUN_DB_TESTS=1``).
"""

import secrets
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.api.public import team as endpoint
from app.database import AsyncSessionLocal
from app.errors import (
    TeamCreationNotAllowedError,
    TeamLastOwnerError,
    TeamMemberLimitError,
    TeamNotFoundError,
    TeamPermissionError,
)
from app.models.team_member import TeamMember, TeamRole
from app.models.user import User, UserStatus
from app.schemas.team import TeamCreate, TeamMembersAdd, TeamMemberUpdate
from app.services.team import members as team_members
from tests.conftest import requires_database

pytestmark = requires_database

_RUN = secrets.token_hex(4)


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[..., object]]:
    """Throwaway users; their teams and memberships cascade away with them."""
    made: list[int] = []

    async def make(email: str | None = None, **fields: object) -> User:
        async with AsyncSessionLocal() as db:
            name = f"team-{_RUN}-{secrets.token_hex(3)}"
            user = User(name=name, username=name, email=email, **fields)
            db.add(user)
            await db.commit()
            made.append(user.id)
            return user

    yield make
    async with AsyncSessionLocal() as db:
        for user_id in made:
            await db.delete(await db.get(User, user_id))
        await db.commit()


def _address(local: str) -> str:
    return f"{local}-{_RUN}@example.com"


async def _create(owner: User, name: str = "Policy", emails: list[str] | None = None):
    async with AsyncSessionLocal() as db:
        return await endpoint.create_team.__wrapped__(
            request=None,
            body=TeamCreate(name=name, member_emails=emails or []),
            db=db,
            current_user=owner,
        )


async def test_only_an_account_let_create_teams_may(make_user) -> None:
    owner = await make_user(_address("plain"))
    with pytest.raises(TeamCreationNotAllowedError):
        await _create(owner)


async def test_creating_adds_the_addresses_that_match_an_account(make_user) -> None:
    owner = await make_user(_address("owner"), can_create_teams=True)
    ann = await make_user(_address("Ann"))
    await make_user(_address("gone"), status=UserStatus.DISABLED)

    created = await _create(
        owner,
        emails=[_address("ann"), _address("owner"), _address("gone"), _address("nobody")],
    )

    assert [member.user_id for member in created.members.added] == [ann.id]
    assert created.members.already_members == [_address("owner")]
    # A disabled account is not one to add.
    assert created.members.not_found == [_address("gone"), _address("nobody")]
    assert created.team.member_count == 2
    assert created.team.role is TeamRole.OWNER


async def test_of_two_accounts_with_one_address_the_latest_sign_in_is_meant(make_user) -> None:
    owner = await make_user(_address("owner2"), can_create_teams=True)
    now = datetime.now(UTC)
    await make_user(_address("twin"), last_login_at=now - timedelta(days=30))
    recent = await make_user(_address("twin"), last_login_at=now)

    created = await _create(owner, emails=[_address("twin")])

    assert [member.user_id for member in created.members.added] == [recent.id]


async def test_the_listing_counts_members_and_leaves_deleted_teams_out(make_user) -> None:
    owner = await make_user(_address("owner3"), can_create_teams=True)
    await make_user(_address("bo"))
    kept = await _create(owner, name="Kept", emails=[_address("bo")])
    dropped = await _create(owner, name="Dropped")
    async with AsyncSessionLocal() as db:
        await endpoint.delete_team.__wrapped__(
            request=None, team_id=dropped.team.id, db=db, current_user=owner
        )

    async with AsyncSessionLocal() as db:
        teams = await endpoint.list_teams(db=db, current_user=owner)

    assert [(team.id, team.member_count) for team in teams] == [(kept.team.id, 2)]


async def test_members_see_only_their_own_address(make_user) -> None:
    owner = await make_user(_address("owner4"), can_create_teams=True)
    cy = await make_user(_address("cy"))
    created = await _create(owner, emails=[_address("cy")])

    async with AsyncSessionLocal() as db:
        seen = await endpoint.list_team_members(team_id=created.team.id, db=db, current_user=cy)

    assert {member.user_id: member.email for member in seen} == {
        owner.id: None,
        cy.id: _address("cy"),
    }


async def test_only_an_owner_adds_members(make_user) -> None:
    owner = await make_user(_address("owner5"), can_create_teams=True)
    di = await make_user(_address("di"))
    await make_user(_address("ed"))
    created = await _create(owner, emails=[_address("di")])

    with pytest.raises(TeamPermissionError):
        async with AsyncSessionLocal() as db:
            await endpoint.add_team_members.__wrapped__(
                request=None,
                team_id=created.team.id,
                body=TeamMembersAdd(emails=[_address("ed")]),
                db=db,
                current_user=di,
            )


async def test_past_the_cap_nobody_is_added(make_user, monkeypatch) -> None:
    owner = await make_user(_address("owner6"), can_create_teams=True)
    await make_user(_address("fay"))
    await make_user(_address("gus"))
    created = await _create(owner)
    monkeypatch.setattr(team_members, "MAX_MEMBERS_PER_TEAM", 2)

    with pytest.raises(TeamMemberLimitError):
        async with AsyncSessionLocal() as db:
            await endpoint.add_team_members.__wrapped__(
                request=None,
                team_id=created.team.id,
                body=TeamMembersAdd(emails=[_address("fay"), _address("gus")]),
                db=db,
                current_user=owner,
            )
    async with AsyncSessionLocal() as db:
        assert await team_members.count(db, created.team.id) == 1


async def test_the_last_owner_cannot_step_down_or_leave(make_user) -> None:
    owner = await make_user(_address("owner7"), can_create_teams=True)
    created = await _create(owner)

    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamLastOwnerError):
            await endpoint.update_team_member.__wrapped__(
                request=None,
                team_id=created.team.id,
                user_id=owner.id,
                body=TeamMemberUpdate(role=TeamRole.ADMIN),
                db=db,
                current_user=owner,
            )
    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamLastOwnerError):
            await endpoint.remove_team_member.__wrapped__(
                request=None, team_id=created.team.id, user_id=owner.id, db=db, current_user=owner
            )


async def test_a_member_may_leave_and_then_cannot_see_the_team(make_user) -> None:
    owner = await make_user(_address("owner8"), can_create_teams=True)
    hal = await make_user(_address("hal"))
    created = await _create(owner, emails=[_address("hal")])

    async with AsyncSessionLocal() as db:
        await endpoint.remove_team_member.__wrapped__(
            request=None, team_id=created.team.id, user_id=hal.id, db=db, current_user=hal
        )
    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamNotFoundError):
            await endpoint.get_team(team_id=created.team.id, db=db, current_user=hal)
        remaining = await db.scalars(
            select(TeamMember.user_id).where(TeamMember.team_id == created.team.id)
        )
        assert list(remaining) == [owner.id]


async def test_an_owner_promotes_a_member_who_may_then_be_the_one_to_leave(make_user) -> None:
    owner = await make_user(_address("owner9"), can_create_teams=True)
    ivy = await make_user(_address("ivy"))
    created = await _create(owner, emails=[_address("ivy")])

    async with AsyncSessionLocal() as db:
        promoted = await endpoint.update_team_member.__wrapped__(
            request=None,
            team_id=created.team.id,
            user_id=ivy.id,
            body=TeamMemberUpdate(role=TeamRole.OWNER),
            db=db,
            current_user=owner,
        )
    assert promoted.role is TeamRole.OWNER
    # With a second owner, the first may go.
    async with AsyncSessionLocal() as db:
        await endpoint.remove_team_member.__wrapped__(
            request=None, team_id=created.team.id, user_id=owner.id, db=db, current_user=owner
        )
