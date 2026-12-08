"""project: skills every turn carries, Connectors new sessions start with

``project.skills`` — skill names, as ``schedule.skills``: re-resolved at
every turn of every session in the project rather than snapshotted, so a
skill retired or deleted later simply stops loading.

``project_mcp_server`` — a table rather than an id array, as its
``schedule_mcp_server`` twin: ``ON DELETE CASCADE`` from ``mcp_server`` has
to unbind a deleted Connector from every project that named it.

Both are additive and default to empty, so existing projects behave exactly
as before and the revision and the backend using it deploy in either order.
Plain DDL: the column's default is non-volatile, which Postgres 11+ applies
without rewriting the table.

Revision ID: 1a8f460beee1
Revises: 6e1d4b9a2c07
Create Date: 2026-12-08 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "1a8f460beee1"
down_revision: str | Sequence[str] | None = "6e1d4b9a2c07"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "project",
        sa.Column(
            "skills",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_table(
        "project_mcp_server",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("mcp_server_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["mcp_server_id"], ["mcp_server.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("project_id", "mcp_server_id"),
    )
    op.create_index(
        "ix_project_mcp_server_mcp_server_id",
        "project_mcp_server",
        ["mcp_server_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_project_mcp_server_mcp_server_id", table_name="project_mcp_server")
    op.drop_table("project_mcp_server")
    op.drop_column("project", "skills")
