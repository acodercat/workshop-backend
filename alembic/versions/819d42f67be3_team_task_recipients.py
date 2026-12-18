"""Keep new team tasks private and grant access by account."""

import sqlalchemy as sa
from alembic import op

revision = "819d42f67be3"
down_revision = "71ad04bc93ef"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "session", sa.Column("team_task", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.create_check_constraint(
        "ck_session_team_task_private", "session", "NOT team_task OR project_id IS NULL"
    )
    op.create_table(
        "session_share_recipient",
        sa.Column(
            "share_id",
            sa.Integer(),
            sa.ForeignKey("session_share.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
        ),
    )
    op.create_index("ix_session_share_recipient_user_id", "session_share_recipient", ["user_id"])


def downgrade() -> None:
    # An older server treats a passwordless token as public. Revoke these
    # tokens before dropping the only way to distinguish the two kinds.
    op.execute(
        "DELETE FROM session_share WHERE session_id IN (SELECT id FROM session WHERE team_task)"
    )
    op.drop_table("session_share_recipient")
    op.drop_constraint("ck_session_team_task_private", "session", type_="check")
    op.drop_column("session", "team_task")
