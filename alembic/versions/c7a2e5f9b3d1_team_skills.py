"""team skills: skill.team_id and team_skill_submission

A team's skill is a ``skill`` row of origin ``TEAM`` with ``team_id`` set
and no ``user_id``. The origin check now names the owner of every origin,
the platform-name index leaves team rows out, and a team gets its own.
``team_skill_submission`` is a member's skill put forward for review.

**Additive.** Until a team skill exists, the narrowed index and the widened
check admit exactly the rows they did, so a backend or worker that predates
it runs unchanged. Not the other way round: the new ``Skill`` model selects
``team_id``, so run it before deploying the code.

Revision ID: c7a2e5f9b3d1
Revises: b3e9d1f7a2c4
Create Date: 2026-12-13 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c7a2e5f9b3d1"
down_revision: str | Sequence[str] | None = "b3e9d1f7a2c4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SUBMISSION_STATUS = postgresql.ENUM(
    "PENDING", "APPROVED", "REJECTED", name="team_skill_submission_status", create_type=False
)


def upgrade() -> None:
    op.add_column("skill", sa.Column("team_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "skill_team_id_fkey", "skill", "team", ["team_id"], ["id"], ondelete="CASCADE"
    )
    op.drop_constraint("ck_skill_origin_user_id_consistent", "skill", type_="check")
    op.create_check_constraint(
        "ck_skill_origin_owner_consistent",
        "skill",
        "(origin IN ('SYSTEM', 'OFFICIAL') AND user_id IS NULL AND team_id IS NULL) "
        "OR (origin = 'CUSTOM' AND user_id IS NOT NULL AND team_id IS NULL) "
        "OR (origin = 'TEAM' AND user_id IS NULL AND team_id IS NOT NULL)",
    )
    op.drop_index("uq_skill_platform_name", table_name="skill")
    op.create_index(
        "uq_skill_platform_name",
        "skill",
        ["name"],
        unique=True,
        postgresql_where=sa.text("user_id IS NULL AND team_id IS NULL"),
    )
    op.create_index(
        "uq_skill_team_id_name",
        "skill",
        ["team_id", "name"],
        unique=True,
        postgresql_where=sa.text("team_id IS NOT NULL"),
    )

    _SUBMISSION_STATUS.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "team_skill_submission",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("submitted_by", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("icon", sa.String(length=32), nullable=True),
        sa.Column("bundle_key", sa.String(), nullable=False),
        sa.Column("bundle_size", sa.BigInteger(), nullable=False),
        sa.Column("status", _SUBMISSION_STATUS, nullable=False),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.Integer(), nullable=True),
        sa.Column("reviewed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["team_id"], ["team.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["submitted_by"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("bundle_key"),
    )
    op.create_index(
        "uq_team_skill_submission_pending_name",
        "team_skill_submission",
        ["team_id", "name"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "ix_team_skill_submission_team_id_created_at",
        "team_skill_submission",
        ["team_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_team_skill_submission_submitted_by", "team_skill_submission", ["submitted_by"]
    )
    op.create_index(
        "ix_team_skill_submission_reviewed_by", "team_skill_submission", ["reviewed_by"]
    )


def downgrade() -> None:
    op.drop_table("team_skill_submission")
    _SUBMISSION_STATUS.drop(op.get_bind(), checkfirst=True)
    op.execute("DELETE FROM skill WHERE origin = 'TEAM'")
    op.drop_index("uq_skill_team_id_name", table_name="skill")
    op.drop_index("uq_skill_platform_name", table_name="skill")
    op.create_index(
        "uq_skill_platform_name",
        "skill",
        ["name"],
        unique=True,
        postgresql_where=sa.text("user_id IS NULL"),
    )
    op.drop_constraint("ck_skill_origin_owner_consistent", "skill", type_="check")
    op.create_check_constraint(
        "ck_skill_origin_user_id_consistent",
        "skill",
        "(origin IN ('SYSTEM', 'OFFICIAL') AND user_id IS NULL) "
        "OR (origin = 'CUSTOM' AND user_id IS NOT NULL)",
    )
    op.drop_constraint("skill_team_id_fkey", "skill", type_="foreignkey")
    op.drop_column("skill", "team_id")
