"""What an app (a Composio *toolkit*) offers: its read-only tools, and its
logo.

Plain REST rather than the SDK: the SDK's tool listing neither filters by
tag nor pages, and an app such as GitHub has hundreds of read-only tools
past its first page. Async, so nothing here needs a worker thread.

Tools are listed at Composio's latest version — the one an agent's session
runs them at, since a session takes no version of its own.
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
# Composio's annotations on a tool, after MCP's: one that only reads, and one
# that destroys. A tool may carry both labels in principle; it is kept only
# with the first and without the second.
_READ_ONLY = "readOnlyHint"
_DESTRUCTIVE = "destructiveHint"
# Composio's mark on the tools it considers an app's essentials.
_IMPORTANT = "important"


@dataclass(frozen=True)
class AppTool:
    """One of an app's tools, as an agent's session exposes it."""

    # The tool's name over MCP, e.g. ``GITHUB_GET_A_PULL_REQUEST``.
    slug: str
    description: str
    # Composio counts it among the app's essentials.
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

    async def read_only_tools(self, toolkit: str) -> list[AppTool]:
        """``toolkit``'s tools that only read, in Composio's order:
        tagged read-only and not destructive, and not deprecated."""
        tools: list[AppTool] = []
        cursor: str | None = None
        async with self._http() as http:
            while True:
                params: dict[str, Any] = {
                    "toolkit_slug": toolkit,
                    "tags": _READ_ONLY,
                    "limit": _PAGE_SIZE,
                    "toolkit_versions": "latest",
                }
                if cursor is not None:
                    params["cursor"] = cursor
                page = await self._get(http, "/api/v3/tools", params)
                tools.extend(_read_only(page.get("items")))
                cursor = page.get("next_cursor") or None
                if cursor is None:
                    return tools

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


def _read_only(items: object) -> list[AppTool]:
    if not isinstance(items, list):
        return []
    tools = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        tags = item.get("tags") or []
        slug = item.get("slug")
        if (
            not isinstance(slug, str)
            or not slug
            or item.get("is_deprecated")
            or _READ_ONLY not in tags
            or _DESTRUCTIVE in tags
        ):
            continue
        tools.append(
            AppTool(
                slug=slug,
                description=str(item.get("description") or ""),
                important=_IMPORTANT in tags,
            )
        )
    return tools
