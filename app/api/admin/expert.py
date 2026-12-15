"""The console's expert surface.

- ``GET   /experts``      — every expert, in the order users see them.
- ``PATCH /experts/{id}`` — publish, retire, or stage one.

Experts are authored as ``EXPERT.md`` files and loaded by
``scripts/upload_expert.py``; content changes stay there. The console
owns only ``status``, which an upload keeps unless told otherwise.
"""

from fastapi import APIRouter
from sqlalchemy import select

from app.api.admin.dependencies import StaffContext
from app.errors import ExpertNotFoundError
from app.models.expert import Expert
from app.schemas.admin.expert import ExpertResponse, ExpertUpdate

router = APIRouter(tags=["experts"])


@router.get("/experts", response_model=list[ExpertResponse])
async def list_experts(ctx: StaffContext) -> list[ExpertResponse]:
    """Return every expert, not paginated: they are platform-authored and
    few, the same as the category lists."""
    experts = await ctx.db.scalars(select(Expert).order_by(Expert.sort_order, Expert.id))
    return [ExpertResponse.model_validate(expert) for expert in experts]


@router.patch("/experts/{expert_id}", response_model=ExpertResponse)
async def update_expert(ctx: StaffContext, expert_id: int, body: ExpertUpdate) -> ExpertResponse:
    """Set an expert's status. Retiring one stops the conversations already
    running under it (``require_ready_expert``), not only new ones.

    A no-op returns the expert without writing.
    """
    expert = await ctx.db.get(Expert, expert_id)
    if expert is None:
        raise ExpertNotFoundError(f"No expert with id {expert_id}.")

    if expert.status != body.status:
        expert.status = body.status
        await ctx.db.commit()
        # ``updated_at`` is in the response and was expired by the UPDATE.
        await ctx.db.refresh(expert)
    return ExpertResponse.model_validate(expert)
