"""library_file.published_at: a library file can be shared with everyone

NULL, as for every existing row, is a file only its owner sees. A file
published to the public library is listed to every signed-in user, who may
open it and reference it in a message, until its owner takes it back.

A nullable column and a partial index for the public library's list, newest
first: nothing existing reads them, so the revision and the backend using
them deploy in either order. The column is added without rewriting the
table; the index is small, as only published files are in it.

Revision ID: 5d18f1186497
Revises: 47876fe99379
Create Date: 2026-12-08 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5d18f1186497"
down_revision: str | Sequence[str] | None = "47876fe99379"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "library_file",
        sa.Column("published_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_library_file_published_at",
        "library_file",
        [sa.text("published_at DESC")],
        postgresql_where=sa.text("published_at IS NOT NULL AND deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_library_file_published_at", table_name="library_file")
    op.drop_column("library_file", "published_at")
