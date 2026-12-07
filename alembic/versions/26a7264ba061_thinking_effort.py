"""thinking_effort on session, session_turn, queued_message and schedule

Thinking stops being a switch and becomes a level: ``thinking_effort`` is one
of the model's reasoning-effort levels (``low`` / ``high`` / ``xhigh`` /
``max``, what its chat template's ``reasoning_effort`` accepts) or NULL for
not thinking. One nullable VARCHAR on each of four tables, each with a CHECK
holding it to those values:

- ``session``: the current choice, set at creation and by PATCH — what the
  composer reopens on and what a send that names no effort inherits.
- ``session_turn``: the value this turn runs with, snapshotted at enqueue.
  The worker reads it here rather than off ``session``, so a change made
  while a turn runs applies from the next one.
- ``queued_message``: resolved when the message was queued, used when it
  goes out.
- ``schedule``: what each firing's turn runs with.

Backfill: ``session`` and ``schedule`` rows with ``thinking_enabled`` become
``'high'`` — what the models sent for a thinking request before the levels
existed — and the rest stay NULL. Of ``session_turn`` only the ``PENDING`` /
``RUNNING`` rows are filled, from their session, so a turn queued across the
migration runs as it would have; finished turns keep NULL, since which way
they ran is recorded nowhere to copy from. Every ``queued_message`` is
filled from its session too: it would have gone out under the session's
switch.

``thinking_enabled``, the switch the levels replace, is dropped from
``session`` and ``schedule`` once copied: nothing reads it from this
revision on.

Deploy order: stop the old worker (it reads ``session.thinking_enabled`` at
claim), then this revision with the backend, then the worker that reads
``session_turn.thinking_effort``.

Revision ID: 26a7264ba061
Revises: c5d2a8f3e917
Create Date: 2026-12-07 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "26a7264ba061"
down_revision: str | Sequence[str] | None = "c5d2a8f3e917"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("session", "session_turn", "queued_message", "schedule")
# The tables that had the ``thinking_enabled`` switch.
_SWITCHED = ("session", "schedule")

# Frozen here rather than imported from the models, as a migration's view of
# the schema must be.
_CHECK = "thinking_effort IS NULL OR thinking_effort IN ('low', 'high', 'xhigh', 'max')"


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("thinking_effort", sa.String(length=8), nullable=True))
        op.create_check_constraint(f"ck_{table}_thinking_effort", table, _CHECK)

    op.execute("UPDATE session SET thinking_effort = 'high' WHERE thinking_enabled")
    op.execute("UPDATE schedule SET thinking_effort = 'high' WHERE thinking_enabled")
    op.execute(
        """
        UPDATE session_turn AS st
           SET thinking_effort = s.thinking_effort
          FROM session AS s
         WHERE s.id = st.session_id
           AND st.status IN ('PENDING', 'RUNNING')
        """
    )
    op.execute(
        """
        UPDATE queued_message AS q
           SET thinking_effort = s.thinking_effort
          FROM session AS s
         WHERE s.id = q.session_id
        """
    )
    for table in _SWITCHED:
        op.drop_column(table, "thinking_enabled")


def downgrade() -> None:
    for table in _SWITCHED:
        op.add_column(table, sa.Column("thinking_enabled", sa.Boolean(), nullable=True))
        op.execute(f"UPDATE {table} SET thinking_enabled = thinking_effort IS NOT NULL")
        op.alter_column(table, "thinking_enabled", nullable=False)
    for table in reversed(_TABLES):
        op.drop_constraint(f"ck_{table}_thinking_effort", table, type_="check")
        op.drop_column(table, "thinking_effort")
