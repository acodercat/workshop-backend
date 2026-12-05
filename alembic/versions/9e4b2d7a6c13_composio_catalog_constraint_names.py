"""connector catalog: Composio constraints named and worded like their peers

``7c3e9a51d2f4`` left the catalog's one-entry-per-app constraint under
Postgres's default name (``…_key``), where every other uniqueness here is
``uq_…``, and worded the catalog's one-source CHECK differently from the
user row's identical rule. Renamed and reworded; neither changes what is
allowed, so no row is touched either way.

Revision ID: 9e4b2d7a6c13
Revises: 7c3e9a51d2f4
Create Date: 2026-12-05 23:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "9e4b2d7a6c13"
down_revision: str | Sequence[str] | None = "7c3e9a51d2f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ONE_SOURCE = "ck_mcp_server_catalog_one_source"
_SAME_AUTH = " AND (composio_toolkit IS NULL) = (auth_type <> 'COMPOSIO')"


def _reword_one_source(source_rule: str) -> None:
    op.drop_constraint(_ONE_SOURCE, "mcp_server_catalog", type_="check")
    op.create_check_constraint(_ONE_SOURCE, "mcp_server_catalog", source_rule + _SAME_AUTH)


def upgrade() -> None:
    op.execute(
        "ALTER TABLE mcp_server_catalog RENAME CONSTRAINT"
        " mcp_server_catalog_composio_toolkit_key TO uq_mcp_server_catalog_composio_toolkit"
    )
    _reword_one_source("(url IS NULL) <> (composio_toolkit IS NULL)")


def downgrade() -> None:
    _reword_one_source("(composio_toolkit IS NULL) = (url IS NOT NULL)")
    op.execute(
        "ALTER TABLE mcp_server_catalog RENAME CONSTRAINT"
        " uq_mcp_server_catalog_composio_toolkit TO mcp_server_catalog_composio_toolkit_key"
    )
