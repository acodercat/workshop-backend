"""merge the team owner and platform library heads

The one-owner team revision and the platform library revisions both grew
from ``c3e8a1f5d7b2``, and the test database already carries the library
line. They touch separate tables, so the order they run in does not matter
and there is nothing to do here.

Revision ID: d2f6b8e4a1c9
Revises: b7e4c2a9d1f6, b91c7d63ea52
Create Date: 2026-12-17

"""

from collections.abc import Sequence

revision: str = "d2f6b8e4a1c9"
down_revision: str | Sequence[str] | None = ("b7e4c2a9d1f6", "b91c7d63ea52")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
