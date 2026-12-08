"""Load official experts from ``EXPERT.md`` files.

    uv run python -m scripts.upload_expert path/to/data-analyst/EXPERT.md
    uv run python -m scripts.upload_expert experts/*/EXPERT.md --status PUBLISHED
    uv run python -m scripts.upload_expert experts/old/EXPERT.md --status RETIRED

Idempotent by ``name``: loading a name that exists replaces its text,
skills and starters in place, keeping its id (conversations point at it)
and its status. A new expert lands ``STAGED`` — reaching nobody. ``--status``
sets every loaded expert's status; it is the only thing that changes one, so
reloading a retired expert's text never brings it back by accident. The
experts page lists by each file's ``metadata.sort_order``.

Every file is parsed and every skill it names checked before anything is
written, and all of them go in one transaction: a typo in a skill name
would otherwise leave an expert silently without that skill, since a turn
drops names it cannot resolve (``filter_invokable_skills``).

The file format is ``app.services.expert_definition``.
"""

import argparse
import asyncio
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.expert import Expert, ExpertStatus
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.services.expert_definition import ExpertDefinitionError, ParsedExpert, parse_expert_md


async def _live_official_skills(db: AsyncSession) -> set[str]:
    """Names an expert may carry: live OFFICIAL skills. A SYSTEM skill is
    on in every turn already, so naming one would add nothing — and the
    experts page could not show it."""
    rows = await db.scalars(
        select(Skill.name).where(
            Skill.origin == SkillOrigin.OFFICIAL, Skill.status == SkillStatus.PUBLISHED
        )
    )
    return set(rows)


def _apply(expert: Expert, parsed: ParsedExpert) -> None:
    expert.display_name = parsed.display_name
    expert.display_name_i18n = parsed.display_name_i18n
    expert.title = parsed.title
    expert.title_i18n = parsed.title_i18n
    expert.description = parsed.description
    expert.description_i18n = parsed.description_i18n
    expert.icon = parsed.icon
    expert.instructions = parsed.instructions
    expert.skills = parsed.skills
    expert.starters_i18n = parsed.starters_i18n
    expert.sort_order = parsed.sort_order


async def main(args: argparse.Namespace) -> int:
    try:
        parsed = [parse_expert_md(Path(path).read_text(encoding="utf-8")) for path in args.paths]
    except (OSError, ExpertDefinitionError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    if len({expert.name for expert in parsed}) != len(parsed):
        print("❌ two files share a name", file=sys.stderr)
        return 1

    async with AsyncSessionLocal() as db:
        live = await _live_official_skills(db)
        missing = {
            expert.name: sorted(set(expert.skills) - live)
            for expert in parsed
            if set(expert.skills) - live
        }
        if missing:
            for name, skills in missing.items():
                print(
                    f"❌ {name}: no live OFFICIAL skill named {', '.join(skills)}", file=sys.stderr
                )
            return 1

        existing = {
            expert.name: expert
            for expert in await db.scalars(
                select(Expert).where(Expert.name.in_([p.name for p in parsed]))
            )
        }
        for definition in parsed:
            expert = existing.get(definition.name)
            if expert is None:
                expert = Expert(name=definition.name, status=ExpertStatus.STAGED)
                db.add(expert)
                verb = "created"
            else:
                verb = "replaced"
            _apply(expert, definition)
            if args.status is not None:
                expert.status = args.status
            await db.flush()
            print(f"  {verb} {definition.name} (id={expert.id}, {expert.status.value})")
        await db.commit()
    print("Done.")
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", help="EXPERT.md files")
    parser.add_argument(
        "--status",
        type=ExpertStatus,
        choices=list(ExpertStatus),
        help="Set their status (a new expert is STAGED, an existing one keeps its own).",
    )
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(_parse_args())))
