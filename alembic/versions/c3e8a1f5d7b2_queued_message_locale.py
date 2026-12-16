"""queued_message.locale: the sender's locale, for naming its skills

A queued message goes out later through ``queue_user_message``, which names
the skills it picks in the sender's locale. Messages already waiting were
queued without one and go out in the default language, as they would have.

Additive: the default stays, for the code before this column. A backend
still running it on the same database queues messages as before, in the
default language; the worker only updates these rows.

Revision ID: c3e8a1f5d7b2
Revises: a9c4e7b2d1f6
Create Date: 2026-12-16 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3e8a1f5d7b2"
down_revision: str | Sequence[str] | None = "a9c4e7b2d1f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "queued_message",
        sa.Column("locale", sa.String(8), nullable=False, server_default="zh-CN"),
    )


def downgrade() -> None:
    op.drop_column("queued_message", "locale")
