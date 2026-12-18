"""Freeze public shares of dedicated automation sessions.

Revision ID: e2bd4a9f701c
Revises: f3d8b2a1c6e7
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e2bd4a9f701c"
down_revision = "f3d8b2a1c6e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "session",
        sa.Column(
            "share_snapshot_required", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column("session_share", sa.Column("snapshot_message_id", sa.BigInteger()))
    op.add_column("session_share", sa.Column("snapshot_title", sa.String(255)))
    op.add_column("session_share", sa.Column("snapshot_status", sa.String(16)))
    op.add_column(
        "session_share",
        sa.Column(
            "snapshot_files",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "ck_session_share_snapshot",
        "session_share",
        "(snapshot_message_id IS NULL AND snapshot_status IS NULL) OR "
        "(snapshot_message_id IS NOT NULL AND snapshot_status IS NOT NULL "
        "AND snapshot_status IN ('COMPLETE', 'FAILED', 'CANCELLED'))",
    )
    # Multiple firings into one session also identify an old destination
    # after a move or a switch back to NEW_EACH_RUN.
    op.execute("""
        UPDATE session SET share_snapshot_required = true
        WHERE id IN (
            SELECT reuse_session_id FROM schedule WHERE reuse_session_id IS NOT NULL
            UNION
            SELECT session_id FROM schedule_run WHERE session_id IS NOT NULL
            GROUP BY session_id HAVING count(*) > 1
        )
    """)
    # No trustworthy confirmation boundary for old live links. Invalidate
    # their URLs and keep the row only to notify the owner on the next open.
    op.execute("""
        UPDATE session_share SET token = gen_random_uuid()::text
        WHERE session_id IN (SELECT id FROM session WHERE share_snapshot_required)
    """)


def downgrade() -> None:
    # An older reader would silently turn a snapshot into a live share.
    op.execute("""
        DELETE FROM session_share WHERE snapshot_message_id IS NOT NULL
        OR session_id IN (SELECT id FROM session WHERE share_snapshot_required)
    """)
    op.drop_constraint("ck_session_share_snapshot", "session_share", type_="check")
    for column in ("snapshot_files", "snapshot_status", "snapshot_title", "snapshot_message_id"):
        op.drop_column("session_share", column)
    op.drop_column("session", "share_snapshot_required")
