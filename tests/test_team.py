"""Teams without a database: the request schemas, the role ranks, the
last-owner rule and which role each endpoint asks for.

What only Postgres can show — matching addresses to accounts, the counts —
is ``test_team_database.py``.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.api.public import team as endpoint
from app.errors import (
    TeamCreationNotAllowedError,
    TeamLastOwnerError,
    TeamNotFoundError,
    TeamPermissionError,
)
from app.models.team import Team
from app.models.team_member import TeamMember, TeamRole
from app.schemas.team import (
    MEMBER_EMAILS_MAX,
    TeamCreate,
    TeamMemberResponse,
    TeamMembersAdd,
    TeamUpdate,
)
from app.services.team import access, members


class TestSchemas:
    def test_a_name_is_trimmed(self) -> None:
        assert TeamCreate(name="  Policy  ").name == "Policy"

    @pytest.mark.parametrize("name", ["", "   ", "​​", "a\x00b"])
    def test_a_name_that_shows_nothing_is_refused(self, name: str) -> None:
        with pytest.raises(ValidationError):
            TeamUpdate(name=name)

    def test_addresses_are_lower_cased_and_deduplicated_in_order(self) -> None:
        body = TeamMembersAdd(emails=["Bo@Example.com", "ann@example.com", "bo@example.com"])
        assert body.emails == ["bo@example.com", "ann@example.com"]

    def test_an_address_that_is_not_one_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            TeamMembersAdd(emails=["not-an-address"])

    def test_adding_needs_an_address_and_takes_at_most_the_cap(self) -> None:
        with pytest.raises(ValidationError):
            TeamMembersAdd(emails=[])
        with pytest.raises(ValidationError):
            TeamMembersAdd(emails=[f"u{i}@example.com" for i in range(MEMBER_EMAILS_MAX + 1)])

    def test_a_team_may_start_with_nobody_else(self) -> None:
        assert TeamCreate(name="Solo").member_emails == []


class TestRoles:
    @pytest.mark.parametrize(
        ("role", "needed", "allowed"),
        [
            (TeamRole.OWNER, TeamRole.ADMIN, True),
            (TeamRole.ADMIN, TeamRole.ADMIN, True),
            (TeamRole.ADMIN, TeamRole.OWNER, False),
            (TeamRole.MEMBER, TeamRole.MEMBER, True),
            (TeamRole.MEMBER, TeamRole.ADMIN, False),
        ],
    )
    def test_each_role_includes_the_ones_below(
        self, role: TeamRole, needed: TeamRole, allowed: bool
    ) -> None:
        assert role.allows(needed) is allowed


def _owners(count: int) -> MagicMock:
    return MagicMock(scalar=AsyncMock(return_value=count), delete=AsyncMock())


class TestLastOwner:
    async def test_the_last_owner_cannot_step_down(self) -> None:
        member = TeamMember(team_id=uuid.uuid4(), user_id=7, role=TeamRole.OWNER)
        with pytest.raises(TeamLastOwnerError):
            await members.set_role(_owners(1), member, TeamRole.MEMBER)
        assert member.role is TeamRole.OWNER

    async def test_nor_leave(self) -> None:
        member = TeamMember(team_id=uuid.uuid4(), user_id=7, role=TeamRole.OWNER)
        db = _owners(1)
        with pytest.raises(TeamLastOwnerError):
            await members.remove(db, member)
        db.delete.assert_not_awaited()

    async def test_another_owner_lets_them(self) -> None:
        member = TeamMember(team_id=uuid.uuid4(), user_id=7, role=TeamRole.OWNER)
        await members.set_role(_owners(2), member, TeamRole.ADMIN)
        assert member.role is TeamRole.ADMIN

    async def test_an_admin_is_not_counted(self) -> None:
        member = TeamMember(team_id=uuid.uuid4(), user_id=7, role=TeamRole.ADMIN)
        db = _owners(0)
        await members.remove(db, member)
        db.scalar.assert_not_awaited()
        db.delete.assert_awaited_once_with(member)


class TestAccess:
    @staticmethod
    def _db(row: tuple[Team, TeamMember] | None) -> MagicMock:
        result = MagicMock(one_or_none=MagicMock(return_value=row))
        return MagicMock(execute=AsyncMock(return_value=result))

    async def test_a_team_the_caller_is_not_in_is_not_found(self) -> None:
        with pytest.raises(TeamNotFoundError):
            await access.require_team(self._db(None), user_id=7, team_id=uuid.uuid4())

    async def test_a_member_below_the_role_is_refused(self) -> None:
        team = Team(id=uuid.uuid4(), name="t", created_by=1)
        member = TeamMember(team_id=team.id, user_id=7, role=TeamRole.MEMBER)
        with pytest.raises(TeamPermissionError):
            await access.require_team(
                self._db((team, member)), user_id=7, team_id=team.id, role=TeamRole.ADMIN
            )


class TestEndpoints:
    async def test_creating_needs_the_operators_switch(self) -> None:
        db = MagicMock()
        with pytest.raises(TeamCreationNotAllowedError):
            await endpoint.create_team.__wrapped__(
                request=None,
                body=TeamCreate(name="t"),
                db=db,
                current_user=SimpleNamespace(id=7, can_create_teams=False),
            )
        db.add.assert_not_called()

    @pytest.mark.parametrize(("user_id", "role"), [(7, TeamRole.MEMBER), (9, TeamRole.OWNER)])
    async def test_leaving_needs_membership_and_removing_someone_needs_an_owner(
        self, monkeypatch, user_id: int, role: TeamRole
    ) -> None:
        require = AsyncMock(side_effect=TeamNotFoundError("stop here"))
        monkeypatch.setattr(endpoint.team_access, "require_team", require)
        with pytest.raises(TeamNotFoundError):
            await endpoint.remove_team_member.__wrapped__(
                request=None,
                team_id=uuid.uuid4(),
                user_id=user_id,
                db=MagicMock(),
                current_user=SimpleNamespace(id=7),
            )
        assert require.await_args.kwargs["role"] is role
        assert require.await_args.kwargs["for_update"] is True

    async def test_only_owners_see_every_address(self, monkeypatch) -> None:
        team = Team(id=uuid.uuid4(), name="t", created_by=1)
        listed = [
            TeamMemberResponse(
                user_id=user_id,
                name=str(user_id),
                email=f"{user_id}@example.com",
                avatar_revision=0,
                role=TeamRole.MEMBER,
                joined_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
            for user_id in (1, 7)
        ]
        monkeypatch.setattr(endpoint.team_members, "list_members", AsyncMock(return_value=listed))
        for role, expected in (
            (TeamRole.OWNER, {1: "1@example.com", 7: "7@example.com"}),
            (TeamRole.ADMIN, {1: None, 7: "7@example.com"}),
        ):
            caller = TeamMember(team_id=team.id, user_id=7, role=role)
            monkeypatch.setattr(
                endpoint.team_access, "require_team", AsyncMock(return_value=(team, caller))
            )
            seen = await endpoint.list_team_members(
                team_id=team.id, db=MagicMock(), current_user=SimpleNamespace(id=7)
            )
            assert {member.user_id: member.email for member in seen} == expected
