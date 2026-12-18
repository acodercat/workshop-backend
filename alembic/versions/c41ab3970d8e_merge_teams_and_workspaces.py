"""Merge team resources and personal workspaces."""

from collections.abc import Sequence

revision: str = "c41ab3970d8e"
down_revision: str | Sequence[str] | None = ("819d42f67be3", "f7a3c9e2b5d1")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
