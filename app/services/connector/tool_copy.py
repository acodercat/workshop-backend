"""What the connectors page calls an official Connector's tools, per locale.

A server names its tools for the model (``GOOGLEDRIVE_FIND_FILE``,
``notion-search``) and describes them in English. ``data/tool_copy.json``
holds a title and description in every UI locale for the tools of the catalog
entries we offer, keyed by the entry's identity (its Composio toolkit, or its
URL) and then by the tool's wire name.

Display only: ``disabled_tools`` and the worker's allowlist keep using the
wire name. A custom Connector never gets this copy — its tools are whatever
its server says they are, even when the URL matches an official one. A tool
the file does not know, such as one the provider added since, keeps the
server's own name and description.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path

from pydantic import BaseModel, TypeAdapter

from app.models.mcp_server import MCPServer
from app.services.localized_text import DEFAULT_LOCALE


class ToolText(BaseModel):
    title: str
    description: str


# entry identity → tool name → locale → text
_ToolCopy = dict[str, dict[str, dict[str, ToolText]]]


@cache
def _bundled() -> _ToolCopy:
    path = Path(__file__).parent / "data" / "tool_copy.json"
    return TypeAdapter(_ToolCopy).validate_json(path.read_bytes())


def tool_text(connector: MCPServer, tool_name: str, locale: str) -> ToolText | None:
    """The copy for one of *connector*'s tools in *locale*, or None when it
    has none."""
    identity = connector.composio_toolkit or connector.url
    if connector.catalog_id is None or identity is None:
        return None
    texts = _bundled().get(identity, {}).get(tool_name)
    if texts is None:
        return None
    return texts.get(locale) or texts[DEFAULT_LOCALE]
