"""project collaboration: members, invitations, to-dos, activity

A project is shared by membership (``project_member``): every member reads
it, and their role says what else they may do. Every existing project gets
its creator as its one ``OWNER``, carrying their pin over — pinning is now
per member, so ``project.pinned_at`` goes.

Also: ``project_invitation`` (single-use links), ``project_work_item`` (the
plan, with ``session.work_item_id`` pointing a session at the to-do it was
started from), ``project_activity`` (the record of changes), and a third
source of project files, ``LIBRARY``.

**Not additive.** Dropping ``project.pinned_at`` breaks a backend that
still reads it, so run this revision and restart the backend together.

**Downgrade returns access to ``project.user_id`` alone.** The creator gets
the project back (and their pin); every other member loses it, and the
to-dos, invitations, activity and library-sourced files are dropped.

The enum value is added in an autocommit block, as ``a3f7c2d9e1b4``
explains; the checks that name it run after, in the revision's own
transaction, once it is committed.

Revision ID: b3e8d1f4a7c2
Revises: 06afc3e65868
Create Date: 2026-12-08 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b3e8d1f4a7c2"
down_revision: str | Sequence[str] | None = "06afc3e65868"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROLE = postgresql.ENUM("VIEWER", "EDITOR", "OWNER", name="project_role", create_type=False)
_STATUS = postgresql.ENUM(
    "TODO", "DOING", "REVIEW", "DONE", "CANCELLED", name="work_item_status", create_type=False
)
_PRIORITY = postgresql.ENUM(
    "NONE", "LOW", "MEDIUM", "HIGH", "URGENT", name="work_item_priority", create_type=False
)
_ACTION = postgresql.ENUM(
    "project_created",
    "project_updated",
    "project_archived",
    "project_restored",
    "work_item_created",
    "work_item_updated",
    "work_item_deleted",
    "file_added",
    "file_removed",
    "task_created",
    "member_joined",
    "member_role_changed",
    "member_removed",
    "member_left",
    name="project_activity_action",
    create_type=False,
)

_SESSION_CHECK = "ck_project_file_origin_session_consistent"
_LIBRARY_CHECK = "ck_project_file_origin_library_consistent"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE project_file_origin ADD VALUE IF NOT EXISTS 'LIBRARY'")

    bind = op.get_bind()
    for enum in (_ROLE, _STATUS, _PRIORITY, _ACTION):
        enum.create(bind, checkfirst=True)

    op.create_table(
        "project_member",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("role", _ROLE, nullable=False),
        sa.Column("pinned_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("project_id", "user_id"),
    )
    op.create_index("ix_project_member_user_id", "project_member", ["user_id"])
    op.execute(
        "INSERT INTO project_member (project_id, user_id, role, pinned_at, created_at) "
        "SELECT id, user_id, 'OWNER', pinned_at, created_at FROM project"
    )
    op.drop_column("project", "pinned_at")
    # The per-owner list it backed now starts from ``project_member``; what
    # is left on ``user_id`` is the reference check of a ``user`` delete.
    op.drop_index("ix_project_user_id_updated_at", table_name="project")
    op.create_index("ix_project_user_id", "project", ["user_id"])

    op.create_table(
        "project_invitation",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("role", _ROLE, nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("accepted_by", sa.Integer(), nullable=True),
        sa.Column("accepted_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["accepted_by"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(
        "ix_project_invitation_project_id", "project_invitation", ["project_id", "created_at"]
    )

    op.create_table(
        "project_work_item",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("status", _STATUS, nullable=False),
        sa.Column("assignee", sa.String(length=100), nullable=True),
        sa.Column("priority", _PRIORITY, nullable=False),
        sa.Column(
            "tags",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_project_work_item_project_id", "project_work_item", ["project_id", "created_at"]
    )

    op.add_column("session", sa.Column("work_item_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "session_work_item_id_fkey",
        "session",
        "project_work_item",
        ["work_item_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_session_work_item_id",
        "session",
        ["work_item_id"],
        postgresql_where=sa.text("work_item_id IS NOT NULL"),
    )

    op.create_table(
        "project_activity",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("action", _ACTION, nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_id"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_project_activity_project_id_created_at",
        "project_activity",
        ["project_id", sa.text("created_at DESC")],
    )

    op.add_column("project_file", sa.Column("origin_library_file_id", sa.BigInteger()))
    op.drop_constraint(_SESSION_CHECK, "project_file", type_="check")
    op.create_check_constraint(
        _SESSION_CHECK,
        "project_file",
        "(origin = 'SESSION_FILE') = (origin_session_id IS NOT NULL)",
    )
    op.create_check_constraint(
        _LIBRARY_CHECK,
        "project_file",
        "(origin = 'LIBRARY') = (origin_library_file_id IS NOT NULL)",
    )


def downgrade() -> None:
    # A Postgres enum value cannot be dropped, so ``LIBRARY`` stays; the
    # files that use it go, since the restored check has no room for them.
    op.drop_constraint(_LIBRARY_CHECK, "project_file", type_="check")
    op.drop_constraint(_SESSION_CHECK, "project_file", type_="check")
    op.execute("DELETE FROM project_file WHERE origin = 'LIBRARY'")
    op.create_check_constraint(
        _SESSION_CHECK, "project_file", "(origin = 'UPLOAD') = (origin_session_id IS NULL)"
    )
    op.drop_column("project_file", "origin_library_file_id")

    op.drop_index("ix_project_activity_project_id_created_at", table_name="project_activity")
    op.drop_table("project_activity")

    op.drop_index("ix_session_work_item_id", table_name="session")
    op.drop_constraint("session_work_item_id_fkey", "session", type_="foreignkey")
    op.drop_column("session", "work_item_id")

    op.drop_index("ix_project_work_item_project_id", table_name="project_work_item")
    op.drop_table("project_work_item")

    op.drop_index("ix_project_invitation_project_id", table_name="project_invitation")
    op.drop_table("project_invitation")

    op.drop_index("ix_project_user_id", table_name="project")
    op.create_index(
        "ix_project_user_id_updated_at",
        "project",
        ["user_id", sa.text("updated_at DESC")],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.add_column("project", sa.Column("pinned_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.execute(
        "UPDATE project SET pinned_at = m.pinned_at FROM project_member m "
        "WHERE m.project_id = project.id AND m.user_id = project.user_id"
    )
    op.drop_index("ix_project_member_user_id", table_name="project_member")
    op.drop_table("project_member")

    bind = op.get_bind()
    for enum in (_ACTION, _PRIORITY, _STATUS, _ROLE):
        enum.drop(bind, checkfirst=True)
