"""drop meeting vocabularies

The meeting vocabularies — terms speech recognition should get right — were
stored but never used: nothing fed them to recognition, and no client edits
them. They go with their tables, their enum type and the vocabulary list's
revision on the library preference.

**Downgrade** recreates the tables and column empty; the terms are not
restored.

Revision ID: 08eaedf50589
Revises: a85f631838a1
Create Date: 2026-11-30

"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "08eaedf50589"
down_revision: Union[str, Sequence[str], None] = "a85f631838a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TERM_KIND = sa.Enum("HOTWORD", "REPLACEMENT", name="meeting_term_kind")


def upgrade() -> None:
    op.drop_table("meeting_vocabulary_term")
    op.drop_table("meeting_vocabulary")
    _TERM_KIND.drop(op.get_bind())
    op.drop_column("meeting_library_preference", "vocabulary_list_version")


def downgrade() -> None:
    op.add_column(
        "meeting_library_preference",
        sa.Column("vocabulary_list_version", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_table(
        "meeting_vocabulary",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "categories", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False
        ),
        sa.Column("display_name", sa.String(length=40), nullable=True),
        sa.Column("hidden", sa.Boolean(), server_default="false", nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_meeting_vocabulary_personal",
        "meeting_vocabulary",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("project_id IS NULL"),
    )
    op.create_index(
        "uq_meeting_vocabulary_project",
        "meeting_vocabulary",
        ["user_id", "project_id"],
        unique=True,
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )
    op.create_table(
        "meeting_vocabulary_term",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("vocabulary_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("kind", _TERM_KIND, nullable=False),
        sa.Column("text", sa.String(length=256), nullable=False),
        sa.Column("replacement", sa.String(length=256), server_default="", nullable=False),
        sa.Column(
            "aliases", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False
        ),
        sa.Column("category", sa.String(length=80), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("origin", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.ForeignKeyConstraint(["vocabulary_id"], ["meeting_vocabulary.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("vocabulary_id", "kind", "text", name="uq_meeting_vocabulary_term"),
    )
    op.create_index(
        "ix_meeting_vocabulary_term_vocabulary",
        "meeting_vocabulary_term",
        ["vocabulary_id", "position"],
    )
