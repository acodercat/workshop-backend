"""Teams against Postgres: matching addresses to accounts, the listing's
counts, and the owner and size rules as the endpoints apply them.

Run only against a scratch database (``RUN_DB_TESTS=1``).
"""

import asyncio
import secrets
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.api.public import team as endpoint
from app.database import AsyncSessionLocal
from app.errors import (
    TeamArchivedError,
    TeamCreationConflictError,
    TeamInvitationInvalidError,
    TeamInvitationLimitError,
    TeamLastOwnerError,
    TeamLimitError,
    TeamMemberLimitError,
    TeamNotFoundError,
    TeamPermissionError,
)
from app.models.team import Team
from app.models.team_invitation import TeamInvitation
from app.models.team_member import TeamMember, TeamRole
from app.models.user import User, UserStatus
from app.schemas.team import (
    TeamArchive,
    TeamCreate,
    TeamInvitationCreate,
    TeamInvitationStatus,
    TeamInvitationToken,
    TeamMemberCheck,
    TeamMembersAdd,
    TeamMemberUpdate,
    TeamUpdate,
)
from app.services.team import members as team_members
from tests.conftest import requires_database

pytestmark = requires_database

_RUN = secrets.token_hex(4)


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[..., object]]:
    """Throwaway users; their teams and memberships cascade away with them."""
    made: list[int] = []

    async def make(email: str | None = None, **fields: object) -> User:
        # Every account here may start teams: the switch itself is tested in
        # test_team.py.
        fields.setdefault("can_create_teams", True)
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


async def _add(owner: User, team_id, *emails: str, role: TeamRole = TeamRole.MEMBER):
    async with AsyncSessionLocal() as db:
        return await endpoint.add_team_members.__wrapped__(
            request=None,
            team_id=team_id,
            body=TeamMembersAdd(emails=list(emails), role=role),
            db=db,
            current_user=owner,
        )


async def _create(owner: User, name: str = "Policy", emails: list[str] | None = None):
    """A team of ``owner``'s, with the accounts ``emails`` name added."""
    async with AsyncSessionLocal() as db:
        team = await endpoint.create_team.__wrapped__(
            request=None, body=TeamCreate(name=name), db=db, current_user=owner
        )
    if emails:
        await _add(owner, team.id, *emails)
    return team


async def test_a_new_team_holds_its_owner_alone(make_user) -> None:
    owner = await make_user(_address("owner"))

    created = await _create(owner)

    assert (created.role, created.member_count) == (TeamRole.OWNER, 1)


async def test_an_address_adds_its_active_account_once(make_user) -> None:
    owner = await make_user(_address("owner1"))
    ann = await make_user(_address("Ann"))
    await make_user(_address("gone"), status=UserStatus.DISABLED)
    created = await _create(owner)

    [added] = await _add(owner, created.id, _address("ann"))

    assert (added.user_id, added.role) == (ann.id, TeamRole.MEMBER)
    # Already in, a disabled account and no account are skipped, not errors.
    assert (
        await _add(owner, created.id, _address("ann"), _address("gone"), _address("nobody")) == []
    )


async def test_ambiguous_address_never_selects_the_last_login(make_user) -> None:
    owner = await make_user(_address("owner2"))
    now = datetime.now(UTC)
    await make_user(_address("twin"), last_login_at=now - timedelta(days=30))
    await make_user(_address("twin"), last_login_at=now)
    created = await _create(owner)

    [candidate] = await _check(owner, created.id, _address("twin"))
    assert candidate.ambiguous and not candidate.has_account and candidate.role is None
    assert await _add(owner, created.id, _address("twin")) == []
    unique = await make_user(_address("unique"))
    [added] = await _add(owner, created.id, _address("twin"), unique.email)
    assert added.user_id == unique.id


async def test_account_that_becomes_ambiguous_after_check_is_skipped(make_user):
    owner = await make_user(_address("check-owner"))
    address = _address("checked")
    await make_user(address)
    created = await _create(owner)
    [candidate] = await _check(owner, created.id, address)
    assert candidate.has_account and not candidate.ambiguous
    await make_user(address)
    assert await _add(owner, created.id, address, role=TeamRole.ADMIN) == []


