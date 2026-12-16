"""Platform-owned public library. Return previous publications to their owners.

Revision ID: e7b2f4a9c631
Revises: c3e8a1f5d7b2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7b2f4a9c631"
down_revision: str | Sequence[str] | None = "c3e8a1f5d7b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "library_file",
        sa.Column("is_platform_owned", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "library_file",
        sa.Column("staff_id", sa.Integer(), sa.ForeignKey("staff.id", ondelete="SET NULL")),
    )
    op.alter_column("library_file", "user_id", existing_type=sa.Integer(), nullable=True)
    # Existing publications already occupy names in their owners' libraries.
    # Keep ids, object keys, glossary content and existing message bindings.
    op.execute("UPDATE library_file SET published_at = NULL WHERE published_at IS NOT NULL")
    op.create_check_constraint(
        "ck_library_file_ownership",
        "library_file",
        "(is_platform_owned AND user_id IS NULL AND team_id IS NULL AND origin = 'UPLOAD') "
        "OR (NOT is_platform_owned AND user_id IS NOT NULL AND staff_id IS NULL "
        "AND published_at IS NULL)",
    )
    op.create_index(
        "uq_library_file_platform_filename_live",
        "library_file",
        ["filename"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL AND is_platform_owned"),
    )


def downgrade() -> None:
    # Intentionally do not re-publish private data. SET NOT NULL also refuses
    # rollback if any platform rows (even tombstones) would lose their owner.
    op.alter_column("library_file", "user_id", existing_type=sa.Integer(), nullable=False)
    op.drop_index("uq_library_file_platform_filename_live", table_name="library_file")
    op.drop_constraint("ck_library_file_ownership", "library_file", type_="check")
    op.drop_column("library_file", "staff_id")
    op.drop_column("library_file", "is_platform_owned")
