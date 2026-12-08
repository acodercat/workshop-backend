"""One-time backfill of the Connector catalog's descriptions in every UI locale.

The catalog entries were added with one description each, in whichever
language the operator wrote it — the Composio apps in Simplified Chinese,
the hosted MCP servers in English — so every locale showed the same mixed
copy. This writes ``description_i18n`` in zh-CN, zh-HK and en-US.
``description`` itself, and the names (product names, the same in every
language), are left alone.

``manage_connector_catalog add --description-i18n`` remains the path for a
NEW entry; adding its copy here is the wrong place.

Entries are matched by Composio toolkit or by URL. Idempotent: re-running
sets the same values and reports nothing to change. Dry-run by default;
pass ``--apply`` to write.

    uv run python -m scripts.archive.backfill_connector_catalog_copy           # preview
    uv run python -m scripts.archive.backfill_connector_catalog_copy --apply   # commit
"""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.mcp_server_catalog import MCPServerCatalogEntry
from app.services import localized_text


def _copy(zh_cn: str, zh_hk: str, en_us: str) -> dict[str, str]:
    return {"zh-CN": zh_cn, "zh-HK": zh_hk, "en-US": en_us}


# Keyed by ``composio_toolkit``.
TOOLKIT_COPY: dict[str, dict[str, str]] = {
    "googledrive": _copy(
        "只读：搜索、读取你 Google Drive 里的文件。",
        "唯讀：搜尋、讀取你 Google Drive 裡的檔案。",
        "Read-only: search and read the files in your Google Drive.",
    ),
    "googledocs": _copy(
        "只读：读取你的 Google 文档。",
        "唯讀：讀取你的 Google 文件。",
        "Read-only: read your Google Docs.",
    ),
    "googlesheets": _copy(
        "只读：读取你的 Google 表格。",
        "唯讀：讀取你的 Google 試算表。",
        "Read-only: read your Google Sheets.",
    ),
    "googlecalendar": _copy(
        "只读：查看你的日历和日程。",
        "唯讀：查看你的日曆和行程。",
        "Read-only: see your calendars and events.",
    ),
    "googleslides": _copy(
        "只读：读取你的 Google 幻灯片。",
        "唯讀：讀取你的 Google 簡報。",
        "Read-only: read your Google Slides.",
    ),
    "googletasks": _copy(
        "只读：查看你的任务列表和任务。",
        "唯讀：查看你的工作清單和工作。",
        "Read-only: see your task lists and tasks.",
    ),
    "slack": _copy(
        "只读：搜索、读取你 Slack 里的频道和消息。",
        "唯讀：搜尋、讀取你 Slack 裡的頻道和訊息。",
        "Read-only: search and read the channels and messages in your Slack.",
    ),
    "github": _copy(
        "只读：浏览仓库、issue 和 pull request。",
        "唯讀：瀏覽儲存庫、issue 和 pull request。",
        "Read-only: browse repositories, issues and pull requests.",
    ),
    "jira": _copy(
        "只读：搜索、读取 Jira 的 issue 和项目。",
        "唯讀：搜尋、讀取 Jira 的 issue 和項目。",
        "Read-only: search and read Jira issues and projects.",
    ),
    "confluence": _copy(
        "只读：搜索、读取 Confluence 的页面和空间。",
        "唯讀：搜尋、讀取 Confluence 的頁面和空間。",
        "Read-only: search and read Confluence pages and spaces.",
    ),
}

# Keyed by ``url``.
URL_COPY: dict[str, dict[str, str]] = {
    "https://mcp.notion.com/mcp": _copy(
        "搜索并管理你 Notion 工作区里的页面。",
        "搜尋並管理你 Notion 工作區裡的頁面。",
        "Search and manage pages in your Notion workspace.",
    ),
    "https://mcp.linear.app/mcp": _copy(
        "查看和处理 Linear 的 issue、项目与评论。",
        "查看和處理 Linear 的 issue、項目與評論。",
        "Work with Linear issues, projects and comments.",
    ),
    "https://learn.microsoft.com/api/mcp": _copy(
        "搜索微软官方文档与代码示例。",
        "搜尋微軟官方文件與程式碼範例。",
        "Search official Microsoft documentation and code samples.",
    ),
    "https://mcp.deepwiki.com/mcp": _copy(
        "浏览并理解公开的代码仓库。",
        "瀏覽並理解公開的程式碼儲存庫。",
        "Explore and understand public code repositories.",
    ),
    "https://mcp.sentry.dev/mcp": _copy(
        "排查 Sentry 的 issue、项目与应用错误。",
        "排查 Sentry 的 issue、項目與應用程式錯誤。",
        "Investigate Sentry issues, projects and application errors.",
    ),
    "https://mcp.context7.com/mcp/oauth": _copy(
        "查阅各类库和框架的最新文档。",
        "查閱各類程式庫和框架的最新文件。",
        "Look up current documentation for libraries and frameworks.",
    ),
}


def _copy_for(entry: MCPServerCatalogEntry) -> dict[str, str] | None:
    if entry.composio_toolkit is not None:
        return TOOLKIT_COPY.get(entry.composio_toolkit)
    return URL_COPY.get(entry.url or "")


async def _backfill(db: AsyncSession, *, apply: bool) -> None:
    entries = (await db.scalars(select(MCPServerCatalogEntry))).all()
    matched: set[str] = set()
    changed = 0
    for entry in entries:
        copy = _copy_for(entry)
        key = entry.composio_toolkit or entry.url or ""
        if copy is None:
            print(f"  skip  {entry.name!r} ({key}) — no copy for this entry")
            continue
        matched.add(key)
        description_i18n = localized_text.clean_map(copy, max_chars=1024)
        if entry.description_i18n == description_i18n:
            continue
        print(f"  set   {entry.name!r} → {description_i18n}")
        entry.description_i18n = description_i18n
        changed += 1

    for key in (TOOLKIT_COPY.keys() | URL_COPY.keys()) - matched:
        print(f"  miss  {key!r} — no catalog entry")

    if apply:
        await db.commit()
        print(f"\n✅ committed {changed} entr{'y' if changed == 1 else 'ies'}")
    else:
        await db.rollback()
        print(
            f"\n(dry-run) {changed} entr{'y' if changed == 1 else 'ies'} would change — pass --apply to write"
        )


async def main(args: argparse.Namespace) -> int:
    async with AsyncSessionLocal() as db:
        await _backfill(db, apply=args.apply)
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the changes (default: dry-run preview only).",
    )
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(_parse_args())))