async def test_create_matches_once_and_reports_skipped_addresses(make_user, monkeypatch):
    owner = await make_user(_address("starter"))
    member = await make_user(_address("once"))
    await make_user(_address("duplicate"))
    await make_user(_address("duplicate"))
    emails = [
        owner.email,
        member.email,
        member.email.upper(),
        _address("duplicate"),
        _address("none"),
    ]
    body = TeamCreate(name="團" * 255, emails=emails)
    async with AsyncSessionLocal() as db:
        team = await endpoint.create_team.__wrapped__(
            request=None, body=body, db=db, current_user=owner
        )
        assert team.member_count == 2
        assert team.unmatched_emails == [_address("none")]
        assert team.ambiguous_emails == [_address("duplicate")]
        assert [(m.user_id, m.role) for m in await team_members.list_members(db, team.id)] == [
            (owner.id, TeamRole.OWNER),
            (member.id, TeamRole.MEMBER),
        ]
        monkeypatch.setattr(team_members, "MAX_MEMBERS_PER_TEAM", 1)
        with pytest.raises(TeamMemberLimitError):
            await endpoint.create_team.__wrapped__(
                request=None, body=body, db=db, current_user=owner
            )
        assert [t.id for t in await endpoint.list_teams(db=db, current_user=owner)] == [team.id]


async def test_retried_creation_is_one_team_even_at_the_owner_limit(make_user, monkeypatch):
    owner = await make_user(_address("retry"))
    member = await make_user(_address("retry-member"))
    other = await make_user(_address("retry-other"))

    async def create(account, request_id, name="Same name", invited=member):
        async with AsyncSessionLocal() as db:
            return await endpoint.create_team.__wrapped__(
                request=None,
                db=db,
                current_user=account,
                body=TeamCreate(
                    name=name,
                    emails=[invited.email, _address("missing")],
                    request_id=request_id,
                ),
            )

    first, replay = await asyncio.gather(create(owner, "a"), create(owner, "a"))
    assert first == replay
    assert first.member_count == 2 and first.unmatched_emails == [_address("missing")]
    assert (await create(owner, "b")).id != first.id
    assert (await create(other, "a")).id != first.id
    monkeypatch.setattr(endpoint, "_MAX_TEAMS_PER_USER", 2)
    assert await create(owner, "a") == first
    with pytest.raises(TeamCreationConflictError):
        await create(owner, "a", name="Another name")
    with pytest.raises(TeamCreationConflictError):
        await create(owner, "a", invited=other)

    async with AsyncSessionLocal() as db:
        await endpoint.set_team_archive.__wrapped__(
            request=None,
            team_id=first.id,
            body=TeamArchive(archived=True),
            db=db,
            current_user=owner,
        )
    archived = await create(owner, "a")
    assert archived.archived and archived.id == first.id
    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamArchivedError):
            await endpoint.get_team(team_id=first.id, current_user=owner, db=db)


async def test_restore_and_create_compete_for_the_last_slot(make_user, monkeypatch):
    owner = await make_user(_address("limit"))
    team = await _create(owner)
    monkeypatch.setattr(endpoint, "_MAX_TEAMS_PER_USER", 1)

    async def archive(value):
        async with AsyncSessionLocal() as db:
            await endpoint.set_team_archive.__wrapped__(
                request=None,
                team_id=team.id,
                body=TeamArchive(archived=value),
                db=db,
                current_user=owner,
            )

    await archive(True)
    results = await asyncio.gather(archive(False), _create(owner), return_exceptions=True)
    assert sum(isinstance(result, TeamLimitError) for result in results) == 1
    assert sum(isinstance(result, Exception) for result in results) == 1
    async with AsyncSessionLocal() as db:
        assert len(await endpoint.list_teams(db=db, current_user=owner)) == 1


