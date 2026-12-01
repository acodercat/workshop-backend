"""library: library_file

The files a user chose to keep, uploaded on the library's page or saved
from a session; see ``app/models/library_file.py``. One new, empty table,
built in the ordinary transaction.

Revision ID: 4d9c816e0a12
Revises: 08eaedf50589
Create Date: 2026-12-01

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "4d9c816e0a12"
down_revision: Union[str, Sequence[str], None] = "08eaedf50589"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "library_file",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("file_key", sa.String(), nullable=False),
        sa.Column("mime_type", sa.String(length=255), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column(
            "origin",
            sa.Enum("UPLOAD", "SESSION_FILE", name="library_file_origin"),
            nullable=False,
        ),
        sa.Column("origin_session_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(origin = 'UPLOAD') = (origin_session_id IS NULL)",
            name="ck_library_file_origin_session_consistent",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_library_file_file_key", "library_file", ["file_key"])
    op.create_index(
        "ix_library_file_user_id_created_at",
        "library_file",
        ["user_id", sa.literal_column("created_at DESC")],
    )
    op.create_index(
        "uq_library_file_user_id_filename_live",
        "library_file",
        ["user_id", "filename"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_library_file_user_id_filename_live", table_name="library_file")
    op.drop_index("ix_library_file_user_id_created_at", table_name="library_file")
    op.drop_index("ix_library_file_file_key", table_name="library_file")
    op.drop_table("library_file")
    sa.Enum(name="library_file_origin").drop(op.get_bind())
