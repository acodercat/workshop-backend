"""library file origin meeting: which meeting a meeting file was written from

Additive: a backend that does not read ``library_file.origin_meeting_id``
is unaffected. Meeting files saved before it have none.

Revision ID: d8a3f6c2b915
Revises: c4f9a2e7d1b3
Create Date: 2026-12-09 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8a3f6c2b915"
down_revision: str | Sequence[str] | None = "c4f9a2e7d1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "library_file", sa.Column("origin_meeting_id", sa.String(length=520), nullable=True)
    )
    op.create_check_constraint(
        "ck_library_file_origin_meeting",
        "library_file",
        "origin_meeting_id IS NULL OR origin = 'MEETING'",
    )
    op.create_index(
        "ix_library_file_user_id_origin_meeting_id",
        "library_file",
        ["user_id", "origin_meeting_id"],
        postgresql_where=sa.text("origin_meeting_id IS NOT NULL AND deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_library_file_user_id_origin_meeting_id", table_name="library_file")
    op.drop_constraint("ck_library_file_origin_meeting", "library_file", type_="check")
    op.drop_column("library_file", "origin_meeting_id")
