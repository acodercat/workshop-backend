"""team library: library_file.team_id

A team's library is library rows with ``team_id`` set. The one-name index
of a user's own library now leaves team files out, and a team gets its own;
a team file is never published.

**Additive.** Until a team file exists, the narrowed index admits exactly
the rows it did, so a backend or worker that predates it runs unchanged.
Not the other way round: the new ``LibraryFile`` model selects ``team_id``,
so run it before deploying the code.

Revision ID: a8d4e6f2c913
Revises: f3a7c1e9d2b5
Create Date: 2026-12-13 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a8d4e6f2c913"
down_revision: str | Sequence[str] | None = "f3a7c1e9d2b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("library_file", sa.Column("team_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "library_file_team_id_fkey",
        "library_file",
        "team",
        ["team_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_check_constraint(
        "ck_library_file_team_unpublished",
        "library_file",
        "team_id IS NULL OR published_at IS NULL",
    )
    op.drop_index("uq_library_file_user_id_filename_live", table_name="library_file")
    op.create_index(
        "uq_library_file_user_id_filename_live",
        "library_file",
        ["user_id", "filename"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL AND team_id IS NULL"),
    )
    op.create_index(
        "uq_library_file_team_id_filename_live",
        "library_file",
        ["team_id", "filename"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL AND team_id IS NOT NULL"),
    )
    op.create_index(
        "ix_library_file_team_id_created_at",
        "library_file",
        ["team_id", sa.text("created_at DESC")],
        postgresql_where=sa.text("team_id IS NOT NULL"),
    )


def downgrade() -> None:
    # Team files go first: without them the old one-name index could meet
    # a user's own file and a team file of the same name.
    op.execute("DELETE FROM library_file WHERE team_id IS NOT NULL")
    op.drop_index("ix_library_file_team_id_created_at", table_name="library_file")
    op.drop_index("uq_library_file_team_id_filename_live", table_name="library_file")
    op.drop_index("uq_library_file_user_id_filename_live", table_name="library_file")
    op.create_index(
        "uq_library_file_user_id_filename_live",
        "library_file",
        ["user_id", "filename"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.drop_constraint("ck_library_file_team_unpublished", "library_file", type_="check")
    op.drop_constraint("library_file_team_id_fkey", "library_file", type_="foreignkey")
    op.drop_column("library_file", "team_id")
