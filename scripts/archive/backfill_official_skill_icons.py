"""One-time backfill of ``skill.icon`` for the existing OFFICIAL skills.

OFFICIAL skills seeded before ``skill.icon`` existed carry none, and the
client draws the same default for all of them. This gives each its icon,
by name from the client's catalog (``lib/skill-icons.ts`` in the frontend).

Going forward, a bundle's ``SKILL.md`` ``metadata.icon`` is the canonical
path, and the console edits it — adding a NEW skill's icon here is the wrong
place.

Only rows with no icon are touched, so an icon an operator has since chosen
survives a re-run. Dry-run by default (prints what would change); pass
``--apply`` to write.

    uv run python -m scripts.archive.backfill_official_skill_icons           # preview
    uv run python -m scripts.archive.backfill_official_skill_icons --apply   # commit
"""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.icon_name import is_icon_name
from app.database import AsyncSessionLocal
from app.models.skill import Skill, SkillOrigin

# Keyed by the skill's ``name`` (slug).
OFFICIAL_SKILL_ICONS: dict[str, str] = {
    "ad-copywriter": "megaphone",
    "briefing": "newspaper",
    "business-email": "mail",
    "business-reporting": "chart-column",
    "cad-modeling": "box",
    "canvas-design": "palette",
    "contract-review": "scale",
    "copy-editor": "pen-line",
    "data-analysis": "chart-pie",
    "deep-research": "telescope",
    "doc-coauthoring": "file-pen",
    "eia-report-assessment": "leaf",
    "figure-style": "chart-scatter",
    "fireworks-tech-graph": "workflow",
    "humanizer": "smile",
    "humanizer-zh": "smile",
    "indication-dossier": "pill",
    "invoice-organizer": "receipt",
    "lead-research": "target",
    "legal-risk-assessment": "shield-alert",
    "literature-review": "library",
    "market-research": "trending-up",
    "mcp-builder": "plug",
    "meeting-analyzer": "mic",
    "product-marketing-copywriter": "tag",
    "research-writer": "notebook-pen",
    "seo-analyzer": "scan-search",
    "sop-writer": "list-checks",
    "tailored-resume-generator": "id-card",
    "task-alignment": "goal",
    "tencent-meeting": "video",
    "weekly-report": "calendar-check",
}


async def _backfill(db: AsyncSession, *, apply: bool) -> None:
    current = dict(
        (
            await db.execute(
                select(Skill.name, Skill.icon).where(Skill.origin == SkillOrigin.OFFICIAL)
            )
        ).all()
    )

    updated = 0
    for slug, icon in OFFICIAL_SKILL_ICONS.items():
        if slug not in current:
            print(f"  skip  {slug!r} — no OFFICIAL skill with this name")
            continue
        if current[slug] is not None:
            print(f"  keep  {slug!r} — already {current[slug]!r}")
            continue
        print(f"  set   {slug!r} → {icon!r}")
        if apply:
            await db.execute(
                update(Skill)
                .where(Skill.name == slug, Skill.origin == SkillOrigin.OFFICIAL)
                .values(icon=icon)
            )
        updated += 1

    if apply:
        await db.commit()
        print(f"\n✅ committed {updated} skill(s)")
    else:
        print(f"\n(dry-run) {updated} skill(s) would change — pass --apply to write")


async def main(args: argparse.Namespace) -> int:
    malformed = [icon for icon in OFFICIAL_SKILL_ICONS.values() if not is_icon_name(icon)]
    if malformed:
        raise SystemExit(f"not icon names: {malformed}")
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
