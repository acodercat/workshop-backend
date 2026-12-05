"""connector: the Composio user an app's grant was made under

The worker opened an app Connector's session under a user id it rebuilt
from a prefix shared with the backend by convention only. The backend now
writes the id beside the grant, as it already does for a mailbox
(``mail_account.external_user_id``), and a CHECK keeps the two together.

A row holding a grant gets the id it was made under — the prefix of
:func:`app.services.composio.composio_user_id` at the time of writing —
so the CHECK holds for rows already authorized.

Revision ID: 3d8f1b6e2a90
Revises: 9e4b2d7a6c13
Create Date: 2026-12-06 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3d8f1b6e2a90"
down_revision: str | Sequence[str] | None = "9e4b2d7a6c13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK = "ck_mcp_server_composio_grant"


def upgrade() -> None:
    op.add_column("mcp_server", sa.Column("composio_user_id", sa.String(length=255), nullable=True))
    op.execute(
        "UPDATE mcp_server SET composio_user_id = 'hkgai-office:' || user_id"
        " WHERE composio_account_id IS NOT NULL"
    )
    op.create_check_constraint(
        _CHECK, "mcp_server", "(composio_account_id IS NULL) = (composio_user_id IS NULL)"
    )


def downgrade() -> None:
    op.drop_constraint(_CHECK, "mcp_server", type_="check")
    op.drop_column("mcp_server", "composio_user_id")
