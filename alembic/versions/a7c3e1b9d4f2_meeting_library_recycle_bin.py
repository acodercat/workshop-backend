"""meeting library recycle bin: soft-delete terms and templates

A deleted term or personal template stays, stamped ``deleted_at``, so the
recycle bin can restore it. Live reads ignore those rows. The term spelling
is unique only among live rows: the same text may sit in the bin while the
user adds it again.

Downgrade drops what is in the bin. Two live rows cannot share a spelling,
but a live row and a trashed one can, and the old constraint could not.

Revision ID: a7c3e1b9d4f2
Revises: d2f6b8e4a1c9
Create Date: 2026-12-18

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c3e1b9d4f2"
down_revision: str | Sequence[str] | None = "d2f6b8e4a1c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "meeting_template",
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.add_column(
        "meeting_term",
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.drop_constraint("uq_meeting_term_user_text", "meeting_term", type_="unique")
    op.create_index(
        "uq_meeting_term_user_text",
        "meeting_term",
        ["user_id", "text"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.execute("DELETE FROM meeting_term WHERE deleted_at IS NOT NULL")
    op.execute("DELETE FROM meeting_template WHERE deleted_at IS NOT NULL")
    op.drop_index("uq_meeting_term_user_text", table_name="meeting_term")
    op.create_unique_constraint("uq_meeting_term_user_text", "meeting_term", ["user_id", "text"])
    op.drop_column("meeting_term", "deleted_at")
    op.drop_column("meeting_template", "deleted_at")
