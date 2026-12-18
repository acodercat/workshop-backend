"""User-uploaded skill bundle CRUD.

Upload is a single multipart POST: the client sends the .zip or .md
file directly, the backend validates, normalizes wrapper zips,
uploads to storage, and creates the DB row — one request, one response.
A bundle the agent delivered in a conversation is added from that
session file instead (``POST /skills/from-session-file``).

A bundle is **immutable** once stored — a new version is a new upload
under a new key, replacing a same-named skill only when the caller says
so (gives the worker a clean cache key and avoids ambiguity about which
version a running session staged). The PATCH endpoint only changes
picker-visible metadata (display name / description) and the caller's
enable toggle; ``name`` is immutable.
"""

import logging

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from sqlalchemy import select, update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.api.uploads import multipart, read_capped, upload_request_body, uploaded_file
from app.auth import authenticate_and_get_user
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.models.skill_category import SkillCategory
from app.models.team import Team
from app.models.user import User
from app.models.user_skill_preference import UserSkillPreference
from app.rate_limit import limiter
from app.schemas.file import DownloadUrlResponse
from app.schemas.skill import (
    SkillCategoryResponse,
    SkillFromSessionFile,
    SkillResponse,
    SkillUpdate,
)
from app.services import localized_text, skill_enablement
from app.services.file_storage import SKILL_POLICY
from app.services.localized_text import DEFAULT_LOCALE, normalize_locale
from app.services.skill_download import skill_download_url
from app.services.skill_enablement import preference_join
from app.services.skill_registration import (
    register_skill_bundle,
    register_skill_from_session_file,
    release_bundle,
)
from app.services.skill_visibility import visible_to

logger = logging.getLogger(__name__)

router = APIRouter(tags=["skills"])


def _to_response(
    skill: Skill, *, enabled: bool, team_name: str | None, locale: str = DEFAULT_LOCALE
) -> SkillResponse:
    """One skill as a user sees it — list, upload and PATCH replies alike.

    ``enabled`` is required rather than read off the row: it lives in
    ``user_skill_preference``, so it is the caller's to supply and a
    route that forgot would otherwise report a plausible lie. Mirrors
    ``api.admin.skill._to_skill_response``, which builds the console's
    view of the same row for the same reason.

    ``display_name`` and ``description`` are resolved for *locale* — a
    field's locale map first, then its column (``localized_text.resolve``).
    The maps themselves never leave the backend.

    ``team_name`` is the name of the team a ``TEAM`` skill belongs to, and
    ``None`` for every other origin — required for the same reason as
    ``enabled``: it is another table's.
    """
    return SkillResponse(
        id=skill.id,
        origin=skill.origin,
        name=skill.name,
        display_name=localized_text.resolve(skill.display_name, skill.display_name_i18n, locale),
        description=localized_text.resolve(skill.description, skill.description_i18n, locale),
        bundle_size=skill.bundle_size,
        enabled=enabled,
        category_id=skill.category_id,
        icon=skill.icon,
        team_id=skill.team_id,
        team_name=team_name,
        version=skill.version if skill.origin in (SkillOrigin.TEAM, SkillOrigin.CUSTOM) else None,
        created_at=skill.created_at,
        updated_at=skill.updated_at,
    )


async def _team_name(db: AsyncSession, skill: Skill) -> str | None:
    if skill.team_id is None:
        return None
    return await db.scalar(select(Team.name).where(Team.id == skill.team_id))


