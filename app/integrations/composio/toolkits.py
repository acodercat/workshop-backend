"""What an app (a Composio *toolkit*) offers: its tools as Composio
describes them, and its logo.

Plain REST rather than the SDK: the SDK's tool listing neither filters by
tag nor pages, and an app such as GitHub has hundreds of read-only tools
past its first page. Async, so nothing here needs a worker thread.

Tools are listed at Composio's latest version — the one an agent's session
runs them at, since a session takes no version of its own.

Reports and decides nothing: which tools an app may offer an agent is the
caller's policy (:mod:`app.services.connector.composio`).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app.integrations.composio.client import ComposioUnavailableError

_BASE_URL = "https://backend.composio.dev"
# Ample for one listing page; the whole listing is a handful of pages.
_TIMEOUT_SECONDS = 30.0
# The most Composio returns in one page.
_PAGE_SIZE = 1000
# Backstop against a listing whose cursor never ends. The largest app
# (GitHub) fits one page with the read-only filter and a few without.
_MAX_PAGES = 20
# Composio's tags on a tool. The first two follow MCP's annotations: one
# that only reads, one that destroys. The third marks what Composio counts
# among an app's essentials.
_READ_ONLY = "readOnlyHint"
_DESTRUCTIVE = "destructiveHint"
_IMPORTANT = "important"


@dataclass(frozen=True)
class AppTool:
    """One of an app's tools, as Composio describes it."""

    # The tool's name over MCP, e.g. ``GITHUB_GET_A_PULL_REQUEST``.
    slug: str
    description: str
    read_only: bool
    destructive: bool
    deprecated: bool
    important: bool


class ComposioToolkits:
    """Composio's description of its apps, on the project ``api_key``.
    Every method may raise
    :class:`~app.integrations.composio.client.ComposioUnavailableError`.

    ``transport`` is for tests.
    """

    def __init__(self, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None):
        self._api_key = api_key
        self._transport = transport

    async def tools(self, toolkit: str, *, read_only: bool = False) -> list[AppTool]:
        """``toolkit``'s tools, in Composio's order. ``read_only`` narrows
        the listing to tools tagged read-only at Composio's end — a filter
        on what is fetched, not a promise about each tool, which the caller
        still judges."""
        tools: list[AppTool] = []
        cursor: str | None = None
        async with self._http() as http:
            for _ in range(_MAX_PAGES):
                params: dict[str, Any] = {
                    "toolkit_slug": toolkit,
                    "limit": _PAGE_SIZE,
                    "toolkit_versions": "latest",
                }
                if read_only:
                    params["tags"] = _READ_ONLY
                if cursor is not None:
                    params["cursor"] = cursor
                page = await self._get(http, "/api/v3/tools", params)
                tools.extend(_parsed(page.get("items")))
                cursor = page.get("next_cursor") or None
                if cursor is None:
                    return tools
        raise ComposioUnavailableError(f"{toolkit}'s tools did not end within {_MAX_PAGES} pages")

    async def logo(self, toolkit: str) -> str | None:
        """The URL of ``toolkit``'s logo, if Composio has one."""
        async with self._http() as http:
            body = await self._get(http, f"/api/v3/toolkits/{toolkit}", {})
        meta = body.get("meta")
        logo = meta.get("logo") if isinstance(meta, Mapping) else None
        return logo if isinstance(logo, str) and logo else None

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=_BASE_URL,
            headers={"x-api-key": self._api_key},
            timeout=_TIMEOUT_SECONDS,
            follow_redirects=False,
            transport=self._transport,
        )

    @staticmethod
    async def _get(
        http: httpx.AsyncClient, path: str, params: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        try:
            response = await http.get(path, params=params)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise ComposioUnavailableError(f"GET {path}: {type(error).__name__}") from error
        if not isinstance(body, Mapping):
            raise ComposioUnavailableError(f"GET {path}: not an object")
        return body


def _parsed(items: object) -> list[AppTool]:
    """A page's items as tools, skipping any without a name."""
    if not isinstance(items, list):
        return []
    tools = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        tags = item.get("tags")
        tags = tags if isinstance(tags, list) else []
        tools.append(
            AppTool(
                slug=slug,
                description=str(item.get("description") or ""),
                read_only=_READ_ONLY in tags,
                destructive=_DESTRUCTIVE in tags,
                deprecated=bool(item.get("is_deprecated")),
                important=_IMPORTANT in tags,
            )
        )
    return tools
