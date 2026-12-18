"""Teams without a database: the request schemas, the role ranks, the
one-owner rule and which role each endpoint asks for.

What only Postgres can show — matching addresses to accounts, the counts —
is ``test_team_database.py``.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.api.public import team as endpoint, team_skills
from app.errors import (
    TeamCreationNotAllowedError,
    TeamInvitationLimitError,
    TeamLastOwnerError,
    TeamNotFoundError,
    TeamPermissionError,
    TeamTransferLimitError,
)
from app.models.team import Team
from app.models.team_invitation import TeamInvitation
from app.models.team_member import TeamMember, TeamRole
from app.schemas.team import (
    TeamCreate,
    TeamInvitationCreate,
    TeamMemberCheck,
    TeamMemberResponse,
    TeamMembersAdd,
    TeamMemberUpdate,
    TeamUpdate,
)
from app.services.team import access, members
from tests.compiled_sql import compiled_sql


class TestSchemas:
    def test_retiring_a_skill_requires_its_full_version(self) -> None:
        api = FastAPI()
        api.include_router(team_skills.router)
        route = api.openapi()["paths"]["/teams/{team_id}/skills/{skill_id}"]["delete"]
        version = next(p for p in route["parameters"] if p["name"] == "version")
        assert version["in"] == "query" and version["required"]
        assert version["schema"]["minLength"] == version["schema"]["maxLength"] == 64

    def test_a_name_is_trimmed(self) -> None:
        assert TeamCreate(name="  Policy  ").name == "Policy"

    @pytest.mark.parametrize("name", ["", "   ", "​​", "a\x00b"])
    def test_a_name_that_shows_nothing_is_refused(self, name: str) -> None:
        with pytest.raises(ValidationError):
            TeamUpdate(name=name)

    @pytest.mark.parametrize("schema", [TeamCreate, TeamUpdate])
    def test_names_allow_255_characters(self, schema) -> None:
        assert schema(name="團" * 255).name == "團" * 255
        with pytest.raises(ValidationError):
            schema(name="團" * 256)

    def test_new_links_only_offer_membership(self) -> None:
        assert TeamInvitationCreate().role is TeamRole.MEMBER
        assert TeamInvitationCreate(role="MEMBER").role is TeamRole.MEMBER
        for role in ("ADMIN", "OWNER"):
            with pytest.raises(ValidationError):
                TeamInvitationCreate(role=role)

    def test_addresses_are_lower_cased_and_deduplicated_in_order(self) -> None:
        body = TeamMembersAdd(emails=["Bo@Example.com", "al@example.com", "bo@example.com"])
        assert body.emails == ["bo@example.com", "al@example.com"]

    @pytest.mark.parametrize(
        "emails", [[], ["not-an-address"], [f"u{n}@example.com" for n in range(51)]]
    )
    def test_an_empty_bad_or_oversized_list_is_refused(self, emails: list[str]) -> None:
        with pytest.raises(ValidationError):
            TeamMemberCheck(emails=emails)

    def test_new_members_join_as_members_or_admins_never_owners(self) -> None:
        emails = ["a@example.com"]
        assert TeamMembersAdd(emails=emails).role is TeamRole.MEMBER
        assert TeamMembersAdd(emails=emails, role="ADMIN").role is TeamRole.ADMIN
        with pytest.raises(ValidationError):
            TeamMembersAdd(emails=emails, role="OWNER")

    def test_only_a_single_address_can_join_as_an_admin(self) -> None:
        with pytest.raises(ValidationError):
            TeamMembersAdd(emails=["al@example.com", "bo@example.com"], role="ADMIN")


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


class TestOwnership:
    def test_the_owner_cannot_step_down(self) -> None:
        member = TeamMember(team_id=uuid.uuid4(), user_id=7, role=TeamRole.OWNER)
        with pytest.raises(TeamLastOwnerError):
            members.set_role(member, TeamRole.MEMBER)
        assert member.role is TeamRole.OWNER

    async def test_nor_leave(self) -> None:
        member = TeamMember(team_id=uuid.uuid4(), user_id=7, role=TeamRole.OWNER)
        db = MagicMock(delete=AsyncMock())
        with pytest.raises(TeamLastOwnerError):
            await members.remove(db, member)
        db.delete.assert_not_awaited()

    async def test_transferring_to_self_changes_nothing(self) -> None:
        member = TeamMember(team_id=uuid.uuid4(), user_id=7, role=TeamRole.OWNER)
        db = MagicMock(flush=AsyncMock(), execute=AsyncMock())
        await members.transfer_ownership(db, member, member)
        db.flush.assert_not_awaited()
        db.execute.assert_not_awaited()
        assert member.role is TeamRole.OWNER

    async def test_transfer_makes_them_the_only_owner_and_the_previous_an_admin(self) -> None:
        team_id = uuid.uuid4()
        current = TeamMember(team_id=team_id, user_id=1, role=TeamRole.OWNER)
        member = TeamMember(team_id=team_id, user_id=7, role=TeamRole.ADMIN)

        async def _flush() -> None:
            # The one-owner index is checked per row, so the previous owner
            # is already an admin before this member becomes one.
            assert current.role is TeamRole.ADMIN
            assert member.role is TeamRole.ADMIN

        db = MagicMock(flush=AsyncMock(side_effect=_flush), execute=AsyncMock())
        await members.transfer_ownership(db, current, member)
        assert (member.role, current.role) == (TeamRole.OWNER, TeamRole.ADMIN)
        db.execute.assert_awaited_once()

    async def test_an_admin_may_leave(self) -> None:
        member = TeamMember(team_id=uuid.uuid4(), user_id=7, role=TeamRole.ADMIN)
        db = MagicMock(delete=AsyncMock())
        await members.remove(db, member)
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

    async def test_transferring_ownership_checks_how_many_teams_the_new_owner_has(
        self, monkeypatch
    ) -> None:
        team_id = uuid.uuid4()
        team = Team(id=team_id, name="t", created_by=1)
        caller = TeamMember(team_id=team_id, user_id=7, role=TeamRole.OWNER)
        member = TeamMember(team_id=team_id, user_id=9, role=TeamRole.ADMIN)
        monkeypatch.setattr(
            endpoint.team_access, "require_team", AsyncMock(return_value=(team, caller))
        )
        monkeypatch.setattr(
            endpoint.team_members,
            "require_member",
            AsyncMock(return_value=(member, SimpleNamespace(id=9))),
        )
        owned_count = AsyncMock(return_value=endpoint._MAX_TEAMS_PER_USER)
        transfer = AsyncMock()
        monkeypatch.setattr(endpoint, "_owned_team_count", owned_count)
        monkeypatch.setattr(endpoint.team_members, "transfer_ownership", transfer)

        with pytest.raises(TeamTransferLimitError) as raised:
            await endpoint.update_team_member.__wrapped__(
                request=None,
                team_id=team_id,
                user_id=9,
                body=TeamMemberUpdate(role=TeamRole.OWNER),
                db=MagicMock(),
                current_user=SimpleNamespace(id=7),
            )

        assert owned_count.await_args.args[1] == 9
        assert raised.value.details == {"limit": endpoint._MAX_TEAMS_PER_USER}
        transfer.assert_not_awaited()

    async def test_transfer_response_hides_new_owners_address_from_former_owner(
        self, monkeypatch
    ) -> None:
        team_id = uuid.uuid4()
        team = Team(id=team_id, name="t", created_by=1)
        caller = TeamMember(team_id=team_id, user_id=7, role=TeamRole.OWNER)
        member = TeamMember(
            team_id=team_id,
            user_id=9,
            role=TeamRole.ADMIN,
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        target_user = SimpleNamespace(
            id=9, name="Nine", email="nine@example.com", avatar_revision=0
        )
        monkeypatch.setattr(
            endpoint.team_access, "require_team", AsyncMock(return_value=(team, caller))
        )
        monkeypatch.setattr(
            endpoint.team_members,
            "require_member",
            AsyncMock(return_value=(member, target_user)),
        )
        monkeypatch.setattr(endpoint, "_owned_team_count", AsyncMock(return_value=0))
        db = MagicMock(flush=AsyncMock(), execute=AsyncMock(), commit=AsyncMock())

        response = await endpoint.update_team_member.__wrapped__(
            request=None,
            team_id=team_id,
            user_id=9,
            body=TeamMemberUpdate(role=TeamRole.OWNER),
            db=db,
            current_user=SimpleNamespace(id=7),
        )

        assert (response.role, response.email, caller.role) == (
            TeamRole.OWNER,
            None,
            TeamRole.ADMIN,
        )

    async def test_any_other_role_does_not_count_owned_teams(self, monkeypatch) -> None:
        team_id = uuid.uuid4()
        team = Team(id=team_id, name="t", created_by=1)
        caller = TeamMember(team_id=team_id, user_id=7, role=TeamRole.OWNER)
        member = TeamMember(
            team_id=team_id,
            user_id=9,
            role=TeamRole.ADMIN,
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        target_user = SimpleNamespace(
            id=9, name="Nine", email="nine@example.com", avatar_revision=0
        )
        monkeypatch.setattr(
            endpoint.team_access, "require_team", AsyncMock(return_value=(team, caller))
        )
        monkeypatch.setattr(
            endpoint.team_members,
            "require_member",
            AsyncMock(return_value=(member, target_user)),
        )
        owned_count = AsyncMock()
        monkeypatch.setattr(endpoint, "_owned_team_count", owned_count)

        response = await endpoint.update_team_member.__wrapped__(
            request=None,
            team_id=team_id,
            user_id=9,
            body=TeamMemberUpdate(role=TeamRole.MEMBER),
            db=MagicMock(commit=AsyncMock()),
            current_user=SimpleNamespace(id=7),
        )

        owned_count.assert_not_awaited()
        assert (response.role, response.email) == (TeamRole.MEMBER, "nine@example.com")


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
