"""Register a platform upload only once, including removed files.

Revision ID: b91c7d63ea52
Revises: f4d8a2c9b761
"""

import sqlalchemy as sa
from alembic import op

revision = "b91c7d63ea52"
down_revision = "f4d8a2c9b761"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Take CREATE INDEX's lock before checking so a writer can't slip in
    # between the diagnostic and the index build. Never pick a winner here.
    op.execute("LOCK TABLE library_file IN SHARE MODE")
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM library_file WHERE is_platform_owned
                GROUP BY file_key HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Duplicate platform uploads: resolve duplicate library_file.file_key values (including soft-deleted platform rows) before retrying';
            END IF;
        END $$;
        """
    )
    op.create_index(
        "uq_library_file_platform_file_key",
        "library_file",
        ["file_key"],
        unique=True,
        postgresql_where=sa.text("is_platform_owned"),
    )


def downgrade() -> None:
    op.drop_index("uq_library_file_platform_file_key", table_name="library_file")
