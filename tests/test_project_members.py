"""A project's members and invitations: :mod:`app.services.project.members`
and the endpoints over it."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.public import project_members as endpoint
from app.errors import (
    ProjectInvitationInvalidError,
    ProjectInvitationLimitError,
    ProjectInvitationNotFoundError,
    ProjectLastOwnerError,
    ProjectMemberLimitError,
)
from app.models.project_activity import ProjectActivity, ProjectActivityAction
from app.models.project_invitation import ProjectInvitation
from app.models.project_member import ProjectMember, ProjectRole
from app.schemas.project import InvitationStatus, ProjectMemberResponse
from app.services.project import members
from tests.compiled_sql import compiled_sql
from tests.project_fakes import project_row

_NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _owner_count(count: int) -> MagicMock:
    return MagicMock(scalar=AsyncMock(return_value=count), delete=AsyncMock())


class TestLastOwner:
    async def test_the_last_owner_cannot_step_down(self) -> None:
        member = ProjectMember(project_id=uuid.uuid4(), user_id=7, role=ProjectRole.OWNER)
        with pytest.raises(ProjectLastOwnerError):
            await members.set_role(_owner_count(1), member, ProjectRole.EDITOR)
        assert member.role is ProjectRole.OWNER

    async def test_nor_leave(self) -> None:
        member = ProjectMember(project_id=uuid.uuid4(), user_id=7, role=ProjectRole.OWNER)
        db = _owner_count(1)
        with pytest.raises(ProjectLastOwnerError):
            await members.remove(db, member)
        db.delete.assert_not_awaited()

    async def test_another_owner_lets_them(self) -> None:
        member = ProjectMember(project_id=uuid.uuid4(), user_id=7, role=ProjectRole.OWNER)
        db = _owner_count(2)
        db.execute = AsyncMock()
        await members.set_role(db, member, ProjectRole.EDITOR)
        assert member.role is ProjectRole.EDITOR

    async def test_an_editor_is_not_counted(self) -> None:
        member = ProjectMember(project_id=uuid.uuid4(), user_id=7, role=ProjectRole.EDITOR)
        db = _owner_count(0)
        await members.remove(db, member)
        db.scalar.assert_not_awaited()
        db.delete.assert_awaited_once_with(member)


def _invitation(**fields) -> ProjectInvitation:
    defaults = {
        "id": uuid.uuid4(),
        "project_id": uuid.uuid4(),
        "token_hash": "h",
        "role": ProjectRole.EDITOR,
        "expires_at": _NOW + timedelta(hours=1),
        "use_count": 0,
        "revoked_at": None,
        "created_at": _NOW,
    }
    return ProjectInvitation(**(defaults | fields))


class TestInvitationStatus:
    @pytest.mark.parametrize(
        ("fields", "status"),
        [
            ({}, InvitationStatus.ACTIVE),
            # Used already: still open to the next person.
            ({"use_count": 3}, InvitationStatus.ACTIVE),
            ({"revoked_at": _NOW}, InvitationStatus.REVOKED),
            ({"expires_at": _NOW}, InvitationStatus.EXPIRED),
            # Revoked before it expired: what happened to it, not the clock.
            ({"revoked_at": _NOW, "expires_at": _NOW}, InvitationStatus.REVOKED),
        ],
    )
    def test_derived_from_the_row(self, fields: dict, status: InvitationStatus) -> None:
        assert members.invitation_status(_invitation(**fields), _NOW) is status


class TestCreateInvitation:
    async def test_only_the_tokens_hash_is_stored(self) -> None:
        added: list[ProjectInvitation] = []
        db = MagicMock(
            scalar=AsyncMock(return_value=0),
            add=added.append,
            flush=AsyncMock(),
            refresh=AsyncMock(),
        )

        invitation, token = await members.create_invitation(
            db, project_id=uuid.uuid4(), role=ProjectRole.VIEWER, created_by=7
        )

        assert added == [invitation]
        assert token not in invitation.token_hash
        assert invitation.token_hash == members._token_hash(token)
        assert invitation.expires_at - datetime.now(UTC) > timedelta(hours=71)
        sql = compiled_sql(db.scalar.await_args.args[0])
        assert "project_invitation.revoked_at IS NULL" in sql
        assert "project_invitation.expires_at >" in sql

    async def test_creating_at_the_active_cap_is_refused(self) -> None:
        db = MagicMock(
            scalar=AsyncMock(return_value=members.MAX_ACTIVE_INVITATIONS_PER_PROJECT),
            add=MagicMock(),
            flush=AsyncMock(),
        )

        with pytest.raises(ProjectInvitationLimitError) as exc:
            await members.create_invitation(
                db, project_id=uuid.uuid4(), role=ProjectRole.EDITOR, created_by=7
            )

        assert exc.value.details == {"limit": members.MAX_ACTIVE_INVITATIONS_PER_PROJECT}
        db.add.assert_not_called()

    async def test_listing_puts_active_links_ahead_of_closed_ones(self) -> None:
        db = MagicMock(scalars=AsyncMock(return_value=[]))

        await members.list_invitations(db, uuid.uuid4())

        sql = compiled_sql(db.scalars.await_args.args[0])
        assert (
            "ORDER BY (project_invitation.revoked_at IS NULL AND project_invitation.expires_at >"
            in sql
        )
        assert "project_invitation.created_at DESC" in sql


def _active(**fields) -> ProjectInvitation:
    return _invitation(expires_at=datetime.now(UTC) + timedelta(hours=1), **fields)


class TestAccept:
    @staticmethod
    def _db(
        invitation: ProjectInvitation | None,
        *,
        member_since: ProjectRole | None = None,
        members: int = 3,
    ):
        """``member_since``: the caller is a member already, in this role.
        ``members``: how many the project holds."""
        project = project_row()
        row = None if invitation is None else (invitation, project)
        db = MagicMock(
            execute=AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=row))),
            scalar=AsyncMock(side_effect=[member_since, members]),
            add=MagicMock(),
            flush=AsyncMock(),
        )
        return db, project

    async def test_joins_as_the_invitations_role_and_is_counted(self) -> None:
        invitation = _active(use_count=2)
        db, project = self._db(invitation)

        project_id, role, joined = await members.accept(db, token="t", user_id=9)

        assert (project_id, role, joined) == (project.id, ProjectRole.EDITOR, True)
        # Joins wait on the project row, so the size check holds, and on the
        # invitation, so its count and a revoke are read fresh.
        assert "FOR UPDATE OF project, project_invitation" in compiled_sql(
            db.execute.await_args.args[0]
        )
        member = db.add.call_args.args[0]
        assert (member.project_id, member.user_id, member.role) == (
            project.id,
            9,
            ProjectRole.EDITOR,
        )
        # Counted, and still open to the next person.
        assert invitation.use_count == 3
        assert invitation.revoked_at is None

    async def test_a_full_project_is_refused(self) -> None:
        invitation = _active()
        db, _ = self._db(invitation, members=members.MAX_MEMBERS_PER_PROJECT)

        with pytest.raises(ProjectMemberLimitError):
            await members.accept(db, token="t", user_id=9)
        db.add.assert_not_called()
        assert invitation.use_count == 0

    @pytest.mark.parametrize(
        "fields",
        [
            {"revoked_at": _NOW},
            {"expires_at": datetime(2020, 1, 1, tzinfo=UTC)},
        ],
    )
    @pytest.mark.parametrize("member_since", [None, ProjectRole.VIEWER])
    async def test_a_closed_link_is_refused_to_anyone(
        self, fields: dict, member_since: ProjectRole | None
    ) -> None:
        # A member too: what the link is does not depend on who opens it.
        db, _ = self._db(_invitation(**fields), member_since=member_since)
        with pytest.raises(ProjectInvitationInvalidError):
            await members.accept(db, token="t", user_id=9)
        db.scalar.assert_not_awaited()

    async def test_an_unknown_token_is_refused(self) -> None:
        db, _ = self._db(None)
        with pytest.raises(ProjectInvitationInvalidError):
            await members.accept(db, token="t", user_id=9)

    async def test_a_member_keeps_their_role_and_is_not_counted(self) -> None:
        # Even in a full project: they take no new place.
        invitation = _active()
        db, project = self._db(
            invitation,
            member_since=ProjectRole.OWNER,
            members=members.MAX_MEMBERS_PER_PROJECT,
        )

        assert await members.accept(db, token="t", user_id=9) == (
            project.id,
            ProjectRole.OWNER,
            False,
        )
        db.add.assert_not_called()
        assert invitation.use_count == 0


class TestPreview:
    @staticmethod
    def _db(invitation: ProjectInvitation | None, *, member: bool):
        project = project_row()
        row = None if invitation is None else (invitation, project)
        inviter = SimpleNamespace(name="Ann")
        membership = ProjectMember() if member else None
        db = MagicMock(
            execute=AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=row))),
            get=AsyncMock(side_effect=[inviter, membership]),
        )
        return db, project

    @pytest.mark.parametrize("member", [False, True])
    async def test_shows_what_the_link_offers(self, member: bool) -> None:
        invitation = _active(created_by=7, role=ProjectRole.VIEWER)
        db, project = self._db(invitation, member=member)

        preview = await members.preview_invitation(db, token="t", user_id=9)

        assert (preview.project_id, preview.project_name) == (project.id, project.name)
        assert (preview.role, preview.inviter_name, preview.member) == (
            ProjectRole.VIEWER,
            "Ann",
            member,
        )
        # Looking changes nothing.
        assert invitation.use_count == 0

    async def test_a_closed_link_is_refused(self) -> None:
        db, _ = self._db(_invitation(revoked_at=_NOW), member=False)
        with pytest.raises(ProjectInvitationInvalidError):
            await members.preview_invitation(db, token="t", user_id=9)


class TestOwnerLinks:
    """An owner who stops being one takes back the links they handed out."""

    @staticmethod
    def _db(owners: int) -> MagicMock:
        return MagicMock(
            scalar=AsyncMock(return_value=owners), execute=AsyncMock(), delete=AsyncMock()
        )

    @staticmethod
    def _revoked(db: MagicMock) -> str:
        (call,) = db.execute.await_args_list
        return compiled_sql(call.args[0])

    async def test_stepping_down(self) -> None:
        member = ProjectMember(project_id=uuid.uuid4(), user_id=7, role=ProjectRole.OWNER)
        db = self._db(2)

        await members.set_role(db, member, ProjectRole.VIEWER)

        sql = self._revoked(db)
        assert "UPDATE project_invitation SET revoked_at=now()" in sql
        assert "project_invitation.created_by = 7" in sql
        # Used or not: a used link is still open to the next person.
        assert "project_invitation.revoked_at IS NULL" in sql

    async def test_leaving_or_removed(self) -> None:
        member = ProjectMember(project_id=uuid.uuid4(), user_id=7, role=ProjectRole.OWNER)
        db = self._db(2)

        await members.remove(db, member)

        assert "project_invitation.created_by = 7" in self._revoked(db)

    async def test_not_for_an_editor(self) -> None:
        member = ProjectMember(project_id=uuid.uuid4(), user_id=7, role=ProjectRole.EDITOR)
        db = self._db(2)

        await members.set_role(db, member, ProjectRole.VIEWER)
        await members.remove(db, member)

        db.execute.assert_not_awaited()


class TestRevoking:
    async def test_an_unknown_invitation_is_not_found(self, monkeypatch) -> None:
        monkeypatch.setattr(
            endpoint.project_access,
            "require_project",
            AsyncMock(return_value=(project_row(), SimpleNamespace())),
        )
        monkeypatch.setattr(
            endpoint.project_members, "get_invitation", AsyncMock(return_value=None)
        )

        with pytest.raises(ProjectInvitationNotFoundError):
            await endpoint.revoke_project_invitation.__wrapped__(
                request=None,
                project_id=uuid.uuid4(),
                invitation_id=uuid.uuid4(),
                db=MagicMock(),
                current_user=SimpleNamespace(id=7),
            )


class TestLeaving:
    async def test_a_member_leaving_is_recorded_as_leaving(self, monkeypatch) -> None:
        project = project_row()
        member = ProjectMember(project_id=project.id, user_id=9, role=ProjectRole.VIEWER)
        require = AsyncMock(return_value=(project, member))
        monkeypatch.setattr(endpoint.project_access, "require_project", require)
        monkeypatch.setattr(
            endpoint.project_members,
            "get_member",
            AsyncMock(return_value=(member, SimpleNamespace(name="Bo"))),
        )
        monkeypatch.setattr(endpoint.project_members, "remove", AsyncMock())
        added: list[object] = []

        await endpoint.remove_project_member.__wrapped__(
            request=None,
            project_id=project.id,
            user_id=9,
            db=MagicMock(add=added.append, commit=AsyncMock()),
            current_user=SimpleNamespace(id=9, name="Bo"),
        )

        # Any member may leave; removing someone else needs an owner.
        assert require.await_args.kwargs["role"] is ProjectRole.VIEWER
        (activity,) = [row for row in added if isinstance(row, ProjectActivity)]
        assert activity.action is ProjectActivityAction.MEMBER_LEFT

    async def test_removing_someone_else_needs_an_owner(self, monkeypatch) -> None:
        require = AsyncMock(side_effect=endpoint.ProjectMemberNotFoundError("stop"))
        monkeypatch.setattr(endpoint.project_access, "require_project", require)

        with pytest.raises(endpoint.ProjectMemberNotFoundError):
            await endpoint.remove_project_member.__wrapped__(
                request=None,
                project_id=uuid.uuid4(),
                user_id=9,
                db=MagicMock(),
                current_user=SimpleNamespace(id=7, name="Ann"),
            )
        assert require.await_args.kwargs["role"] is ProjectRole.OWNER


class TestListing:
    @staticmethod
    async def _list(monkeypatch, role: ProjectRole) -> list:
        project = project_row()
        caller = ProjectMember(project_id=project.id, user_id=1, role=role)
        monkeypatch.setattr(
            endpoint.project_access, "require_project", AsyncMock(return_value=(project, caller))
        )
        listed = [
            ProjectMemberResponse(
                user_id=user_id,
                name=name,
                email=f"{name}@example.com",
                avatar_revision=0,
                role=ProjectRole.EDITOR,
                joined_at=datetime.now(UTC),
            )
            for user_id, name in ((1, "me"), (2, "bo"))
        ]
        monkeypatch.setattr(
            endpoint.project_members, "list_members", AsyncMock(return_value=listed)
        )
        return await endpoint.list_project_members(
            project_id=project.id, db=MagicMock(), current_user=SimpleNamespace(id=1)
        )

    async def test_an_owner_sees_every_email(self, monkeypatch) -> None:
        members = await self._list(monkeypatch, ProjectRole.OWNER)
        assert [member.email for member in members] == ["me@example.com", "bo@example.com"]

    async def test_anyone_else_sees_only_their_own(self, monkeypatch) -> None:
        members = await self._list(monkeypatch, ProjectRole.VIEWER)
        assert [member.email for member in members] == ["me@example.com", None]