async def test_archiving_suspends_access_and_restoring_preserves_revocations(make_user):
    owner = await make_user(_address("archiver"))
    member = await make_user(_address("archived-member"))
    outsider = await make_user(_address("archived-outsider"))
    team = await _create(owner, emails=[member.email])
    live = await _invite(owner, team.id)
    revoked = await _invite(owner, team.id)
    async with AsyncSessionLocal() as db:
        await endpoint.revoke_team_invitation.__wrapped__(
            request=None,
            team_id=team.id,
            invitation_id=revoked.invitation.id,
            db=db,
            current_user=owner,
        )

    async def archive(user, value):
        async with AsyncSessionLocal() as db:
            await endpoint.set_team_archive.__wrapped__(
                request=None,
                team_id=team.id,
                body=TeamArchive(archived=value),
                db=db,
                current_user=user,
            )

    with pytest.raises(TeamPermissionError):
        await archive(member, True)
    async with AsyncSessionLocal() as db:
        # A request which has already seen this team must recheck its state under the lock.
        cached = await db.get(Team, team.id)
        assert cached.archived_at is None
        await archive(owner, True)
        with pytest.raises(TeamArchivedError):
            await endpoint.update_team.__wrapped__(
                request=None,
                team_id=team.id,
                body=TeamUpdate(name="Too late"),
                db=db,
                current_user=owner,
            )
    async with AsyncSessionLocal() as db:
        assert not await endpoint.list_teams(db=db, current_user=member)
        assert not await endpoint.list_teams(db=db, current_user=member, archived=True)
        assert [
            t.id for t in await endpoint.list_teams(db=db, current_user=owner, archived=True)
        ] == [team.id]
        for account in (owner, member):
            with pytest.raises(TeamArchivedError):
                await endpoint.get_team(team_id=team.id, db=db, current_user=account)
        with pytest.raises(TeamNotFoundError) as missing:
            await endpoint.get_team(team_id=team.id, db=db, current_user=outsider)
        assert missing.value.error_type == "team_not_found"
    with pytest.raises(TeamInvitationInvalidError):
        await _preview(member, live.token)
    await archive(owner, False)
    assert (await _preview(member, live.token)).member
    with pytest.raises(TeamInvitationInvalidError):
        await _preview(member, revoked.token)


async def test_an_owner_deletes_an_archived_team_without_restoring_it(make_user) -> None:
    owner = await make_user(_address("archive-deleter"))
    member = await make_user(_address("archive-onlooker"))
    team = await _create(owner, emails=[member.email])
    async with AsyncSessionLocal() as db:
        await endpoint.set_team_archive.__wrapped__(
            request=None,
            team_id=team.id,
            body=TeamArchive(archived=True),
            db=db,
            current_user=owner,
        )

    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamPermissionError):
            await endpoint.delete_team.__wrapped__(
                request=None, team_id=team.id, db=db, current_user=member
            )
    async with AsyncSessionLocal() as db:
        await endpoint.delete_team.__wrapped__(
            request=None, team_id=team.id, db=db, current_user=owner
        )

    async with AsyncSessionLocal() as db:
        assert not await endpoint.list_teams(db=db, current_user=owner, archived=True)


async def test_the_listing_counts_members_and_leaves_deleted_teams_out(make_user) -> None:
    owner = await make_user(_address("owner3"))
    await make_user(_address("bo"))
    kept = await _create(owner, name="Kept", emails=[_address("bo")])
    dropped = await _create(owner, name="Dropped")
    async with AsyncSessionLocal() as db:
        await endpoint.delete_team.__wrapped__(
            request=None, team_id=dropped.id, db=db, current_user=owner
        )

    async with AsyncSessionLocal() as db:
        teams = await endpoint.list_teams(db=db, current_user=owner)

    assert [(team.id, team.member_count) for team in teams] == [(kept.id, 2)]


