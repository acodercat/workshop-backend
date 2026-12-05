"""This deployment's Composio: the project key, and the name each user's
grants are made under — shared by every feature that stands on Composio:
mailboxes (:mod:`app.services.mail`) and the Composio app Connectors
(:mod:`app.services.connector.composio`), which grant access through one
flow (:mod:`app.services.composio_grants`).

Each accessor is None without ``composio_api_key``; the features standing
on them then offer nothing. A feature that runs tools pins their versions
on a client of its own
(:func:`~app.integrations.composio.client.pinned_composio`); the client
here only manages grants, which carry no version.
"""

from functools import lru_cache

from composio import Composio

from app.integrations.composio.accounts import ComposioAccounts
from app.integrations.composio.toolkits import ComposioToolkits
from config import settings


@lru_cache(maxsize=1)
def composio_client() -> Composio | None:
    """The SDK client, unpinned: for grants, not for running tools."""
    if not settings.composio_api_key:
        return None
    return Composio(api_key=settings.composio_api_key)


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
