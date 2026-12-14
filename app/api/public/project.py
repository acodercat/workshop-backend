"""Project CRUD, and a project's files.

A project groups sessions under shared instructions and files. Which sessions
belong to one is ``session.project_id``, set through the session endpoints
(``POST /sessions``, ``PATCH /sessions/{id}``) and listed through
``GET /sessions?project_id=``; this surface manages the project itself and
the files it shares. The rules for those live in
:mod:`app.services.project.files`.

Who may do what is the caller's role (``app/models/project_member.py``),
checked by :func:`app.services.project.access.require_project`. Every write
that changes what a project holds locks its row first (``for_update=True``)
— see ``app/models/project.py`` for why that one order is enough. Every
change to the project is recorded in its activity
(:mod:`app.services.project.activity`), in the same transaction.

Members, invitations, to-dos and the activity record have their own
modules: ``project_members``, ``project_work_items``, ``project_activity``.
"""

import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy import Update, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.common.pagination import paginate
from app.errors import ProjectArchivedError, ProjectLimitError
from app.models.project import Project
from app.models.project_activity import ProjectActivityAction
from app.models.project_member import ProjectMember, ProjectRole
from app.models.session import Session
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.schemas.file import DownloadUrlResponse
from app.schemas.project import (
    ProjectCreate,
    ProjectFileResponse,
    ProjectFileSource,
    ProjectResponse,
    ProjectUpdate,
)
from app.services import file_storage
from app.services.connector import ownership as connector_ownership
from app.services.expert import require_published_experts
from app.services.project import (
    access as project_access,
    activity as project_activity,
    connectors as project_connectors,
    files as project_files,
    members as project_members,
)
from config import settings

router = APIRouter(tags=["projects"])

# Per-user cap on the live projects a user owns. Bounds rows, and the
# client's one-request read of the whole list: the sidebar, the
# move-to-project menu and a session's breadcrumb all look projects up in it.
_MAX_PROJECTS_PER_USER = 100

# What a ``PATCH`` field needs. Content is for editors; archiving is for
# owners; pinning sorts the caller's own sidebar, so any member may.
_CONTENT_FIELDS = frozenset({"name", "instructions", "icon", "skills", "connectors", "experts"})
# Of those, what the project's sessions work with: not changed while it is
# archived. Its name and icon are only how it reads.
_WORK_FIELDS = frozenset({"instructions", "skills", "connectors", "experts"})


def _needed_role(fields: set[str]) -> ProjectRole:
    """``fields``: the ones given a value; ``None`` leaves a field alone, so
    it asks for nothing."""
    if "archived" in fields:
        return ProjectRole.OWNER
    if fields & _CONTENT_FIELDS:
        return ProjectRole.EDITOR
    return ProjectRole.VIEWER


async def _assert_headroom(db: AsyncSession, user_id: int) -> None:
    """Refuse a project the caller has no room for. Checked on create only:
    the cap bounds how many projects one person makes, and being made an
    owner of an existing one makes nothing.

    Race-acceptable, like the schedule caps: two concurrent creates could
    each pass and put the user one over, which is not worth a row lock for a
    soft policy limit.
    """
    # Every live project they own, theirs from the start or made an owner
    # of since: an owner is who answers for a project.
    owned = (
        (ProjectMember.user_id == user_id)
        & (ProjectMember.role == ProjectRole.OWNER)
        & Project.deleted_at.is_(None)
    )
    total = await db.scalar(
        select(func.count(Project.id))
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(owned)
    )
    if total is not None and total >= _MAX_PROJECTS_PER_USER:
        raise ProjectLimitError(_MAX_PROJECTS_PER_USER)


def _moved_out(project_id: uuid.UUID) -> Update:
    """Move every session pointing at a project out of it, and so off its
    to-dos.

    Soft-deleted sessions too, so nothing is left pointing at a deleted
    project. ``updated_at`` is set to itself because ``onupdate`` would
    otherwise stamp ``now()``: being moved out is not activity, and would
    lift every one of these sessions to the top of the recent list.
    """
    return (
        update(Session)
        .where(Session.project_id == project_id)
        .values(project_id=None, work_item_id=None, updated_at=Session.updated_at)
    )


