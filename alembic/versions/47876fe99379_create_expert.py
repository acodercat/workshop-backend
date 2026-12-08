"""expert: roles a conversation runs under; session.expert_id

An expert is instructions plus skills (see ``app/models/expert.py``);
``session.expert_id`` is the one a conversation was started under.

Additive: a new table and a nullable column, so the revision and the
backend using it deploy in either order. Plain DDL: a nullable column
without a default does not rewrite ``session``.

Revision ID: 47876fe99379
Revises: 891a5da67780
Create Date: 2026-12-08 13:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "47876fe99379"
down_revision: str | Sequence[str] | None = "891a5da67780"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "expert",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.Enum("STAGED", "PUBLISHED", "RETIRED", name="expert_status"),
            nullable=False,
        ),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("display_name_i18n", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("title", sa.String(length=128), server_default="", nullable=False),
        sa.Column("title_i18n", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("description", sa.Text(), server_default="", nullable=False),
        sa.Column("description_i18n", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("icon", sa.String(length=32), nullable=True),
        sa.Column("instructions", sa.Text(), nullable=False),
        sa.Column(
            "skills",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("starters_i18n", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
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
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.add_column("session", sa.Column("expert_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "session_expert_id_fkey", "session", "expert", ["expert_id"], ["id"], ondelete="SET NULL"
    )


def downgrade() -> None:
    op.drop_constraint("session_expert_id_fkey", "session", type_="foreignkey")
    op.drop_column("session", "expert_id")
    op.drop_table("expert")
    sa.Enum(name="expert_status").drop(op.get_bind())
