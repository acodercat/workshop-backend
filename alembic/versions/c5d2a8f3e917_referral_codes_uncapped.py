"""invite_code: a user's referral code has no cap on its uses

Referral codes were minted with ``max_uses`` from
``invite_referral_max_uses`` (20), and the setting is gone: a code minted
now has none. This lifts the cap from those minted before. ``SYSTEM`` codes
keep theirs — an operator sets each one.

Revision ID: c5d2a8f3e917
Revises: b3e8f1a6c2d4
Create Date: 2026-12-07 10:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c5d2a8f3e917"
down_revision: str | Sequence[str] | None = "b3e8f1a6c2d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE invite_code SET max_uses = NULL WHERE origin = 'REFERRAL'")


def downgrade() -> None:
    # Back to the old cap, or to the uses already made where a code went past
    # it: ``ck_invite_code_used_within_max`` holds ``used_count <= max_uses``.
    op.execute(
        "UPDATE invite_code SET max_uses = GREATEST(used_count, 20) WHERE origin = 'REFERRAL'"
    )