async def test_listing_distinguishes_same_named_teams_by_current_owner(make_user) -> None:
    first = await make_user(_address("first-owner"))
    second = await make_user(_address("second-owner"))
    viewer = await make_user(_address("viewer"))
    one = await _create(first, emails=[viewer.email, second.email])
    two = await _create(first, emails=[viewer.email])

    async with AsyncSessionLocal() as db:
        await endpoint.update_team_member.__wrapped__(
            request=None,
            team_id=one.id,
            user_id=second.id,
            body=TeamMemberUpdate(role=TeamRole.OWNER),
            db=db,
            current_user=first,
        )
        teams = await endpoint.list_teams(db=db, current_user=viewer)

    assert [(team.id, team.owner_name, team.member_count) for team in teams] == [
        (one.id, second.name, 3),
        (two.id, first.name, 2),
    ]


async def test_members_see_only_their_own_address(make_user) -> None:
    owner = await make_user(_address("owner4"))
    cy = await make_user(_address("cy"))
    created = await _create(owner, emails=[_address("cy")])

    async with AsyncSessionLocal() as db:
        seen = await endpoint.list_team_members(team_id=created.id, db=db, current_user=cy)

    assert {member.user_id: member.email for member in seen} == {
        owner.id: None,
        cy.id: _address("cy"),
    }


async def test_only_an_owner_adds_members(make_user) -> None:
    owner = await make_user(_address("owner5"))
    di = await make_user(_address("di"))
    await make_user(_address("ed"))
    created = await _create(owner, emails=[_address("di")])

    with pytest.raises(TeamPermissionError):
        await _add(di, created.id, _address("ed"))


async def _check(caller: User, team_id, *emails: str):
    async with AsyncSessionLocal() as db:
        return await endpoint.check_team_members.__wrapped__(
            request=None,
            team_id=team_id,
            body=TeamMemberCheck(emails=list(emails)),
            db=db,
            current_user=caller,
        )


async def test_an_owner_checks_addresses_exactly_and_in_order(make_user) -> None:
    owner = await make_user(_address("owner9"))
    await make_user(_address("kim"))
    lou = await make_user(_address("lou"))
    created = await _create(owner, emails=[_address("lou")])

    checked = await _check(
        owner, created.id, _address("nobody"), _address("KIM"), _address("lou"), _address("ki")
    )

    # Only whether an account has it: no name or avatar to collect.
    assert [candidate.model_dump() for candidate in checked] == [
        {"email": _address("nobody"), "has_account": False, "ambiguous": False, "role": None},
        {"email": _address("kim"), "has_account": True, "ambiguous": False, "role": None},
        {
            "email": _address("lou"),
            "has_account": True,
            "ambiguous": False,
            "role": TeamRole.MEMBER,
        },
        {"email": _address("ki"), "has_account": False, "ambiguous": False, "role": None},
    ]
    with pytest.raises(TeamPermissionError):
        await _check(lou, created.id, _address("kim"))


async def test_a_member_may_be_added_as_an_admin_and_one_already_in_keeps_their_role(
    make_user,
) -> None:
    owner = await make_user(_address("owner10"))
    mo = await make_user(_address("mo"))
    await make_user(_address("ned"))
    created = await _create(owner, emails=[_address("ned")])

    added = await _add(owner, created.id, _address("mo"), role=TeamRole.ADMIN)
    assert await _add(owner, created.id, _address("ned"), role=TeamRole.ADMIN) == []

    assert [(member.user_id, member.role) for member in added] == [(mo.id, TeamRole.ADMIN)]
    [ned] = await _check(owner, created.id, _address("ned"))
    assert ned.role is TeamRole.MEMBER


async def test_a_full_team_takes_nobody_more(make_user, monkeypatch) -> None:
    owner = await make_user(_address("owner6"))
    await make_user(_address("fay"))
    await make_user(_address("gus"))
    created = await _create(owner, emails=[_address("fay")])
    monkeypatch.setattr(team_members, "MAX_MEMBERS_PER_TEAM", 2)

    with pytest.raises(TeamMemberLimitError):
        await _add(owner, created.id, _address("gus"))
    async with AsyncSessionLocal() as db:
        assert await team_members.count(db, created.id) == 2


