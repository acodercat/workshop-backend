"""library_file: a MEETING origin

A meeting saved to the library — its minutes and transcript, written out by
the meeting pages and uploaded — is listed as one, so the library page can
offer meetings as a category of their own. It was recorded as an
``UPLOAD`` until now; those rows stay as they are.

``ck_library_file_origin_session_consistent`` held ``UPLOAD`` to no
session and everything else to one; a meeting has no session either, so the
rule is restated as a session file's: ``SESSION_FILE`` exactly when there
is a session. Every existing row satisfies both forms.

The value is added in an autocommit block, as ``a3f7c2d9e1b4`` explains;
the restated check does not name it, so it runs in the revision's own
transaction.

Deploy order: this revision before the backend that writes ``MEETING``.
An older backend reading a ``MEETING`` row cannot parse its origin.

Revision ID: afce539eaedd
Revises: 26a7264ba061
Create Date: 2026-12-07 18:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "afce539eaedd"
down_revision: str | Sequence[str] | None = "26a7264ba061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK = "ck_library_file_origin_session_consistent"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE library_file_origin ADD VALUE IF NOT EXISTS 'MEETING'")
    op.drop_constraint(_CHECK, "library_file", type_="check")
    op.create_check_constraint(
        _CHECK, "library_file", "(origin = 'SESSION_FILE') = (origin_session_id IS NOT NULL)"
    )


def downgrade() -> None:
    # Meetings become uploads again, which is what they were stored as before
    # this revision; the enum value stays, as Postgres cannot drop one.
    op.execute("UPDATE library_file SET origin = 'UPLOAD' WHERE origin = 'MEETING'")
    op.drop_constraint(_CHECK, "library_file", type_="check")
    op.create_check_constraint(
        _CHECK, "library_file", "(origin = 'UPLOAD') = (origin_session_id IS NULL)"
    )
