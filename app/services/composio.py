"""This deployment's Composio: one client on the project key, shared by
mailboxes (:mod:`app.services.mail`) and the Composio app Connectors
(:mod:`app.services.connector.composio`).

Each is None without ``composio_api_key``; the features standing on them
then offer nothing.
"""

from functools import lru_cache

from composio import Composio

from app.integrations.composio.accounts import ComposioAccounts
from app.integrations.composio.client import pinned_composio
from app.integrations.composio.tools import ComposioToolkits
from app.integrations.mail.composio import TOOLKIT_VERSIONS
from config import settings


@lru_cache(maxsize=1)
def composio_client() -> Composio | None:
    """The SDK client. Pinned at the mail toolkits' versions: the outbox is
    the only caller here that runs tools — the rest only manage grants,
    which carry no version."""
    if not settings.composio_api_key:
        return None
    return pinned_composio(settings.composio_api_key, TOOLKIT_VERSIONS)


def composio_accounts() -> ComposioAccounts | None:
    """Connected accounts on the shared client."""
    client = composio_client()
    return None if client is None else ComposioAccounts(client)


def composio_toolkits() -> ComposioToolkits | None:
    """Composio's description of its apps, on the project key."""
    if not settings.composio_api_key:
        return None
    return ComposioToolkits(settings.composio_api_key)


# What a user's grants are made under at Composio: this prefix and their user
# id. The local and server deployments share one database, and so one set of
# user ids — sharing one Composio project is safe because of that, and only
# because of that.
_USER_PREFIX = "hkgai-office"


def composio_user_id(user_id: int) -> str:
    """The name a user's grants are made under at Composio — for every
    feature, so one user is one Composio user."""
    return f"{_USER_PREFIX}:{user_id}"
