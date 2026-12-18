"""Which team a caller may use, and for what.

Every surface that names a team asks here, so all of them answer the same
way for a team that is deleted, someone else's or not there — as
:mod:`app.services.project.access` does for projects.
"""

import uuid

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import TeamArchivedError, TeamNotFoundError, TeamPermissionError
from app.models.library_file import LibraryFile
from app.models.team import Team
from app.models.team_member import TeamMember, TeamRole


async def require_team(
    db: AsyncSession,
    *,
    user_id: int,
    team_id: uuid.UUID,
    role: TeamRole = TeamRole.MEMBER,
    for_update: bool = False,
    include_archived: bool = False,
) -> tuple[Team, TeamMember]:
    """A live team the caller is a member of, with their membership.

    A team they are not in, a deleted one and a nonexistent one are the
    same :class:`~app.errors.TeamNotFoundError`, so ids are not leaked. A
    member whose role is below ``role`` gets
    :class:`~app.errors.TeamPermissionError`: they can see the team, so
    there is nothing to hide.

    ``for_update`` takes the team's lock — the first step of every change
    to who is in it (see ``app/models/team.py``).
    """
    query = (
        select(Team, TeamMember)
        .join(TeamMember, TeamMember.team_id == Team.id)
        .where(Team.id == team_id, Team.deleted_at.is_(None), TeamMember.user_id == user_id)
    )
    if for_update:
        query = query.with_for_update(of=Team).execution_options(populate_existing=True)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise TeamNotFoundError("Team not found.")
    team, member = row
    if for_update:
        # The membership was read under the snapshot taken before the lock
        # was waited for, so it may predate a demotion or removal committed
        # meanwhile; read it again now that the lock is held.
        member = await db.scalar(
            select(TeamMember)
            .where(TeamMember.team_id == team_id, TeamMember.user_id == user_id)
            .execution_options(populate_existing=True)
        )
        if member is None:
            raise TeamNotFoundError("Team not found.")
    if team.archived_at is not None and not include_archived:
        raise TeamArchivedError("Team is archived.")
    if not member.role.allows(role):
        raise TeamPermissionError(f"This needs the {role} role in the team.")
    return team, member


def team_ids_of(user_id: int) -> Select[tuple[uuid.UUID]]:
    """The live teams ``user_id`` is in, as a subquery: whose files they may
    open and reference."""
    return (
        select(TeamMember.team_id)
        .join(Team, Team.id == TeamMember.team_id)
        .where(TeamMember.user_id == user_id, Team.deleted_at.is_(None), Team.archived_at.is_(None))
    )


def require_file_editor(member: TeamMember, file: LibraryFile) -> None:
    """Refuse a change to a team file by anyone but whoever added it or an
    admin of the team — :class:`~app.errors.TeamPermissionError`."""
    if file.user_id != member.user_id and not member.role.allows(TeamRole.ADMIN):
        raise TeamPermissionError("Only whoever added a file, or an admin, changes it.")
