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
    TeamInvitationLimitError,
    TeamLastOwnerError,
    TeamNotFoundError,
    TeamPermissionError,
)
from app.models.team import Team
from app.models.team_invitation import TeamInvitation
from app.models.team_member import TeamMember, TeamRole
from app.schemas.team import (
    TeamCreate,
    TeamMemberAdd,
    TeamMemberResponse,
    TeamUpdate,
)
from app.services.team import access, members
from tests.compiled_sql import compiled_sql


class TestSchemas:
    def test_a_name_is_trimmed(self) -> None:
        assert TeamCreate(name="  Policy  ").name == "Policy"

    @pytest.mark.parametrize("name", ["", "   ", "​​", "a\x00b"])
    def test_a_name_that_shows_nothing_is_refused(self, name: str) -> None:
        with pytest.raises(ValidationError):
            TeamUpdate(name=name)

    def test_an_address_is_lower_cased(self) -> None:
        assert TeamMemberAdd(email="Bo@Example.com").email == "bo@example.com"

    def test_an_address_that_is_not_one_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            TeamMemberAdd(email="not-an-address")

    def test_new_members_join_as_members_or_admins_never_owners(self) -> None:
        assert TeamMemberAdd(email="a@example.com").role is TeamRole.MEMBER
        assert TeamMemberAdd(email="a@example.com", role="ADMIN").role is TeamRole.ADMIN
        with pytest.raises(ValidationError):
            TeamMemberAdd(email="a@example.com", role="OWNER")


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
    return MagicMock(scalar=AsyncMock(return_value=count), delete=AsyncMock(), execute=AsyncMock())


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
        db = _owners(2)
        await members.set_role(db, member, TeamRole.ADMIN)
        assert member.role is TeamRole.ADMIN
        # No longer an owner, they may no longer add people: their links go.
        db.execute.assert_awaited_once()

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


class TestInvitations:
    async def test_creating_below_the_cap_stores_only_the_tokens_hash(self) -> None:
        added: list[TeamInvitation] = []

        async def _refresh(inv: TeamInvitation) -> None:
            inv.id = uuid.uuid4()
            inv.created_at = datetime.now(UTC)
            inv.use_count = 0

        db = MagicMock(
            scalar=AsyncMock(return_value=members.MAX_ACTIVE_INVITATIONS_PER_TEAM - 1),
            add=added.append,
            flush=AsyncMock(),
            refresh=AsyncMock(side_effect=_refresh),
        )

        created = await members.create_invitation(
            db, team_id=uuid.uuid4(), role=TeamRole.MEMBER, created_by=7
        )

        assert len(added) == 1
        assert created.token not in added[0].token_hash
        assert added[0].token_hash == members._token_hash(created.token)
        sql = compiled_sql(db.scalar.await_args.args[0])
        assert "team_invitation.revoked_at IS NULL" in sql
        assert "team_invitation.expires_at >" in sql

    async def test_creating_at_the_active_cap_is_refused(self) -> None:
        db = MagicMock(
            scalar=AsyncMock(return_value=members.MAX_ACTIVE_INVITATIONS_PER_TEAM),
            add=MagicMock(),
            flush=AsyncMock(),
        )

        with pytest.raises(TeamInvitationLimitError) as exc:
            await members.create_invitation(
                db, team_id=uuid.uuid4(), role=TeamRole.ADMIN, created_by=7
            )

        assert exc.value.details == {"limit": members.MAX_ACTIVE_INVITATIONS_PER_TEAM}
        db.add.assert_not_called()

    async def test_listing_puts_active_links_ahead_of_closed_ones(self) -> None:
        db = MagicMock(scalars=AsyncMock(return_value=[]))

        await members.list_invitations(db, uuid.uuid4())

        sql = compiled_sql(db.scalars.await_args.args[0])
        assert (
            "ORDER BY (team_invitation.revoked_at IS NULL AND team_invitation.expires_at >" in sql
        )
        assert "team_invitation.created_at DESC" in sql
