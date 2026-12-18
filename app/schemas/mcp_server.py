"""Schemas for the /api/connectors surface (user-created MCP Connectors)."""

import re
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.models.mcp_server import MCPServerAuthType
from app.services.connector.url_identity import normalize_connector_url

# A field name is a token (RFC 9110 §5.6.2).
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

# Fields that frame or route the request rather than authenticate it. The HTTP
# client sets them; a Connector that overrode them would be speaking for it.
_RESERVED_HEADER_NAMES = frozenset(
    {"host", "connection", "content-length", "transfer-encoding", "te", "upgrade", "keep-alive"}
)


def _require_auth_credentials(
    auth_type: MCPServerAuthType,
    credential: str | None,
    header_name: str | None,
) -> None:
    """Enforce the credential a given auth type needs, in a form it can be sent in.

    BEARER needs a ``credential`` (the token); HEADER needs both ``header_name``
    and ``credential`` (the value); NONE / OAUTH need neither. COMPOSIO is
    not the client's to choose: such a Connector is added from its catalog
    entry, and an existing one cannot become one. Shared by the create and
    update validators so the two can't drift.

    Either way the credential goes out in a header, so it must be one the HTTP
    client can send: printable ASCII, no surrounding spaces. It refuses anything
    else only when it sends — a line break with the secret quoted in its error,
    which put it in our logs; a zero-width space pasted along with a key as an
    encoding error that reads as an unreachable server.
    """
    if auth_type == MCPServerAuthType.COMPOSIO:
        raise ValueError("COMPOSIO Connectors are added from the catalog only.")
    if auth_type == MCPServerAuthType.BEARER and not credential:
        raise ValueError("BEARER auth requires a credential (token).")
    if auth_type == MCPServerAuthType.HEADER:
        if not (credential and header_name):
            raise ValueError("HEADER auth requires header_name and credential.")
        if not _HEADER_NAME.fullmatch(header_name) or header_name.lower() in _RESERVED_HEADER_NAMES:
            raise ValueError("header_name is not a header a Connector may set.")
    if credential and (
        credential != credential.strip() or not all(" " <= c <= "~" for c in credential)
    ):
        raise ValueError("credential must be printable ASCII with no surrounding spaces.")


# What the user can switch off — MCP caps tool names at 128 characters, and the
# list is bounded so a PATCH can't push an unbounded blob into the JSONB column.
# Both sit well above any real server; the largest published catalogues are a
# few dozen tools. They also bound what the probe bothers to store a preview of,
# since a tool outside them could never be switched off (see ``probe.py``).
MAX_TOOL_NAME_LEN = 128
MAX_DISABLED_TOOLS = 256
ToolName = Annotated[str, Field(min_length=1, max_length=MAX_TOOL_NAME_LEN)]

# Every URL that reaches a column goes through here, so the two spellings of
# one endpoint cannot become two Connectors — see ``url_identity``. On the
# type rather than at the five call sites that write one, which is five
# chances to forget.
# The bounds sit *after* the normalizer so they judge what will be stored:
# ``"   "`` clears ``min_length=1`` as written and is nothing once canonical,
# and a URL only over the limit because of a ``:443`` should not be refused.
ConnectorEndpointUrl = Annotated[
    str,
    AfterValidator(normalize_connector_url),
    Field(min_length=1, max_length=2048),
]


class ConnectorIcon(BaseModel):
    """One icon a server advertises for itself (SEP-973).

    Sanitized at probe time (``probe._usable_icons``) rather than validated here:
    by the time it reaches this model the scheme has already been checked and the
    fields copied by name, so this is a shape declaration and nothing more.

    ``sizes`` is the spec's own form — a list of ``"48x48"`` strings, or
    ``["any"]`` for something scalable — and ``theme`` says which colour scheme
    the icon's background suits. Both are what let the client hand the choice to
    the browser instead of making it.
    """

    src: str
    mime_type: str | None = None
    sizes: list[str] | None = None
    theme: str | None = None


class ConnectorTool(BaseModel):
    """One tool of a Connector, as the connectors page lists it.

    ``name`` is the server's own, the one ``disabled_tools`` holds.
    ``title`` is set only for an official Connector's tool with display copy
    (``services/connector/tool_copy.py``), and ``description`` is then that
    copy's too; otherwise ``description`` is the server's.
    """

    name: str
    title: str | None = None
    description: str


