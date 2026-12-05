"""Connectors whose tools come from a Composio app: authorizing one, and
listing what it may do.

Authorizing takes two requests around a visit to the app's consent page,
like a mailbox's (:mod:`app.services.mail.accounts`).
:func:`begin_authorization` starts a grant and remembers, in Redis, which
one this Connector is waiting for; :func:`finish_authorization`, called
when the user comes back, takes it, reads it back and lists the app's tools.
Nothing the browser brings back is trusted: the grant is the one this
Connector started last, and Composio is asked whose it is.

**Read-only.** An app's tools are listed here and only those Composio tags
read-only and not destructive are kept; that list is ``tools_preview``, and
the worker exposes nothing outside it. What an agent reads may have been
written by someone else, and must not be able to steer it into writing,
sending or deleting anything.

**No grant is left behind**, as with mailboxes: one that will not become
the Connector's is revoked here; one a change put out of use — replaced by
a re-authorization, or released by a disconnect or a delete — is revoked
after the change commits.
"""

import logging
from dataclasses import dataclass

import redis.asyncio as aioredis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import release_connection
from app.errors import (
    ConnectorAuthorizationExpiredError,
    ConnectorAuthorizationIncompleteError,
    ConnectorCatalogEntryNotFoundError,
    ConnectorUnreachableError,
    OAuthNotConfiguredError,
)
from app.integrations.composio.accounts import ComposioAccounts
from app.integrations.composio.client import ComposioUnavailableError
from app.integrations.composio.tools import AppTool, ComposioToolkits
from app.models.mcp_server import MCPServer
from app.models.mcp_server_catalog import MCPServerCatalogEntry
from app.services.composio import composio_accounts, composio_toolkits, composio_user_id
from app.services.mcp.authorization import Defer
from config import settings

logger = logging.getLogger(__name__)

# Longer than a user takes at a consent page; the same as a mailbox's.
_PENDING_TTL_SECONDS = 600
# A tool's description as the preview keeps it — the probe's bound.
_MAX_DESCRIPTION_CHARS = 500
# Every listed tool's schema enters the model's context on every step of a
# turn, so an app offers at most this many. Most apps fit whole (Drive has 40
# read-only tools); past it — GitHub has 693, Jira 115, Slack 72 — only the
# ones Composio marks important are kept, a set chosen for being the useful
# core rather than the first N of an arbitrary order. Well under
# ``MAX_DISABLED_TOOLS``, so the user can still switch off any of them.
_MAX_APP_TOOLS = 64


@dataclass(frozen=True)
class AppGrant:
    """A grant read back and found good, with what it lets the agent do."""

    account_id: str
    tools: list[dict[str, str]]


def offered() -> bool:
    """Whether this deployment offers Composio apps: it needs the key, and a
    page for the user to come back to — without one an authorization could
    be started and never finished."""
    return bool(settings.composio_api_key and settings.connector_authorization_return_url)


def _pending_key(connector_id: int) -> str:
    """The grant this Connector is waiting for. One per Connector: a second
    attempt replaces the first, so finishing takes the one started last."""
    return f"connector_composio_authorization:{connector_id}"


def _stored_account_id(stored: object) -> str | None:
    """An account id as Redis hands it back (see ``mail.accounts``)."""
    if stored is None:
        return None
    return stored.decode() if isinstance(stored, bytes) else str(stored)


def _services() -> tuple[ComposioAccounts, ComposioToolkits]:
    accounts, toolkits = composio_accounts(), composio_toolkits()
    if not offered() or accounts is None or toolkits is None:
        raise OAuthNotConfiguredError("Composio apps are not set up on this deployment")
    return accounts, toolkits


async def begin_authorization(db: AsyncSession, redis: aioredis.Redis, connector: MCPServer) -> str:
    """Start a grant for ``connector``'s app; returns the consent page to
    send the user to. An attempt this replaces is revoked: finished late in
    another tab, it would otherwise be a grant nothing names. Releases the
    connection.

    Raises:
        OAuthNotConfiguredError: Composio apps are not set up here.
        ConnectorCatalogEntryNotFoundError: the app is no longer in the
            catalog, which is where its auth config lives.
        ConnectorUnreachableError: Composio could not be reached.
    """
    accounts, _ = _services()
    # By app rather than by ``catalog_id``: an unpublished entry still
    # authorizes the Connectors already made from it, and the config is the
    # app's, not the entry's.
    auth_config_id = await db.scalar(
        select(MCPServerCatalogEntry.composio_auth_config_id).where(
            MCPServerCatalogEntry.composio_toolkit == connector.composio_toolkit
        )
    )
    if auth_config_id is None:
        raise ConnectorCatalogEntryNotFoundError(
            f"no catalog entry offers the Composio app {connector.composio_toolkit!r}"
        )
    connector_id, owner = connector.id, composio_user_id(connector.user_id)
    return_url = f"{settings.connector_authorization_return_url}?connector={connector_id}"
    await release_connection(db)
    try:
        link = await accounts.link(owner, auth_config_id, return_url)
    except ComposioUnavailableError as error:
        raise ConnectorUnreachableError(str(error)) from error
    superseded = _stored_account_id(
        await redis.set(
            _pending_key(connector_id), link.account_id, ex=_PENDING_TTL_SECONDS, get=True
        )
    )
    if superseded is not None:
        await revoke(superseded)
    return link.authorization_url


