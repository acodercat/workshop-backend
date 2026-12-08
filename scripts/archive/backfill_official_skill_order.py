"""One-time backfill of the OFFICIAL skills' order on the skills page.

Follows MeetingOS' skills page (``SkillsPanel.tsx``: its featured skills,
then ``officeSkillOrder``, then the rest), with each of its skills mapped to
ours: the ones the frontend features first — its featured row lists them in
this order — then MeetingOS' sequence, then the skills only we have, grouped
by kind.
MeetingOS' PPT / Word / Excel skills drive its own editor and have no
listed counterpart here — ours are SYSTEM skills, always on, never listed.

For the rows that exist: they were uploaded before ``SKILL.md`` could say
``metadata.sort_order``. Going forward a bundle carries its own, and the
console edits it — adding a NEW skill's position here is the wrong place.
Positions step by 10, so one can go between two without renumbering. A
name not in the catalogue is reported and skipped. Idempotent; dry-run by
default, ``--apply`` to write.

    uv run python -m scripts.archive.backfill_official_skill_order           # preview
    uv run python -m scripts.archive.backfill_official_skill_order --apply   # commit
"""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.skill import Skill, SkillOrigin

_ORDER: tuple[str, ...] = (
    # Featured — the frontend's ``FEATURED_REASONS``. MeetingOS features
    # translation, PPT, Word, deep research and Excel; its PPT / Word / Excel
    # have no listed counterpart here, so analysis takes their places.
    "hk-translation",
    "deep-research",
    "data-analysis",
    "meeting-analyzer",
    # MeetingOS' ``officeSkillOrder`` after its featured five.
    "document-to-markdown",
    "interview-notes",
    "weekly-report",
    "business-email",
    "file-organization",
    "business-reporting",
    "briefing",
    "quotation",
    "task-alignment",
    "content-repurposing",
    "humanizer-zh",
    # MeetingOS lists these only under a category or in search.
    "market-research",
    "topic-planning",
    "contract-review",
    # Only ours: legal and sales, writing, research, design, the rest.
    "legal-risk-assessment",
    "lead-research",
    "product-marketing-copywriter",
    "ad-copywriter",
    "copy-editor",
    "humanizer",
    "doc-coauthoring",
    "sop-writer",
    "research-writer",
    "literature-review",
    "figure-style",
    "fireworks-tech-graph",
    "canvas-design",
    "invoice-organizer",
    "tailored-resume-generator",
    "seo-analyzer",
    "indication-dossier",
    "eia-report-assessment",
    "cad-modeling",
    "mcp-builder",
    "tencent-meeting",
)
_STEP = 10


async def _backfill(db: AsyncSession, *, apply: bool) -> None:
    skills = {
        skill.name: skill
        for skill in await db.scalars(select(Skill).where(Skill.origin == SkillOrigin.OFFICIAL))
    }
    changed = 0
    for position, name in enumerate(_ORDER, start=1):
        skill = skills.get(name)
        if skill is None:
            print(f"  skip {name}: no OFFICIAL skill by that name")
            continue
        sort_order = position * _STEP
        if skill.sort_order != sort_order:
            print(f"  {name}: {skill.sort_order} → {sort_order}")
            skill.sort_order = sort_order
            changed += 1
    unplaced = sorted(set(skills) - set(_ORDER))
    if unplaced:
        print(f"  not placed (keep 0, list first): {', '.join(unplaced)}")
    if apply:
        await db.commit()
        print(f"\n{changed} skill(s) updated")
    else:
        await db.rollback()
        print(f"\n(dry-run) {changed} skill(s) would change — pass --apply to write")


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