class ConnectorResponse(BaseModel):
    """A Connector as returned to the client. Never exposes the credential."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    # Exactly one of the two: a remote MCP server's endpoint, or the Composio
    # app (``googledrive``, ``slack``, …) the tools come from — which the
    # client shows in place of a host.
    url: str | None
    composio_toolkit: str | None = None
    auth_type: str
    tool_count: int
    tools_preview: list[ConnectorTool] | None
    # The server's own ``serverInfo.description`` (MCP) from the last probe. What
    # the client shows for a custom Connector; it prefers a catalog entry's
    # curated description when there is one. None when the server advertised none.
    description: str | None = None
    # The icons the server advertises for itself (SEP-973), all of them, in the
    # order offered. Distinct from the catalog entry's curated ``icon_url``,
    # which the client prefers when there is one; these are what the server says
    # about itself, and the client chooses among them by pixel density and
    # colour scheme.
    advertised_icons: list[ConnectorIcon] = Field(default_factory=list)
    # Bare server-side names the user switched off. Same name as the column on
    # purpose, like ``oauth_reauthorization_required`` below.
    disabled_tools: list[ToolName] = Field(default_factory=list)
    # Whether the agent may browse and read what this server holds at a URI.
    # Separate from ``disabled_tools`` because that switches off tools the
    # *server* publishes, and resource access is not one of those. Same naming
    # rule as the flags below.
    resources_enabled: bool = False
    # Whether the Connector is usable at all — what a session's switch can
    # turn on. Which sessions get its tools is their own configuration.
    # Disconnecting an OAuth Connector gives its grant up (reconnecting means
    # authorizing again); other auth types keep the credential the user typed.
    connected: bool
    # The provider's verdict, not the user's: the stored OAuth grant stopped
    # working and only a fresh authorization fixes it. Orthogonal to
    # ``connected``, so the card can stay on the page with a reconnect badge.
    # Same name as the column on purpose — ``model_validate`` maps by attribute,
    # so a renamed field here would silently serialize as ``false``.
    oauth_reauthorization_required: bool = False
    # Its sibling: the last turn that tried could not reach the server at all.
    # The only health signal a non-OAuth Connector has, since the flag above is
    # a verdict on an OAuth grant. Same naming rule applies.
    last_connect_failed: bool = False
    # True unless this is an OAuth or Composio connector still awaiting
    # authorization. Set by the endpoint layer (the ORM has no such column).
    authorized: bool = True
    # The catalog entry this was connected from, else None. The client joins
    # the catalog on it to tell an already-connected entry from one on offer.
    catalog_id: int | None = None
    created_at: datetime
    updated_at: datetime


class ConnectorCatalogEntryResponse(BaseModel):
    """One official Connector offered in the catalog (a template).

    Operator-side columns (``published``, ``sort_order``) stay server-side: the
    client only ever sees entries it is allowed to add.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    # As on ``ConnectorResponse``: an endpoint or a Composio app.
    url: str | None
    composio_toolkit: str | None
    auth_type: str
    description: str | None
    icon_url: str | None
    # The tab this entry browses under; ``None`` is uncategorised, and so
    # is an id the client cannot resolve. The id alone, never the name —
    # ``list_skill_categories`` explains why.
    category_id: int | None


