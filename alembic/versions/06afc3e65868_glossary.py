"""glossary: library files that are official term lists

An e-Glossary export saved to the library is read into glossary (one
row per file) and glossary_term (one per pairing); glossary_default
is the glossary each user translates with. See app/models/glossary.py.

Additive: three new tables, so the revision and the backend using them
deploy in either order.

Revision ID: 06afc3e65868
Revises: c4f1d8a2e6b3
Create Date: 2026-12-08 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "06afc3e65868"
down_revision: str | Sequence[str] | None = "c4f1d8a2e6b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "glossary",
        sa.Column("library_file_id", sa.BigInteger(), nullable=False),
        sa.Column("source_date", sa.Date(), nullable=True),
        sa.Column("coverage", sa.String(length=20), nullable=True),
        sa.ForeignKeyConstraint(["library_file_id"], ["library_file.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("library_file_id"),
    )
    op.create_table(
        "glossary_term",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("library_file_id", sa.BigInteger(), nullable=False),
        sa.Column("category_code", sa.String(length=100), nullable=False),
        sa.Column("category_name", sa.String(length=200), nullable=False),
        sa.Column("category_name_zh", sa.String(length=100), nullable=False),
        sa.Column("eng", sa.Text(), nullable=False),
        sa.Column("chi", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["library_file_id"], ["glossary.library_file_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_glossary_term_library_file_id_id", "glossary_term", ["library_file_id", "id"]
    )
    op.create_table(
        "glossary_default",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("library_file_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["library_file_id"], ["glossary.library_file_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("user_id"),
    )


def downgrade() -> None:
    op.drop_table("glossary_default")
    op.drop_index("ix_glossary_term_library_file_id_id", table_name="glossary_term")
    op.drop_table("glossary_term")
    op.drop_table("glossary")
