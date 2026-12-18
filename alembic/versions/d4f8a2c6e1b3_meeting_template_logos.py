"""meeting_logo and meeting_minutes_branding: header logos for templates and minutes

Adds ``meeting_logo`` for user-owned logo images (uploaded or extracted during
template import), ``meeting_minutes_branding`` for binding a logo to a hosted
meeting's minutes, and nullable ``logo_id`` / ``logo_alignment`` columns on
``meeting_minutes_backup`` so restoring previous minutes restores their logo.

hkgai note: office-only migration branching from ``a7c3e1b9d4f2``.

Revision ID: d4f8a2c6e1b3
Revises: a7c3e1b9d4f2
Create Date: 2026-12-18 15:50:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d4f8a2c6e1b3"
down_revision: Union[str, Sequence[str], None] = "a7c3e1b9d4f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "meeting_logo",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("file_key", sa.String(length=512), nullable=False),
        sa.Column("content_type", sa.String(length=64), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("retained_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_meeting_logo_user_created",
        "meeting_logo",
        ["user_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "meeting_minutes_branding",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("meeting_id", sa.String(length=520), nullable=False),
        sa.Column("logo_id", sa.Uuid(), nullable=True),
        sa.Column(
            "logo_alignment",
            sa.String(length=16),
            server_default=sa.text("'left'"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["logo_id"], ["meeting_logo.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("user_id", "meeting_id"),
    )

    op.add_column("meeting_minutes_backup", sa.Column("logo_id", sa.Uuid(), nullable=True))
    op.add_column(
        "meeting_minutes_backup",
        sa.Column("logo_alignment", sa.String(length=16), nullable=True),
    )
    op.create_foreign_key(
        "fk_meeting_minutes_backup_logo_id",
        "meeting_minutes_backup",
        "meeting_logo",
        ["logo_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "fk_meeting_minutes_backup_logo_id",
        "meeting_minutes_backup",
        type_="foreignkey",
    )
    op.drop_column("meeting_minutes_backup", "logo_alignment")
    op.drop_column("meeting_minutes_backup", "logo_id")
    op.drop_table("meeting_minutes_branding")
    op.drop_index("ix_meeting_logo_user_created", table_name="meeting_logo")
    op.drop_table("meeting_logo")