async def test_a_batch_that_would_not_fit_adds_nobody(make_user, monkeypatch) -> None:
    owner = await make_user(_address("owner11"))
    await make_user(_address("hal"))
    await make_user(_address("ivy"))
    created = await _create(owner)
    monkeypatch.setattr(team_members, "MAX_MEMBERS_PER_TEAM", 2)

    with pytest.raises(TeamMemberLimitError):
        await _add(owner, created.id, _address("hal"), _address("ivy"))
    async with AsyncSessionLocal() as db:
        assert await team_members.count(db, created.id) == 1


async def test_the_last_owner_cannot_step_down_or_leave(make_user) -> None:
    owner = await make_user(_address("owner7"))
    created = await _create(owner)

    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamLastOwnerError):
            await endpoint.update_team_member.__wrapped__(
                request=None,
                team_id=created.id,
                user_id=owner.id,
                body=TeamMemberUpdate(role=TeamRole.ADMIN),
                db=db,
                current_user=owner,
            )
    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamLastOwnerError):
            await endpoint.remove_team_member.__wrapped__(
                request=None, team_id=created.id, user_id=owner.id, db=db, current_user=owner
            )


async def test_a_member_may_leave_and_then_cannot_see_the_team(make_user) -> None:
    owner = await make_user(_address("owner8"))
    hal = await make_user(_address("hal"))
    created = await _create(owner, emails=[_address("hal")])

    async with AsyncSessionLocal() as db:
        await endpoint.remove_team_member.__wrapped__(
            request=None, team_id=created.id, user_id=hal.id, db=db, current_user=hal
        )
    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamNotFoundError):
            await endpoint.get_team(team_id=created.id, db=db, current_user=hal)
        remaining = await db.scalars(
            select(TeamMember.user_id).where(TeamMember.team_id == created.id)
        )
        assert list(remaining) == [owner.id]


async def test_transferring_ownership_leaves_one_owner_and_the_previous_may_leave(
    make_user,
) -> None:
    owner = await make_user(_address("owner9"))
    ivy = await make_user(_address("ivy"))
    created = await _create(owner, emails=[_address("ivy")])

    async with AsyncSessionLocal() as db:
        promoted = await endpoint.update_team_member.__wrapped__(
            request=None,
            team_id=created.id,
            user_id=ivy.id,
            body=TeamMemberUpdate(role=TeamRole.OWNER),
            db=db,
            current_user=owner,
        )
    assert promoted.role is TeamRole.OWNER
    async with AsyncSessionLocal() as db:
        roles = dict(
            (
                await db.execute(
                    select(TeamMember.user_id, TeamMember.role).where(
                        TeamMember.team_id == created.id
                    )
                )
            )
            .tuples()
            .all()
        )
    assert roles == {owner.id: TeamRole.ADMIN, ivy.id: TeamRole.OWNER}
    # The previous owner is an admin and may go. The new one may not.
    async with AsyncSessionLocal() as db:
        await endpoint.remove_team_member.__wrapped__(
            request=None, team_id=created.id, user_id=owner.id, db=db, current_user=owner
        )
    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamLastOwnerError):
            await endpoint.remove_team_member.__wrapped__(
                request=None, team_id=created.id, user_id=ivy.id, db=db, current_user=ivy
            )


async def _invite(owner: User, team_id, role: TeamRole = TeamRole.MEMBER):
    async with AsyncSessionLocal() as db:
        if role == TeamRole.ADMIN:
            # Links issued before member-only invitations still honor their original role.
            existing = await team_members.create_invitation(
                db, team_id=team_id, role=role, created_by=owner.id
            )
            await db.commit()
            return existing
        return await endpoint.create_team_invitation.__wrapped__(
            request=None,
            team_id=team_id,
            body=TeamInvitationCreate(role=role),
            db=db,
            current_user=owner,
        )