@router.post(
    "/skills",
    status_code=status.HTTP_201_CREATED,
    openapi_extra={"requestBody": upload_request_body()},
)
@limiter.limit("30/minute")
async def register_skill(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> SkillResponse:
    """Upload + register a skill bundle in one request.

    Accepts a ``.zip`` or ``.md`` file via multipart, in the field ``file``,
    read only once the user is known. The backend validates, normalizes
    (flattens wrapper zips), uploads to storage, and creates the DB row.

    400 if the file is malformed, lacks SKILL.md, or has unsafe entries.
    400 if the file extension isn't in the SKILL_POLICY whitelist.
    403 if the user is already at the per-user skill count cap.
    409 if the extracted skill name collides with one this user
        already has.
    413 if the upload exceeds ``SKILL_POLICY.max_bytes``.
    """
    async with multipart(request) as form:
        file = uploaded_file(form)
        data = await read_capped(file, SKILL_POLICY.max_bytes)
        filename = file.filename or "skill.zip"
    skill = await register_skill_bundle(db, user_id=current_user.id, filename=filename, data=data)
    # A fresh upload has no preference row, so it is not in its owner's
    # composer picker until they turn it on. Reachable meanwhile by a
    # request that names it directly — a pick is its own authorization.
    return _to_response(skill, enabled=False, team_name=None)


@router.post("/skills/from-session-file", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def add_skill_from_session_file(
    request: Request,
    body: SkillFromSessionFile,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> SkillResponse:
    """Add a skill bundle delivered in one of the caller's conversations to
    their skills, enabled — the conversation's "add to my skills".

    Same refusals as the upload above, plus the session file's own: 404 for
    a session that is not the caller's, 403 for a key not bound to it. A
    409 ``skill_name_conflict`` is answered by sending ``replace``.
    """
    skill = await register_skill_from_session_file(
        db,
        user_id=current_user.id,
        session_file=body.session_file,
        replace=body.replace,
    )
    return _to_response(skill, enabled=True, team_name=None)


@router.get("/skills")
async def list_skills(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
    locale: str = Query(default=DEFAULT_LOCALE),
) -> list[SkillResponse]:
    """Return skills visible to the authenticated user: their own
    CUSTOM uploads, the TEAM skills of the teams they are in, and all
    OFFICIAL skills. Newest first.

    SYSTEM skills are agent-only and never returned here.

    ``display_name`` and ``description`` are resolved for the ``locale``
    query param (the frontend proxy forwards the app UI language): a skill
    with a locale map returns its localized text, everything else the
    stored default. See ``_to_response``.

    Only live listings appear: a skill an operator has retired or not
    yet published is gone from here for everyone, including the users
    who had turned it on.

    ``enabled`` is this user's own answer — their ``user_skill_preference``
    row, or where they have never said the default
    (``skill_enablement.resolve``: on for a team's skill, off otherwise). It is what the toggle on
    the skills page shows, and what decides whether the skill is offered
    in the composer's picker. It does **not** load the skill: what reaches
    the model is the agent-only ``SYSTEM`` set plus whatever the user
    picked for that turn.

    Every row is returned whatever that answer is — the skills page is
    where the answer gets given, so filtering by it here would hide the
    switch from the only screen that has one. The composer filters the
    same payload down to the enabled ones.
    """
    resolved_locale = normalize_locale(locale)
    stmt = (
        select(Skill, UserSkillPreference.enabled.label("preference_enabled"), Team.name)
        .outerjoin(UserSkillPreference, preference_join(current_user.id))
        .outerjoin(Team, Team.id == Skill.team_id)
        .where(Skill.status == SkillStatus.PUBLISHED, visible_to(current_user.id))
        .order_by(Skill.sort_order, Skill.created_at.desc(), Skill.id.desc())
    )
    result = await db.execute(stmt)
    return [
        _to_response(
            skill,
            enabled=skill_enablement.resolve(preference_enabled, skill),
            team_name=team_name,
            locale=resolved_locale,
        )
        for skill, preference_enabled, team_name in result.all()
    ]


@router.get("/skills/categories")
async def list_skill_categories(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
    locale: str = Query(default=DEFAULT_LOCALE),
) -> list[SkillCategoryResponse]:
    """The tabs the skills page groups OFFICIAL skills under.

    Declared before the parameterized ``/skills/{skill_id}`` routes, as
    literal segments are throughout this codebase.

    **The array order is the tab order** — rendered as given, not sorted
    by name, which would undo the ordering the operator set.

    Two things the client owns rather than this endpoint. A
    ``category_id`` it cannot resolve here reads as uncategorised: an
    unpublished category keeps its rows, so the tab returns intact when
    it is republished. And an empty category renders an empty tab the
    client drops on its own — it holds both lists already, where
    filtering here would mean a subquery on every request.
    """
    resolved_locale = normalize_locale(locale)
    rows = (
        await db.scalars(
            select(SkillCategory)
            .where(SkillCategory.published.is_(True))
            .order_by(SkillCategory.sort_order, SkillCategory.id)
        )
    ).all()
    return [_localized_category_response(row, resolved_locale) for row in rows]


def _localized_category_response(category: SkillCategory, locale: str) -> SkillCategoryResponse:
    """One tab as the client sees it, in *locale*.

    A module-level named function, not an inline comprehension: it is
    what lets the resolution be tested without a database.
    """
    response = SkillCategoryResponse.model_validate(category)
    response.name = localized_text.resolve(category.name, category.name_i18n, locale)
    return response


@router.patch("/skills/{skill_id}")
async def update_skill(
    skill_id: int,
    body: SkillUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> SkillResponse:
    """Edit a skill's picker-visible metadata, or flip this user's toggle.

    The two halves of the body go to two different rows, which is why
    they answer to different rules:

    - ``enabled`` is this caller's own answer and always lands in their
      ``user_skill_preference`` row, whatever the skill's origin. An
      ``OFFICIAL`` or ``TEAM`` row is shared, and a ``CUSTOM`` one has an
      audience of one; neither is a reason for the toggle to live anywhere
      else. It
      decides whether the composer offers the skill, not whether the model
      loads it, so there is no quota on it — nothing per-turn is spent.
    - ``display_name`` / ``description`` are the listing's own metadata.
      Only its owner may edit them, so on an ``OFFICIAL`` or ``TEAM``
      skill they are 403 — the console owns the one, and the other changes
      by an approved submission (``app/services/team/skills.py``).

    A skill the caller cannot see, or one that is not live, is 404 via
    :func:`_get_visible_skill`. The bundle itself is immutable here —
    re-upload for content changes.
    """
    skill = await _get_visible_skill(db, skill_id, current_user.id)

    edits_metadata = body.display_name is not None or body.description is not None
    if edits_metadata and skill.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot edit metadata of a skill you do not own",
        )
    if edits_metadata:
        # One UPDATE rather than ORM mutation: avoids the
        # read-modify-write race where two concurrent PATCHes each load
        # the row, mutate one field, and the second commit wipes the
        # first. Clearing the locale map is not optional — see the
        # invalidation rule in ``app.services.localized_text``.
        updates: dict[str, object] = {}
        if body.display_name is not None:
            updates["display_name"] = body.display_name
            updates["display_name_i18n"] = None
        if body.description is not None:
            updates["description"] = body.description
            updates["description_i18n"] = None
        await db.execute(sql_update(Skill).where(Skill.id == skill.id).values(**updates))

    if body.enabled is not None:
        await skill_enablement.set_enabled(db, current_user.id, skill.id, body.enabled)

    await db.commit()
    await db.refresh(skill)
    return _to_response(
        skill,
        enabled=await skill_enablement.is_enabled(db, current_user.id, skill),
        team_name=await _team_name(db, skill),
    )


@router.delete("/skills/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_skill(
    skill_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Delete a skill row, then release its stored bundle.

    The storage delete is intentionally outside the DB transaction: a
    leftover object (DB row gone, bundle remains) costs only storage;
    a missing object with a live DB row would corrupt the worker's
    staging step. Order: DB first, then storage — and the object stays
    while a live turn pins it (:func:`release_bundle`).
    """
    skill = await _get_owned_skill(db, skill_id, current_user.id)
    bundle_key = skill.bundle_key
    skill_name = skill.name
    await db.delete(skill)
    await db.commit()
    logger.info(
        "skill deleted: id=%s user_id=%s name=%r",
        skill_id,
        current_user.id,
        skill_name,
    )
    await release_bundle(db, bundle_key)


@router.get("/skills/{skill_id}/download-url", response_model=DownloadUrlResponse)
async def get_skill_download_url(
    skill_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> DownloadUrlResponse:
    """Presigned GET URL for downloading the skill bundle from storage.

    The frontend fetches the bundle directly from storage and parses it
    client-side (JSZip for .zip, plain text for .md) to render the
    file tree + content preview.

    Accessible for every skill ``GET /skills`` lists: OFFICIAL ones, the
    user's own CUSTOM ones and their teams' TEAM ones.
    """
    skill = await _get_visible_skill(db, skill_id, current_user.id)
    return skill_download_url(skill.name, skill.bundle_key)


async def _get_owned_skill(
    db: AsyncSession,
    skill_id: int,
    user_id: int,
) -> Skill:
    """Fetch a CUSTOM skill that belongs to ``user_id``.

    Used by DELETE — only the owner can drop their CUSTOM bundle.
    """
    stmt = select(Skill).where(
        Skill.id == skill_id,
        Skill.user_id == user_id,
    )
    result = await db.execute(stmt)
    skill = result.scalar_one_or_none()
    if skill is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="skill not found",
        )
    return skill


async def _get_visible_skill(
    db: AsyncSession,
    skill_id: int,
    user_id: int,
) -> Skill:
    """Fetch a live skill visible to ``user_id``
    (:func:`~app.services.skill_visibility.visible_to`).

    Used by PATCH and GET /skills/{id}/download-url — both operate on the
    wider "visible" set than the owner-only ``_get_owned_skill``. SYSTEM
    skills are agent-only, so they resolve to 404 here just like a
    stranger's CUSTOM — and so does anything an operator has retired or
    not yet published: a listing that is not live is not addressable.
    """
    stmt = select(Skill).where(
        Skill.id == skill_id,
        Skill.status == SkillStatus.PUBLISHED,
        visible_to(user_id),
    )
    result = await db.execute(stmt)
    skill = result.scalar_one_or_none()
    if skill is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="skill not found",
        )
    return skill