class ConnectorCategoryResponse(BaseModel):
    """One tab on the connectors page, already localized.

    Its own class rather than one shared with the skills taxonomy's, for
    the reason the tables are separate: a generated client should not be
    able to hand an id from one to an endpoint expecting the other.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    #: Resolved for the request locale. ``name_i18n`` never leaves the
    #: backend — the client renders this string as-is.
    name: str


class _ConnectorAuthFields(BaseModel):
    """Shared auth fields + their cross-field validation.

    BEARER needs a ``credential`` (the token); HEADER needs both
    ``header_name`` and ``credential`` (the value); NONE needs neither.
    """

    auth_type: MCPServerAuthType = MCPServerAuthType.NONE
    credential: str | None = Field(default=None, max_length=8192)
    header_name: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def _auth_fields_consistent(self) -> "_ConnectorAuthFields":
        _require_auth_credentials(self.auth_type, self.credential, self.header_name)
        return self


class ConnectorCreate(_ConnectorAuthFields):
    """A Connector is created from exactly one of two sources.

    - **Catalog**: ``catalog_id``, plus ``credential`` when the entry's auth
      needs the user's own token (the endpoint enforces that against the
      entry). Every other field is copied from the official entry, so sending
      one alongside is rejected rather than silently ignored (same footgun
      :class:`ConnectorUpdate` guards).
    - **Custom**: ``name`` + ``url`` (+ the auth fields above).
    """

    catalog_id: int | None = None
    name: str | None = Field(default=None, min_length=1, max_length=64)
    url: ConnectorEndpointUrl | None = None
    # OAuth (auth_type=OAUTH) — all optional. With no client_id we use Dynamic
    # Client Registration; provide id/secret for servers that don't support it.
    oauth_client_id: str | None = Field(default=None, max_length=512)
    oauth_client_secret: str | None = Field(default=None, max_length=2048)
    oauth_scope: str | None = Field(default=None, max_length=1024)

    def require_url(self) -> str:
        """The URL, which :meth:`_exactly_one_source` guarantees without a catalog.

        A method rather than a bare attribute read, so the guarantee the
        validator establishes travels with the value instead of being
        re-derived — or quietly assumed — at each call site.
        """
        if self.url is None:
            raise AssertionError(
                "unreachable: _exactly_one_source requires a url without a catalog_id"
            )
        return self.url

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "ConnectorCreate":
        if self.catalog_id is None:
            if not (self.name and self.url):
                raise ValueError("name and url are required without a catalog_id.")
            return self

        # ``auth_type`` carries a NONE default, so "absent" and "explicitly NONE"
        # are indistinguishable — treat NONE as absent rather than inventing a
        # sentinel for a field the catalog owns anyway.
        conflicting = [
            field
            for field, value in (
                ("name", self.name),
                ("url", self.url),
                ("header_name", self.header_name),
                ("oauth_client_id", self.oauth_client_id),
                ("oauth_client_secret", self.oauth_client_secret),
                ("oauth_scope", self.oauth_scope),
            )
            if value is not None
        ]
        if self.auth_type != MCPServerAuthType.NONE:
            conflicting.append("auth_type")
        if conflicting:
            raise ValueError(
                "catalog_id defines the connector; remove " + ", ".join(sorted(conflicting)) + "."
            )
        return self


class ConnectionTestRequest(_ConnectorAuthFields):
    url: ConnectorEndpointUrl


class ConnectorAuthorizationResponse(BaseModel):
    """The provider authorization URL the browser should be sent to."""

    authorization_url: str


class OAuthCallbackRequest(BaseModel):
    """The provider's callback params, forwarded server-side by the frontend."""

    code: str
    state: str
    #: RFC 9207 issuer identifier, when the authorization server sends one.
    #: Optional on the wire because plenty do not; whether its absence is
    #: fatal is decided by what the server advertised (see
    #: :func:`~app.services.mcp.oauth.require_matching_issuer`).
    iss: str | None = None


class ConnectionTestResponse(BaseModel):
    server_name: str
    tools: list[dict[str, str]]


class ConnectorUpdate(BaseModel):
    """Partial update. Auth is edited as a whole (auth_type + its credential)
    so validation stays coherent; omit all three to leave auth unchanged."""

    name: str | None = Field(default=None, min_length=1, max_length=64)
    url: ConnectorEndpointUrl | None = None
    auth_type: MCPServerAuthType | None = None
    credential: str | None = Field(default=None, max_length=8192)
    header_name: str | None = Field(default=None, max_length=128)
    connected: bool | None = None
    # Replaces the switched-off set wholesale — the client always holds the full
    # list, so a merge would only add a way for two tabs to disagree. Names the
    # server no longer exposes are accepted and simply never match.
    disabled_tools: list[ToolName] | None = Field(
        default=None,
        max_length=MAX_DISABLED_TOOLS,
    )
    # Only ever set from here. Creating a Connector cannot: ``ConnectorCreate``
    # does not declare it, so turning resource access on is always a second,
    # deliberate act rather than something a create body could carry in.
    resources_enabled: bool | None = None

    @model_validator(mode="after")
    def _auth_fields_consistent(self) -> "ConnectorUpdate":
        # Auth is edited as a whole: changing the credential requires resending
        # auth_type, otherwise the credential would be silently ignored (the
        # endpoint only re-encrypts when auth_type changes). Reject that footgun.
        if self.auth_type is None:
            if self.credential is not None or self.header_name is not None:
                raise ValueError("To change credentials, include auth_type.")
            return self
        _require_auth_credentials(self.auth_type, self.credential, self.header_name)
        return self