async def _accept(user: User, token: str):
    async with AsyncSessionLocal() as db:
        return await endpoint.accept_team_invitation.__wrapped__(
            request=None, body=TeamInvitationToken(token=token), db=db, current_user=user
        )


async def _preview(user: User, token: str):
    async with AsyncSessionLocal() as db:
        return await endpoint.preview_team_invitation.__wrapped__(
            request=None, body=TeamInvitationToken(token=token), db=db, current_user=user
        )


async def _invitations(owner: User, team_id):
    async with AsyncSessionLocal() as db:
        return await endpoint.list_team_invitations(team_id=team_id, db=db, current_user=owner)


async def test_one_link_adds_everyone_who_opens_it(make_user) -> None:
    owner = await make_user(_address("owner10"))
    # No address of theirs is needed: a link is how people new here are added.
    jo = await make_user()
    kim = await make_user()
    created = await _create(owner)
    invited = await _invite(owner, created.id, TeamRole.ADMIN)

    first = await _accept(jo, invited.token)
    second = await _accept(kim, invited.token)

    for accepted in (first, second):
        assert (accepted.team_id, accepted.role, accepted.joined) == (
            created.id,
            TeamRole.ADMIN,
            True,
        )
    [listed] = await _invitations(owner, created.id)
    assert (listed.status, listed.use_count) == (TeamInvitationStatus.ACTIVE, 2)


async def test_people_opening_one_link_at_once_are_each_counted(make_user) -> None:
    owner = await make_user(_address("owner17"))
    people = [await make_user() for _ in range(5)]
    created = await _create(owner)
    invited = await _invite(owner, created.id)

    # Each join waits on the one before it and counts on what it wrote.
    await asyncio.gather(*(_accept(person, invited.token) for person in people))

    [listed] = await _invitations(owner, created.id)
    assert listed.use_count == len(people)


async def test_a_member_opening_a_link_keeps_their_role_and_is_not_counted(make_user) -> None:
    owner = await make_user(_address("owner11"))
    lee = await make_user()
    created = await _create(owner)
    invited = await _invite(owner, created.id, TeamRole.ADMIN)
    await _accept(lee, invited.token)

    again = await _accept(owner, invited.token)
    lee_again = await _accept(lee, invited.token)

    assert (again.role, again.joined) == (TeamRole.OWNER, False)
    assert (lee_again.role, lee_again.joined) == (TeamRole.ADMIN, False)
    [listed] = await _invitations(owner, created.id)
    assert listed.use_count == 1


async def test_only_owners_add_people(make_user) -> None:
    owner = await make_user(_address("owner12"))
    admin = await make_user()
    await make_user(_address("pia"))
    created = await _create(owner)
    await _accept(admin, (await _invite(owner, created.id, TeamRole.ADMIN)).token)

    with pytest.raises(TeamPermissionError):
        await _add(admin, created.id, _address("pia"))
    with pytest.raises(TeamPermissionError):
        await _invite(admin, created.id)


async def test_a_link_says_what_it_offers_before_it_is_used(make_user) -> None:
    owner = await make_user(_address("owner16"))
    ned = await make_user()
    created = await _create(owner, name="Policy")
    link = await _invite(owner, created.id, TeamRole.ADMIN)

    offer = await _preview(ned, link.token)
    assert (offer.team_id, offer.team_name, offer.role) == (created.id, "Policy", TeamRole.ADMIN)
    assert (offer.inviter_name, offer.member) == (owner.name, False)
    # Looking is not joining.
    assert [i.use_count for i in await _invitations(owner, created.id)] == [0]

    await _accept(ned, link.token)
    assert (await _preview(ned, link.token)).member
    async with AsyncSessionLocal() as db:
        await endpoint.revoke_team_invitation.__wrapped__(
            request=None,
            team_id=created.id,
            invitation_id=link.invitation.id,
            db=db,
            current_user=owner,
        )
    with pytest.raises(TeamInvitationInvalidError):
        await _preview(ned, link.token)


