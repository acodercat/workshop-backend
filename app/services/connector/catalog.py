"""The official Connector catalog: its entries, and how one becomes a
user's Connector.

Two sides of ``mcp_server_catalog``. The customer surface reads what is
published and instantiates an entry. The console and the operator script
manage the entries through :func:`create_entry` and :func:`update_entry`,
which hold the rules an entry keeps whoever writes it — one entry per URL
or Composio app, a category that exists, no locale map outliving the text it translated,
and nothing that only OAuth uses on an entry that is not OAUTH. Neither
commits: the console and the script each own their transaction.

Instantiating **copies** the template onto a new user-owned ``mcp_server`` row
rather than referencing it live. That is what keeps a Connector working after
its catalog entry is edited or retired, and what lets every existing per-user
path (authorize, the worker's grant renewal, the ``connected`` toggle, delete)
stay untouched.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    CategoryNotFoundError,
    ConnectorCatalogAppRefusedError,
    ConnectorCatalogCredentialError,
    ConnectorCatalogEntryNotFoundError,
    ConnectorCatalogSourceFixedError,
    ConnectorCatalogUrlTakenError,
)
from app.integrations.mail.composio import MAIL_TOOLKITS
from app.models.connector_category import ConnectorCategory
from app.models.mcp_server import MCPServer, MCPServerAuthType
from app.models.mcp_server_catalog import MCPServerCatalogEntry
from app.services import localized_text
from app.services.connector import composio

#: The auth types an official remote-server entry can be added with. HEADER is
#: excluded: its header *name* is template-level and the catalog has no column
#: for it. COMPOSIO is not among them because it is no remote server's: an app
#: entry is made by :func:`create_composio_entry`, which needs Composio.
INSTANTIABLE_AUTH_TYPES = frozenset(
    {MCPServerAuthType.NONE, MCPServerAuthType.OAUTH, MCPServerAuthType.BEARER}
)

#: The instantiable types whose entry needs a secret the *user* supplies at add
#: time. The catalog itself still holds none — see :func:`build_connector`.
CREDENTIAL_AUTH_TYPES = frozenset({MCPServerAuthType.BEARER})

#: Each canonical column beside the locale map that shadows it. Editing
#: one without clearing the other is the bug this pairing exists to make
#: hard to reintroduce — see :func:`update_entry`.
_LOCALIZED_FIELDS = (("name", "name_i18n"), ("description", "description_i18n"))


async def create_entry(
    db: AsyncSession,
    *,
    name: str,
    url: str,
    auth_type: MCPServerAuthType,
    description: str | None = None,
    icon_url: str | None = None,
    oauth_scope: str | None = None,
    published: bool = False,
    sort_order: int = 0,
    category_id: int | None = None,
    name_i18n: dict[str, str] | None = None,
    description_i18n: dict[str, str] | None = None,
) -> MCPServerCatalogEntry:
    """Add a catalog entry and flush it, so it has its id.

    Unpublished unless said otherwise, so an operator can check the URL and
    icon render before users see it. A scope given for an entry that is not
    OAUTH is not stored: see :func:`update_entry` for why none may sit
    there. Raises
    :class:`ConnectorCatalogUrlTakenError` for a URL the catalog already
    offers and :class:`CategoryNotFoundError` for a category it does not
    hold.
    """
    await _assert_url_free(db, url)
    await _assert_category_exists(db, category_id)
    entry = MCPServerCatalogEntry(
        name=name,
        name_i18n=name_i18n,
        url=url,
        auth_type=auth_type,
        description=description,
        description_i18n=description_i18n,
        icon_url=icon_url,
        oauth_scope=oauth_scope if auth_type is MCPServerAuthType.OAUTH else None,
        published=published,
        sort_order=sort_order,
        category_id=category_id,
    )
    db.add(entry)
    await db.flush()
    return entry


async def create_composio_entry(
    db: AsyncSession,
    *,
    name: str,
    toolkit: str,
    auth_config_id: str,
    description: str | None = None,
    icon_url: str | None = None,
    sort_order: int = 0,
    category_id: int | None = None,
    name_i18n: dict[str, str] | None = None,
    description_i18n: dict[str, str] | None = None,
) -> MCPServerCatalogEntry:
    """Add a Composio app's entry, unpublished, and flush it.

    ``auth_config_id`` is the Composio auth config users consent through,
    created beforehand (``scripts/manage_connector_catalog.py add-composio``
    does both). Raises what :func:`assert_toolkit_offerable` does — check
    with it before creating the config, which would otherwise be left
    unused — and :class:`CategoryNotFoundError` for a category it does not
    hold.
    """
    await assert_toolkit_offerable(db, toolkit)
    await _assert_category_exists(db, category_id)
    entry = MCPServerCatalogEntry(
        name=name,
        name_i18n=name_i18n,
        url=None,
        composio_toolkit=toolkit,
        composio_auth_config_id=auth_config_id,
        auth_type=MCPServerAuthType.COMPOSIO,
        description=description,
        description_i18n=description_i18n,
        icon_url=icon_url,
        published=False,
        sort_order=sort_order,
        category_id=category_id,
    )
    db.add(entry)
    await db.flush()
    return entry


async def update_entry(
    db: AsyncSession, entry: MCPServerCatalogEntry, fields: Mapping[str, Any]
) -> dict[str, Any]:
    """Write *fields* onto *entry*, and clear what the edit leaves stale.

    Returns what it discarded that the edit cannot put back — a locale map,
    the pre-registered app's client id — each with the value it held. This
    deployment keeps no operator trail, so once cleared they are gone for
    good. The secret goes with its client id and is never returned. A
    cleared scope is not among them: it is a column the edit sets, and
    reads as one afterwards.

    Editing the URL can collide: the URL is the entry's identity and it is
    editable, so this checks the same thing :func:`create_entry` does.

    **A scope is meaningless without OAuth**, and a caller's update cannot
    express "clear this" — ``None`` there means "leave alone" — so the
    invariant is kept here rather than asked of the caller. Left behind it
    would reappear the day someone switches the entry back to OAUTH, and be
    copied onto every Connector made from it in between.

    **So is the platform's pre-registered OAuth app**, and it goes the same
    way for a stronger reason: it is a client secret, and one kept on an
    entry that cannot use it is a credential nobody is watching. An entry
    switched back to OAUTH registers dynamically until an operator seeds
    the app again (``scripts/manage_connector_catalog.py set-oauth-client``).

    **Clearing a locale map is not optional** — see the invalidation rule
    in :mod:`app.services.localized_text`. Left behind it would be
    invisible: the public catalog would keep serving the old text,
    :func:`build_connector` would copy it onto every Connector created
    afterwards, and the console shows the canonical column, so the operator
    would see the edit take effect. Cleared whole rather than per-locale
    because the console can neither show nor edit these maps: a translation
    of the superseded text would be a divergence an operator has no way to
    discover.
    """
    url = fields.get("url")
    # The edit schema admits no COMPOSIO auth type, so any auth type asked
    # for is another one.
    if entry.composio_toolkit is not None and (
        url is not None or fields.get("auth_type") is not None
    ):
        raise ConnectorCatalogSourceFixedError(
            f"{entry.name!r} is a Composio app: it takes no URL and no other auth type"
        )
    if url is not None and url != entry.url:
        await _assert_url_free(db, url)
    await _assert_category_exists(db, fields.get("category_id"))

    reworded = [
        locale_map
        for column, locale_map in _LOCALIZED_FIELDS
        if column in fields and fields[column] != getattr(entry, column)
    ]

    for column, value in fields.items():
        setattr(entry, column, value)

    discarded: dict[str, Any] = {}
    if entry.auth_type is not MCPServerAuthType.OAUTH:
        entry.oauth_scope = None
        if entry.oauth_client_id is not None:
            discarded["oauth_client_id"] = entry.oauth_client_id
            entry.oauth_client_id = None
            entry.oauth_client_secret_encrypted = None
    for locale_map in reworded:
        stale = getattr(entry, locale_map)
        if stale is not None:
            discarded[locale_map] = stale
            setattr(entry, locale_map, None)
    return discarded


async def list_published(db: AsyncSession) -> list[MCPServerCatalogEntry]:
    """Every entry offered in the catalog, in display order.

    Unpublished entries are invisible here but keep their rows, so Connectors
    already instantiated from them retain their ``catalog_id``. So are
    Composio apps on a deployment not set up for them.
    """
    stmt = (
        _offered()
        .where(MCPServerCatalogEntry.published.is_(True))
        .order_by(MCPServerCatalogEntry.sort_order, MCPServerCatalogEntry.id)
    )
    result = await db.execute(stmt)
    return list(result.scalars())


async def get_published_entry(
    db: AsyncSession,
    catalog_id: int,
) -> MCPServerCatalogEntry:
    """One entry the caller is allowed to add.

    Unpublished reads as missing on purpose: an unlisted entry must not be
    addable by id just because the id leaked from an earlier listing. The
    same for a Composio app this deployment cannot authorize.
    """
    stmt = _offered().where(
        MCPServerCatalogEntry.id == catalog_id,
        MCPServerCatalogEntry.published.is_(True),
    )
    result = await db.execute(stmt)
    entry = result.scalar_one_or_none()
    if entry is None:
        raise ConnectorCatalogEntryNotFoundError(f"catalog entry {catalog_id} is not available")
    return entry


def _offered() -> Select[tuple[MCPServerCatalogEntry]]:
    """Entries this deployment can offer, published or not."""
    stmt = select(MCPServerCatalogEntry)
    if not composio.offered():
        stmt = stmt.where(MCPServerCatalogEntry.composio_toolkit.is_(None))
    return stmt


def build_connector(
    entry: MCPServerCatalogEntry,
    user_id: int,
    locale: str,
    *,
    encrypted_credential: str | None = None,
) -> MCPServer:
    """An unsaved user-owned Connector copied from *entry*.

    The name is copied in *locale* — whichever the user was reading when they
    added it. The copy is a snapshot from then on: the row is theirs, free to
    rename, and never re-derived from the catalog, so switching the UI
    language later leaves it alone. Copying the canonical name instead would
    hand an English reader a Chinese one for a Connector they added from an
    English card.

    The catalog never holds a per-user secret. OAUTH entries get theirs from
    the authorize flow; a :data:`CREDENTIAL_AUTH_TYPES` entry (BEARER) gets
    the user's own token here, as *encrypted_credential* supplied by the add
    request — required for such an entry and refused for any other, so a
    mismatch fails at add time rather than 401ing on every tool call. What an
    entry *may* carry is the platform's own pre-registered OAuth app
    (``oauth_client_id`` + encrypted secret, for providers without DCR/CIMD) —
    one app shared by every user, not a credential, applied by the add
    endpoint at client registration rather than copied here.

    A Composio app's Connector starts disconnected, like OAuth's: the grant
    comes from authorizing it.
    """
    if entry.composio_toolkit is not None:
        if encrypted_credential is not None:
            raise ConnectorCatalogCredentialError(f"catalog entry {entry.id} takes no credential")
        return MCPServer(
            user_id=user_id,
            catalog_id=entry.id,
            name=localized_text.resolve(entry.name, entry.name_i18n, locale),
            composio_toolkit=entry.composio_toolkit,
            auth_type=MCPServerAuthType.COMPOSIO,
            connected=False,
            tool_count=0,
        )
    if entry.auth_type not in INSTANTIABLE_AUTH_TYPES:
        raise ConnectorCatalogEntryNotFoundError(
            f"catalog entry {entry.id} declares {entry.auth_type.value} auth, "
            f"which the catalog cannot offer"
        )
    takes_credential = entry.auth_type in CREDENTIAL_AUTH_TYPES
    if takes_credential and encrypted_credential is None:
        raise ConnectorCatalogCredentialError(
            f"catalog entry {entry.id} requires your {entry.auth_type.value} credential to be added"
        )
    if not takes_credential and encrypted_credential is not None:
        raise ConnectorCatalogCredentialError(f"catalog entry {entry.id} takes no credential")
    return MCPServer(
        user_id=user_id,
        catalog_id=entry.id,
        name=localized_text.resolve(entry.name, entry.name_i18n, locale),
        url=entry.url,
        auth_type=entry.auth_type,
        oauth_scope=entry.oauth_scope,
        encrypted_credential=encrypted_credential,
        # OAUTH starts inactive until authorized — same rule as a hand-added
        # OAuth Connector.
        connected=entry.auth_type != MCPServerAuthType.OAUTH,
        tool_count=0,
    )


async def _assert_url_free(db: AsyncSession, url: str) -> None:
    """Refuse a URL the catalog already offers.

    Checked here rather than left to the unique constraint so the operator
    gets a named 409 instead of an ``IntegrityError`` surfacing as a 500.
    The constraint is still the thing that makes it true under a race; this
    is the readable path.
    """
    if await db.scalar(select(MCPServerCatalogEntry.id).where(MCPServerCatalogEntry.url == url)):
        raise ConnectorCatalogUrlTakenError(f"The catalog already offers {url}.")


async def assert_toolkit_offerable(db: AsyncSession, toolkit: str) -> None:
    """Refuse a Composio app the catalog must not offer: one it already
    offers — the same check as :func:`_assert_url_free`, for the other
    source — or a mail toolkit. Gmail and Outlook are mailboxes: as a
    Connector their raw tools would reach the agent without the worker
    wrapping mail as untrusted data, and their send tools without the
    user's click."""
    if toolkit in MAIL_TOOLKITS:
        raise ConnectorCatalogAppRefusedError(
            f"{toolkit!r} is a mailbox: connect it under mail accounts, not as a Connector."
        )
    if await db.scalar(
        select(MCPServerCatalogEntry.id).where(MCPServerCatalogEntry.composio_toolkit == toolkit)
    ):
        raise ConnectorCatalogUrlTakenError(f"The catalog already offers the app {toolkit!r}.")


async def _assert_category_exists(db: AsyncSession, category_id: int | None) -> None:
    """Refuse a category the taxonomy does not hold.

    The foreign key makes it true; this makes it readable, and raises
    before anything is written.

    ``None`` is the uncategorised state, not a missing row, and passes.
    """
    if category_id is not None and await db.get(ConnectorCategory, category_id) is None:
        raise CategoryNotFoundError(f"No connector category with id {category_id}.")