async def finish_authorization(
    db: AsyncSession, redis: aioredis.Redis, connector: MCPServer
) -> AppGrant:
    """Take the grant ``connector`` is waiting for, check it, and list the
    app's read-only tools. Writes nothing: the caller re-reads the row —
    the connection is released here — and records the grant with
    :func:`record_grant`.

    Raises:
        OAuthNotConfiguredError: Composio apps are not set up here.
        ConnectorAuthorizationExpiredError: no grant is in progress.
        ConnectorAuthorizationIncompleteError: the provider granted nothing.
        ConnectorUnreachableError: Composio could not be reached, or
            answered for someone else.
    """
    accounts, toolkits = _services()
    # Taken, not read: the same return replayed — a reload, a second tab —
    # finds nothing to finish.
    account_id = _stored_account_id(await redis.getdel(_pending_key(connector.id)))
    if account_id is None:
        raise ConnectorAuthorizationExpiredError("No authorization in progress")
    toolkit, owner = connector.composio_toolkit, composio_user_id(connector.user_id)
    assert toolkit is not None  # the endpoint only finishes Composio rows
    await release_connection(db)
    try:
        account = await accounts.read(account_id)
    except ComposioUnavailableError as error:
        await revoke(account_id)
        raise ConnectorUnreachableError(str(error)) from error
    if account.owner_id != owner:
        # The id came from this Connector's own ``begin``, so this is
        # Composio misbehaving, not the user — and the grant is not ours to
        # revoke.
        logger.error("Composio account %s is not under %s", account_id, owner)
        raise ConnectorUnreachableError("Composio answered for another user")
    if not account.active:
        await revoke(account_id)
        raise ConnectorAuthorizationIncompleteError("The provider did not grant access")
    try:
        tools = await toolkits.read_only_tools(toolkit)
    except ComposioUnavailableError as error:
        # Without the list the worker would expose nothing; a grant that
        # cannot be used yet is not kept.
        await revoke(account_id)
        raise ConnectorUnreachableError(str(error)) from error
    return AppGrant(account_id=account_id, tools=_preview(tools))


def record_grant(connector: MCPServer, grant: AppGrant) -> str | None:
    """Make ``grant`` the Connector's and connect it; returns the account it
    replaced, for the caller to revoke once this has committed."""
    replaced = connector.composio_account_id
    connector.composio_account_id = grant.account_id
    connector.connected = True
    # A new grant is what both flags were asking for.
    connector.oauth_reauthorization_required = False
    connector.last_connect_failed = False
    apply_tools(connector, grant.tools)
    return replaced if replaced != grant.account_id else None


async def list_tools(connector: MCPServer) -> list[dict[str, str]]:
    """The app's read-only tools as they stand now, for :func:`apply_tools`.

    Raises:
        OAuthNotConfiguredError: Composio apps are not set up here.
        ConnectorUnreachableError: Composio could not be reached.
    """
    _, toolkits = _services()
    assert connector.composio_toolkit is not None
    try:
        return _preview(await toolkits.read_only_tools(connector.composio_toolkit))
    except ComposioUnavailableError as error:
        raise ConnectorUnreachableError(str(error)) from error


def apply_tools(connector: MCPServer, tools: list[dict[str, str]]) -> None:
    """Make ``tools`` the Connector's preview — and so the worker's
    allowlist."""
    connector.tools_preview = tools
    connector.tool_count = len(tools)


async def release(redis: aioredis.Redis, connector: MCPServer, *, defer: Defer) -> None:
    """Give up the grant ``connector`` holds, and any it is waiting for. The
    revocations run through ``defer`` — after the response, so after the
    change commits. Inert for a Connector that is not a Composio app."""
    if connector.composio_toolkit is None:
        return
    pending = _stored_account_id(await redis.getdel(_pending_key(connector.id)))
    for account_id in (pending, connector.composio_account_id):
        if account_id is not None:
            defer(revoke, account_id)
    connector.composio_account_id = None


async def revoke(account_id: str) -> None:
    """Revoke a grant no Connector names. Best effort: an account left at
    Composio reads nothing of ours — no row names it, so no turn is handed
    it — and is logged for cleanup."""
    accounts = composio_accounts()
    if accounts is None:
        return
    try:
        await accounts.revoke(account_id)
    except ComposioUnavailableError as error:
        logger.warning("Could not revoke Composio account %s: %s", account_id, error)


def _preview(tools: list[AppTool]) -> list[dict[str, str]]:
    """``tools`` in ``tools_preview``'s shape — the probe's
    ``{"name", "description"}`` — all of them, or for an app with more than
    ``_MAX_APP_TOOLS`` only its important ones."""
    if len(tools) > _MAX_APP_TOOLS:
        tools = [tool for tool in tools if tool.important][:_MAX_APP_TOOLS]
    return [
        {"name": tool.slug, "description": tool.description[:_MAX_DESCRIPTION_CHARS]}
        for tool in tools
    ]