async def test_revoked_and_expired_links_cannot_be_used(make_user) -> None:
    owner = await make_user(_address("owner13"))
    ned = await make_user()
    created = await _create(owner)
    revoked = await _invite(owner, created.id)
    expired = await _invite(owner, created.id)
    async with AsyncSessionLocal() as db:
        await endpoint.revoke_team_invitation.__wrapped__(
            request=None,
            team_id=created.id,
            invitation_id=revoked.invitation.id,
            db=db,
            current_user=owner,
        )
        await db.execute(
            update(TeamInvitation)
            .where(TeamInvitation.id == expired.invitation.id)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await db.commit()

    for invited in (revoked, expired):
        with pytest.raises(TeamInvitationInvalidError):
            await _accept(ned, invited.token)
    statuses = {listed.id: listed.status for listed in await _invitations(owner, created.id)}
    assert statuses == {
        revoked.invitation.id: TeamInvitationStatus.REVOKED,
        expired.invitation.id: TeamInvitationStatus.EXPIRED,
    }


async def test_transferring_ownership_revokes_the_previous_owners_links(make_user) -> None:
    owner = await make_user(_address("owner14"))
    successor = await make_user()
    newcomer = await make_user()
    created = await _create(owner)
    handover = await _invite(owner, created.id)
    await _accept(successor, handover.token)
    async with AsyncSessionLocal() as db:
        await endpoint.update_team_member.__wrapped__(
            request=None,
            team_id=created.id,
            user_id=successor.id,
            body=TeamMemberUpdate(role=TeamRole.OWNER),
            db=db,
            current_user=owner,
        )

    # The transfer itself ends the links: they were the owner's.
    with pytest.raises(TeamInvitationInvalidError):
        await _accept(newcomer, handover.token)
    async with AsyncSessionLocal() as db:
        previous = await db.scalar(
            select(TeamMember.role).where(
                TeamMember.team_id == created.id, TeamMember.user_id == owner.id
            )
        )
    assert previous is TeamRole.ADMIN


async def test_a_link_to_a_full_team_adds_nobody(make_user, monkeypatch) -> None:
    owner = await make_user(_address("owner15"))
    ola = await make_user()
    created = await _create(owner)
    invited = await _invite(owner, created.id)
    monkeypatch.setattr(team_members, "MAX_MEMBERS_PER_TEAM", 1)

    with pytest.raises(TeamMemberLimitError):
        await _accept(ola, invited.token)
    [listed] = await _invitations(owner, created.id)
    assert (listed.status, listed.use_count) == (TeamInvitationStatus.ACTIVE, 0)


async def test_active_links_are_capped_and_revoking_or_expiry_frees_a_slot(
    make_user, monkeypatch
) -> None:
    owner = await make_user(_address("owner18"))
    created = await _create(owner)
    monkeypatch.setattr(team_members, "MAX_ACTIVE_INVITATIONS_PER_TEAM", 2)

    first = await _invite(owner, created.id, TeamRole.MEMBER)
    second = await _invite(owner, created.id, TeamRole.ADMIN)
    with pytest.raises(TeamInvitationLimitError):
        await _invite(owner, created.id, TeamRole.MEMBER)

    async with AsyncSessionLocal() as db:
        await endpoint.revoke_team_invitation.__wrapped__(
            request=None,
            team_id=created.id,
            invitation_id=first.invitation.id,
            db=db,
            current_user=owner,
        )
    third = await _invite(owner, created.id, TeamRole.MEMBER)

    async with AsyncSessionLocal() as db:
        await db.execute(
            update(TeamInvitation)
            .where(TeamInvitation.id == second.invitation.id)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await db.commit()
    fourth = await _invite(owner, created.id, TeamRole.ADMIN)

    listed = await _invitations(owner, created.id)
    assert [i.id for i in listed[:2]] == [fourth.invitation.id, third.invitation.id]
    assert [i.status for i in listed] == [
        TeamInvitationStatus.ACTIVE,
        TeamInvitationStatus.ACTIVE,
        TeamInvitationStatus.EXPIRED,
        TeamInvitationStatus.REVOKED,
    ]
