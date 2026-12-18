"""workspace table and session.workspace_id: per-user task folders in the sidebar

Adds ``workspace`` (lightweight per-user folders with one default workspace per
user enforced by ``uq_workspace_user_default``) and nullable
``session.workspace_id`` (FK ``ON DELETE SET NULL``). Also merges the two
current alembic heads (``d4f8a2c6e1b3`` and ``e2bd4a9f701c``).

Revision ID: f7a3c9e2b5d1
Revises: d4f8a2c6e1b3, e2bd4a9f701c
Create Date: 2026-12-18 17:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f7a3c9e2b5d1"
down_revision: str | Sequence[str] | None = ("d4f8a2c6e1b3", "e2bd4a9f701c")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workspace",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column(
            "is_default",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_workspace_user_id", "workspace", ["user_id"], unique=False)
    op.create_index(
        "uq_workspace_user_default",
        "workspace",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("is_default IS TRUE"),
    )

    op.add_column("session", sa.Column("workspace_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_session_workspace_id",
        "session",
        "workspace",
        ["workspace_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_session_workspace_id_updated_at",
        "session",
        ["workspace_id", sa.text("updated_at DESC")],
        unique=False,
        postgresql_where=sa.text("workspace_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_session_workspace_id_updated_at", table_name="session")
    op.drop_constraint("fk_session_workspace_id", "session", type_="foreignkey")
    op.drop_column("session", "workspace_id")
    op.drop_index("uq_workspace_user_default", table_name="workspace")
    op.drop_index("ix_workspace_user_id", table_name="workspace")
    op.drop_table("workspace")
