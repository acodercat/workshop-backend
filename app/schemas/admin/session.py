"""The row of the console's session list (:mod:`app.api.admin.session`).

**No content, no owner, no title, and that is the point.** The console
can say how much a session ran and how it ended; it cannot open it, and
the row says neither whose it is nor what it is called — a title is the
model's summary of the user's first message, the conversation in
miniature. ``turn_count`` / ``total_tokens`` answer "how
much did this session run" without anyone reading a word the user wrote.

``deleted_at`` is visible where the customer list hides it: support is
often asked about exactly the sessions a user deleted.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.models.session import SessionStatus
from app.models.session_turn import TerminationReason


class SessionResponse(BaseModel):
    """One row of the session list, soft-deleted included.

    Not ``from_attributes``: the usage fields are aggregated per page
    rather than read off the ORM row, so the endpoint builds this
    explicitly and nothing can silently ship a half-populated row.
    """

    id: UUID
    status: SessionStatus
    # Why the latest turn ended — the one that set ``status`` — so an
    # 已失败 row says which failure; ``None`` while it runs or before any.
    last_termination_reason: TerminationReason | None
    # Turns run and tokens burned. A turn still running counts toward
    # ``turn_count`` and adds no tokens until it has measured some.
    turn_count: int
    total_tokens: int
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None
