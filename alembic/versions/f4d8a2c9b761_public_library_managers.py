"""Grant public library management to individual workspace accounts.

Revision ID: f4d8a2c9b761
Revises: e7b2f4a9c631
"""

import sqlalchemy as sa
from alembic import op

revision = "f4d8a2c9b761"
down_revision = "e7b2f4a9c631"
branch_labels = None
depends_on = None


def _replace_attribution(old: str, new: str, target: str) -> None:
    # Staff IDs and user IDs are unrelated. Never reinterpret an existing
    # operator as a user (or vice versa), or silently lose attribution.
    op.add_column(
        "library_file", sa.Column(new, sa.Integer(), sa.ForeignKey(target, ondelete="SET NULL"))
    )
    op.execute(
        f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM library_file WHERE {old} IS NOT NULL) THEN
                RAISE EXCEPTION 'Existing library_file.{old} values require an explicit migration';
            END IF;
        END $$;
        """
    )
    op.drop_constraint("ck_library_file_ownership", "library_file", type_="check")
    op.drop_column("library_file", old)
    op.create_check_constraint(
        "ck_library_file_ownership",
        "library_file",
        "(is_platform_owned AND user_id IS NULL AND team_id IS NULL AND origin = 'UPLOAD') "
        f"OR (NOT is_platform_owned AND user_id IS NOT NULL AND {new} IS NULL "
        "AND published_at IS NULL)",
    )


def upgrade() -> None:
    op.add_column(
        "user",
        sa.Column(
            "can_manage_public_library", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    _replace_attribution("staff_id", "platform_uploader_id", "user.id")


def downgrade() -> None:
    _replace_attribution("platform_uploader_id", "staff_id", "staff.id")
    op.drop_column("user", "can_manage_public_library")
