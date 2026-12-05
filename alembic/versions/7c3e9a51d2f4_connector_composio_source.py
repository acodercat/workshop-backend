"""connector: a Composio app as a second source of tools

A Connector's tools came only from a remote MCP server at ``url``. Now they
may come from a Composio app instead, whose grant Composio holds:

- ``mcp_server_auth_type`` gains ``COMPOSIO``;
- ``mcp_server_catalog`` and ``mcp_server`` lose ``url NOT NULL`` and gain
  ``composio_toolkit``, plus the catalog's auth config and the user row's
  connected account;
- CHECKs keep each row exactly one source, and a uniqueness per user per
  app mirrors the one per user per URL.

The enum value is added in its own committed transaction: the CHECKs below
name it, and Postgres refuses to use a label added in a transaction still
open.

Downgrade restores the old type by swapping it (Postgres has no ``DROP
VALUE``), and refuses while any Composio row exists: dropping those rows
silently would delete users' Connectors, and they cannot be converted —
an app has no URL. Delete them first (``DELETE FROM mcp_server WHERE
auth_type = 'COMPOSIO'`` and the same on ``mcp_server_catalog``); their
grants then stay at Composio until revoked there.

Revision ID: 7c3e9a51d2f4
Revises: 5861ead1afc7
Create Date: 2026-12-05 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "7c3e9a51d2f4"
down_revision: str | Sequence[str] | None = "5861ead1afc7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_VALUES = ("NONE", "BEARER", "HEADER", "OAUTH")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE mcp_server_auth_type ADD VALUE IF NOT EXISTS 'COMPOSIO'")

    op.alter_column("mcp_server_catalog", "url", existing_type=sa.String(), nullable=True)
    op.add_column(
        "mcp_server_catalog", sa.Column("composio_toolkit", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "mcp_server_catalog",
        sa.Column("composio_auth_config_id", sa.String(length=64), nullable=True),
    )
    op.create_unique_constraint(
        "mcp_server_catalog_composio_toolkit_key", "mcp_server_catalog", ["composio_toolkit"]
    )
    op.create_check_constraint(
        "ck_mcp_server_catalog_composio_complete",
        "mcp_server_catalog",
        "(composio_toolkit IS NULL) = (composio_auth_config_id IS NULL)",
    )
    op.create_check_constraint(
        "ck_mcp_server_catalog_one_source",
        "mcp_server_catalog",
        "(composio_toolkit IS NULL) = (url IS NOT NULL)"
        " AND (composio_toolkit IS NULL) = (auth_type <> 'COMPOSIO')",
    )

    op.alter_column("mcp_server", "url", existing_type=sa.String(), nullable=True)
    op.add_column("mcp_server", sa.Column("composio_toolkit", sa.String(length=64), nullable=True))
    op.add_column(
        "mcp_server", sa.Column("composio_account_id", sa.String(length=255), nullable=True)
    )
    op.create_unique_constraint(
        "uq_mcp_server_user_id_composio_toolkit", "mcp_server", ["user_id", "composio_toolkit"]
    )
    op.create_check_constraint(
        "ck_mcp_server_one_source",
        "mcp_server",
        "(url IS NULL) <> (composio_toolkit IS NULL)"
        " AND (composio_toolkit IS NULL) = (auth_type <> 'COMPOSIO')",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM mcp_server WHERE auth_type = 'COMPOSIO')
               OR EXISTS (SELECT 1 FROM mcp_server_catalog WHERE auth_type = 'COMPOSIO') THEN
                RAISE EXCEPTION 'Composio Connectors exist; delete them before downgrading'
                    ' (see this revision''s docstring)';
            END IF;
        END $$
        """
    )

    op.drop_constraint("ck_mcp_server_one_source", "mcp_server", type_="check")
    op.drop_constraint("uq_mcp_server_user_id_composio_toolkit", "mcp_server", type_="unique")
    op.drop_column("mcp_server", "composio_account_id")
    op.drop_column("mcp_server", "composio_toolkit")
    op.alter_column("mcp_server", "url", existing_type=sa.String(), nullable=False)

    op.drop_constraint("ck_mcp_server_catalog_one_source", "mcp_server_catalog", type_="check")
    op.drop_constraint(
        "ck_mcp_server_catalog_composio_complete", "mcp_server_catalog", type_="check"
    )
    op.drop_constraint(
        "mcp_server_catalog_composio_toolkit_key", "mcp_server_catalog", type_="unique"
    )
    op.drop_column("mcp_server_catalog", "composio_auth_config_id")
    op.drop_column("mcp_server_catalog", "composio_toolkit")
    op.alter_column("mcp_server_catalog", "url", existing_type=sa.String(), nullable=False)

    # Swap the type for one without the label; no row holds it any more.
    op.execute("ALTER TYPE mcp_server_auth_type RENAME TO mcp_server_auth_type_old")
    labels = ", ".join(f"'{value}'" for value in _OLD_VALUES)
    op.execute(f"CREATE TYPE mcp_server_auth_type AS ENUM ({labels})")
    for table in ("mcp_server", "mcp_server_catalog"):
        op.execute(f"ALTER TABLE {table} ALTER COLUMN auth_type DROP DEFAULT")
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN auth_type TYPE mcp_server_auth_type"
            " USING auth_type::text::mcp_server_auth_type"
        )
        op.execute(f"ALTER TABLE {table} ALTER COLUMN auth_type SET DEFAULT 'NONE'")
    op.execute("DROP TYPE mcp_server_auth_type_old")