async def _checked_experts(db: AsyncSession, ids: list[int], current: list[int]) -> list[int]:
    """``ids`` deduplicated, each one not already in the project checked
    to be a published expert (404 ``expert_not_found``). One already there
    may stay though retired since, as a skill does."""
    experts = list(dict.fromkeys(ids))
    await require_published_experts(db, [id_ for id_ in experts if id_ not in current])
    return experts


def _response(project: Project, member: ProjectMember, connector_ids: list[int]) -> ProjectResponse:
    """A project as the caller reads it: the row, their own role and pin,
    and its Connectors from ``project_mcp_server``."""
    return ProjectResponse(
        id=project.id,
        name=project.name,
        instructions=project.instructions,
        icon=project.icon,
        created_at=project.created_at,
        updated_at=project.updated_at,
        pinned_at=member.pinned_at,
        archived_at=project.archived_at,
        role=member.role,
        skills=project.skills,
        connectors=connector_ids,
        experts=project.experts,
    )


@router.post("/projects", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def create_project(
    request: Request,
    body: ProjectCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ProjectResponse:
    """Create a project, with the caller its owner. 403 at the per-account
    cap; 400 ``connector_not_owned`` for a Connector that is not the
    caller's; 404 ``expert_not_found`` for an expert that is not
    published."""
    await _assert_headroom(db, current_user.id)
    connector_ids = await connector_ownership.require_owned_connectors(
        db, user_id=current_user.id, ids=body.connectors
    )
    project = Project(
        user_id=current_user.id,
        name=body.name,
        instructions=body.instructions,
        icon=body.icon,
        skills=body.skills,
        experts=await _checked_experts(db, body.experts, current=[]),
    )
    db.add(project)
    # The binding rows are inserted with Core, outside the unit of work, so
    # the row they reference has to be written first.
    await db.flush()
    member = ProjectMember(project_id=project.id, user_id=current_user.id, role=ProjectRole.OWNER)
    db.add(member)
    await project_connectors.replace(db, project.id, connector_ids)
    project_activity.record(
        db, project.id, current_user.id, ProjectActivityAction.PROJECT_CREATED, project.name
    )
    await db.commit()
    await db.refresh(project)
    await db.refresh(member)
    return _response(project, member, connector_ids)


@router.get("/projects")
async def list_projects(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    archived: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[ProjectResponse]:
    """The projects the caller is a member of and that are in use, most
    recently updated first; with ``archived``, the archived ones, most
    recently archived first."""
    mine = (
        (ProjectMember.user_id == current_user.id)
        & Project.deleted_at.is_(None)
        & (Project.archived_at.is_not(None) if archived else Project.archived_at.is_(None))
    )
    order = Project.archived_at.desc() if archived else Project.updated_at.desc()
    joined = select(Project, ProjectMember).join(
        ProjectMember, ProjectMember.project_id == Project.id
    )
    total = (
        await db.scalar(
            select(func.count(Project.id))
            .join(ProjectMember, ProjectMember.project_id == Project.id)
            .where(mine)
        )
        or 0
    )
    rows = (await db.execute(paginate(joined.where(mine).order_by(order), page, page_size))).all()
    connectors = await project_connectors.configured_ids_by_project(
        db, [project.id for project, _ in rows]
    )
    return PaginatedResponse(
        items=[
            _response(project, member, connectors.get(project.id, [])) for project, member in rows
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.get("/projects/{project_id}")
async def get_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ProjectResponse:
    project, member = await project_access.require_project(
        db, user_id=current_user.id, project_id=project_id
    )
    return _response(project, member, await project_connectors.configured_ids(db, project.id))


@router.patch("/projects/{project_id}")
@limiter.limit("30/minute")
async def update_project(
    request: Request,
    project_id: uuid.UUID,
    body: ProjectUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ProjectResponse:
    """Rename a project, replace its instructions, icon, skills, experts
    or Connectors (editors), pin or unpin it for the caller (any member), or
    archive or restore it (owners). ``None`` leaves a field alone.

    Re-pinning a pinned project keeps its place among the pinned. Archiving
    unpins it for everyone, and an archived project cannot be pinned (409
    ``project_archived``): pinning is for the projects in use.

    A Connector is someone's own credentials, so an editor may add only
    their own; ones already in the project, whoever's they are, may stay.
    """
    # ``None`` leaves a field alone, so a field sent as ``null`` is as if
    # not sent: it needs no role and is no change.
    fields = {name for name in body.model_fields_set if getattr(body, name) is not None}
    # Locked: editors save at once, and replacing the skills or Connectors
    # reads what the project has before it writes.
    project, member = await project_access.require_project(
        db,
        user_id=current_user.id,
        project_id=project_id,
        role=_needed_role(fields),
        # Unless this restores it.
        open=bool(fields & _WORK_FIELDS) and body.archived is not False,
        for_update=True,
    )
    archived = project.archived_at is not None if body.archived is None else body.archived
    if body.pinned and archived:
        # Pinning is for the projects in use.
        raise ProjectArchivedError("An archived project cannot be pinned.")
    if body.connectors is not None:
        current = set(await project_connectors.configured_ids(db, project.id))
        added = await connector_ownership.require_owned_connectors(
            db, user_id=current_user.id, ids=[id_ for id_ in body.connectors if id_ not in current]
        )
        kept = [id_ for id_ in dict.fromkeys(body.connectors) if id_ in current]
        await project_connectors.replace(db, project.id, kept + added)
        # A change to the project, but not to its row, so ``onupdate``
        # would not see it.
        project.updated_at = func.now()
    if body.skills is not None:
        project.skills = body.skills
    if body.experts is not None:
        project.experts = await _checked_experts(db, body.experts, current=project.experts)
    if body.name is not None:
        project.name = body.name
    if body.instructions is not None:
        project.instructions = body.instructions
    if body.icon is not None:
        project.icon = body.icon
    if fields & _CONTENT_FIELDS:
        project_activity.record(
            db, project.id, current_user.id, ProjectActivityAction.PROJECT_UPDATED, project.name
        )
    else:
        # Not a change to the project. Set to itself, or ``onupdate`` would
        # stamp now() and lift it to the top of the list.
        project.updated_at = Project.updated_at
    if archived != (project.archived_at is not None):
        project.archived_at = func.now() if archived else None
        project_activity.record(
            db,
            project.id,
            current_user.id,
            ProjectActivityAction.PROJECT_ARCHIVED
            if archived
            else ProjectActivityAction.PROJECT_RESTORED,
            project.name,
        )
        if archived:
            # Nothing pins an archived project, so this is needed only once.
            await project_members.unpin_for_everyone(db, project.id)
            member.pinned_at = None
    if body.pinned is not None and body.pinned != (member.pinned_at is not None):
        member.pinned_at = func.now() if body.pinned else None
    await db.commit()
    await db.refresh(project)
    await db.refresh(member)
    return _response(project, member, await project_connectors.configured_ids(db, project.id))


@router.delete("/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_project(
    request: Request,
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Soft-delete a project and move its sessions out of it.

    The sessions are kept (:func:`_moved_out`): deleting a grouping is not
    discarding the conversations in it, and the owner can still delete
    those one by one. Schedules naming the project are left alone; to them a
    deleted project counts as none (see ``Schedule.project_id``).

    The project's files go with it: their rows stay, unreadable behind the
    deleted project, and their stored objects stay too, as a deleted session's
    uploads do.

    The project row is locked first, as every write that changes what a
    project holds does, so no session can be created in or moved into it
    while it is being emptied. Owners only.
    """
    project, _ = await project_access.require_project(
        db,
        user_id=current_user.id,
        project_id=project_id,
        role=ProjectRole.OWNER,
        for_update=True,
    )
    await db.execute(_moved_out(project.id))
    project.deleted_at = func.now()
    await db.commit()


@router.get("/projects/{project_id}/files")
async def list_project_files(
    project_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[ProjectFileResponse]:
    """The current version of each of the project's files, newest first."""
    project, _ = await project_access.require_project(
        db, user_id=current_user.id, project_id=project_id
    )
    current = project_files.latest(project.id)
    total = await db.scalar(select(func.count()).select_from(current.subquery())) or 0
    rows = (await db.execute(paginate(current, page, page_size))).scalars().all()
    return PaginatedResponse(
        items=[ProjectFileResponse.model_validate(project_file) for project_file in rows],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.post("/projects/{project_id}/files", status_code=status.HTTP_201_CREATED)
# The upload-URL mint's limit, not the 30/minute of other writes: each file
# uploaded on the project's page is one mint and then one add, so a lower
# limit here would refuse the second half of uploads the first half took —
# leaving objects in storage that the project never got.
@limiter.limit(settings.rate_limit_upload_url)
async def add_project_file(
    request: Request,
    project_id: uuid.UUID,
    body: ProjectFileSource,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ProjectFileResponse:
    """Add an upload, one of the caller's session files or a library file
    they may open to the project. Editors only.

    An occupied name requires an explicit replacement or a numbered copy;
    the same object under the same name is answered with the version it is,
    200, and no activity. The project
    is locked for the whole add, which includes two round trips to object
    storage; a concurrent add to the same project waits that long, which
    is the price of an exact version and cap.
    """
    project, _ = await project_access.require_project(
        db,
        user_id=current_user.id,
        project_id=project_id,
        role=ProjectRole.EDITOR,
        open=True,
        for_update=True,
    )
    file, added = await project_files.add(db, project, body, user_id=current_user.id)
    if added:
        project_activity.record(
            db, project.id, current_user.id, ProjectActivityAction.FILE_ADDED, file.filename
        )
    else:
        response.status_code = status.HTTP_200_OK
    await db.commit()
    await db.refresh(file)
    return ProjectFileResponse.model_validate(file)


@router.get("/projects/{project_id}/files/{file_id}")
async def get_project_file(
    project_id: uuid.UUID,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ProjectFileResponse:
    """One of the project's files, for its page."""
    project, _ = await project_access.require_project(
        db, user_id=current_user.id, project_id=project_id
    )
    return ProjectFileResponse.model_validate(await project_files.get(db, project.id, file_id))


@router.get(
    "/projects/{project_id}/files/{file_id}/download-url",
    response_model=DownloadUrlResponse,
)
@limiter.limit("60/minute")
async def get_project_file_download_url(
    request: Request,
    project_id: uuid.UUID,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> DownloadUrlResponse:
    """Mint a presigned GET URL for a project file, the same shape a session
    file's download URL has."""
    project, _ = await project_access.require_project(
        db, user_id=current_user.id, project_id=project_id
    )
    file = await project_files.get(db, project.id, file_id)
    url, expires_in = file_storage.generate_download_url(
        file_storage.SESSION_FILE_POLICY, file.file_key, file.filename
    )
    return DownloadUrlResponse(download_url=url, file_key=file.file_key, expires_in=expires_in)


@router.delete(
    "/projects/{project_id}/files/{file_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit("30/minute")
async def delete_project_file(
    request: Request,
    project_id: uuid.UUID,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Remove a file — every version of its name — from the project.

    The stored object stays, as a deleted session's uploads do: another
    session or schedule may bind the same key. Editors only.
    """
    project, _ = await project_access.require_project(
        db,
        user_id=current_user.id,
        project_id=project_id,
        role=ProjectRole.EDITOR,
        for_update=True,
    )
    file = await project_files.get(db, project.id, file_id)
    await project_files.remove(db, project, file)
    project_activity.record(
        db, project.id, current_user.id, ProjectActivityAction.FILE_REMOVED, file.filename
    )
    await db.commit()
