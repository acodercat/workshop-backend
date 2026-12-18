"""Changing a team's library: the files its members keep for the team.

Every member adds files; whoever added one, or an admin, renames or removes
it (``access.require_file_editor``). Reading is the library's: the files
of the caller's teams are listed by ``GET /library/team-files``, and a team
file is opened, downloaded and referenced through ``/library/files/{id}``
like any library file (``library.files.get_readable`` lets every member of
the live team through). The rules of a save live in
:mod:`app.services.library.files`.
"""

import uuid

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.library import LibraryFileRename, LibraryFileSave, TeamFileResponse
from app.services.library import files as library_files
from app.services.team import access as team_access
from config import settings

router = APIRouter(tags=["teams"])


@router.post("/teams/{team_id}/files", status_code=status.HTTP_201_CREATED)
# The upload-URL mint's limit, as the library's own add has.
@limiter.limit(settings.rate_limit_upload_url)
async def add_team_file(
    request: Request,
    team_id: uuid.UUID,
    body: LibraryFileSave,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamFileResponse:
    """Save an upload or one of the caller's session files to the team's
    library, under the same rules as their own: a name the team has is
    refused unless ``replace`` (a file the caller may change) or
    ``keep_both``.

    The team is locked, so a file is never added to a team being deleted.
    """
    team, member = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, for_update=True
    )
    file = await library_files.add(db, current_user.id, body, member=member)
    await db.commit()
    await db.refresh(file)
    return TeamFileResponse.seen_in_team(
        file, team_name=team.name, uploader=current_user.name, user_id=current_user.id
    )


@router.patch("/teams/{team_id}/files/{file_id}")
@limiter.limit("30/minute")
async def rename_team_file(
    request: Request,
    team_id: uuid.UUID,
    file_id: int,
    body: LibraryFileRename,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamFileResponse:
    """Rename a team file. A name another of the team's files has is
    refused."""
    team, member = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, for_update=True
    )
    file = await library_files.get_of_team(db, team.id, file_id)
    team_access.require_file_editor(member, file)
    await library_files.rename(db, file, body.filename)
    await db.commit()
    await db.refresh(file)
    uploader = (await db.execute(select(User.name).where(User.id == file.user_id))).scalar_one()
    return TeamFileResponse.seen_in_team(
        file, team_name=team.name, uploader=uploader, user_id=current_user.id
    )


@router.delete("/teams/{team_id}/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_team_file(
    request: Request,
    team_id: uuid.UUID,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Remove a file from the team's library. Messages that referenced it
    keep the file they were sent with."""
    team, member = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, for_update=True
    )
    file = await library_files.get_of_team(db, team.id, file_id)
    team_access.require_file_editor(member, file)
    await library_files.remove(db, file)
    await db.commit()
