"""An official Connector's tools, titled in the reader's language.

Display only: the wire name stays what ``disabled_tools`` and the worker use,
and a custom Connector shows what its own server says.
"""

from datetime import UTC, datetime

from app.api.public.mcp_server import _to_response
from app.models.mcp_server import MCPServer, MCPServerAuthType
from app.services.connector import tool_copy
from app.services.localized_text import SUPPORTED_LOCALES

NOTION = "https://mcp.notion.com/mcp"
NOW = datetime(2026, 12, 18, tzinfo=UTC)


def _connector(**over) -> MCPServer:
    base = dict(
        id=1,
        user_id=1,
        name="Notion",
        url=NOTION,
        composio_toolkit=None,
        auth_type=MCPServerAuthType.OAUTH,
        catalog_id=1,
        tool_count=2,
        tools_preview=[
            {"name": "notion-search", "description": "Search Notion."},
            {"name": "notion-new-tool", "description": "Added since."},
        ],
        connected=True,
        # Column defaults apply at flush; this row is never flushed.
        disabled_tools=[],
        advertised_icons=[],
        resources_enabled=False,
        oauth_reauthorization_required=False,
        last_connect_failed=False,
        created_at=NOW,
        updated_at=NOW,
    )
    base.update(over)
    return MCPServer(**base)


def test_every_tool_has_copy_in_every_locale() -> None:
    for entry in tool_copy._bundled().values():
        for texts in entry.values():
            assert set(texts) == set(SUPPORTED_LOCALES)


def test_official_tools_are_titled_in_the_reader_language() -> None:
    tools = _to_response(_connector(), "en-US").tools_preview or []
    known, unknown = tools
    assert known.name == "notion-search"
    assert known.title and known.title != known.name
    assert known.description != "Search Notion."
    # A tool the copy does not know keeps the server's own text.
    assert (unknown.title, unknown.description) == (None, "Added since.")

    chinese = (_to_response(_connector(), "zh-HK").tools_preview or [])[0]
    assert chinese.name == "notion-search"
    assert chinese.title != known.title


def test_composio_tools_are_found_by_toolkit() -> None:
    connector = _connector(
        url=None,
        composio_toolkit="googledrive",
        auth_type=MCPServerAuthType.COMPOSIO,
        tools_preview=[{"name": "GOOGLEDRIVE_FIND_FILE", "description": "Find."}],
    )
    assert tool_copy.tool_text(connector, "GOOGLEDRIVE_FIND_FILE", "zh-CN") is not None
    # Composio slugs are unique, but each app reads only its own.
    assert tool_copy.tool_text(connector, "GOOGLEDOCS_GET_DOCUMENT_BY_ID", "zh-CN") is None


def test_a_custom_connector_keeps_its_server_text_even_at_an_official_url() -> None:
    tools = _to_response(_connector(catalog_id=None), "en-US").tools_preview or []
    assert [(tool.title, tool.description) for tool in tools] == [
        (None, "Search Notion."),
        (None, "Added since."),
    ]
