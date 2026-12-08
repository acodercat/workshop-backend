"""Parse an ``EXPERT.md`` — the file an official expert is authored as.

Same shape as a ``SKILL.md``: YAML frontmatter, then a Markdown body. The
body is the expert's instructions, verbatim; author-defined fields live
under ``metadata`` as they do for a skill::

    ---
    name: data-analyst
    metadata:
      display_name: {zh-CN: 数据分析师, zh-HK: 數據分析師, en-US: Data Analyst}
      title: {zh-CN: …, zh-HK: …, en-US: …}
      description: {zh-CN: …, zh-HK: …, en-US: …}
      skills: [data-analysis, xlsx]
      icon: chart-column
      starters: {zh-CN: [ …, … ], zh-HK: [ … ], en-US: [ … ]}
    ---
    你是数据分析师：…

These files are written by operators and loaded by a script, never
uploaded by users, so a malformed one is refused outright rather than
read leniently: an expert half-loaded is worse than one not loaded.
"""

import re
from dataclasses import dataclass
from typing import Any

import yaml

from app.common.icon_name import is_icon_name
from app.services import localized_text

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*\r?\n?", re.DOTALL | re.MULTILINE)
_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_MAX_NAME_CHARS = 64
_MAX_DISPLAY_NAME_CHARS = 128
_MAX_TITLE_CHARS = 128
_MAX_DESCRIPTION_CHARS = 1024
_MAX_STARTER_CHARS = 500
_MAX_STARTERS = 6
_MAX_SKILLS = 20
# The instructions sit in every turn's system prompt, so their size is a
# cost every turn pays — the same budget as a skill's body.
_MAX_INSTRUCTIONS_BYTES = 32 * 1024


class ExpertDefinitionError(ValueError):
    """The file is not a usable ``EXPERT.md``; the message says why."""


@dataclass(frozen=True, slots=True)
class ParsedExpert:
    name: str
    display_name: str
    display_name_i18n: dict[str, str] | None
    title: str
    title_i18n: dict[str, str] | None
    description: str
    description_i18n: dict[str, str] | None
    icon: str | None
    instructions: str
    skills: list[str]
    starters_i18n: dict[str, list[str]] | None


def parse_expert_md(text: str) -> ParsedExpert:
    """Read an ``EXPERT.md``.

    Raises:
        ExpertDefinitionError: no frontmatter, a bad ``name``, an empty or
            oversized body, or a field of the wrong shape.
    """
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise ExpertDefinitionError("EXPERT.md must start with YAML frontmatter between --- lines")
    try:
        front = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ExpertDefinitionError(f"frontmatter is not valid YAML: {exc}") from exc
    if not isinstance(front, dict):
        raise ExpertDefinitionError("frontmatter must be a mapping")

    name = front.get("name")
    if not isinstance(name, str) or len(name) > _MAX_NAME_CHARS or not _NAME_RE.fullmatch(name):
        raise ExpertDefinitionError(
            "name must be 1-64 lowercase letters, numbers and single hyphens"
        )
    metadata = front.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ExpertDefinitionError("metadata must be a mapping")

    instructions = text[match.end() :].strip()
    if not instructions:
        raise ExpertDefinitionError("the body (the expert's instructions) is empty")
    if len(instructions.encode("utf-8")) > _MAX_INSTRUCTIONS_BYTES:
        raise ExpertDefinitionError(f"the body is over {_MAX_INSTRUCTIONS_BYTES} bytes")

    display_name, display_name_i18n = localized_text.parse(
        metadata.get("display_name"), name, max_chars=_MAX_DISPLAY_NAME_CHARS
    )
    title, title_i18n = localized_text.parse(metadata.get("title"), "", max_chars=_MAX_TITLE_CHARS)
    description, description_i18n = localized_text.parse(
        metadata.get("description"), "", max_chars=_MAX_DESCRIPTION_CHARS
    )
    icon = metadata.get("icon")
    if icon is not None and not is_icon_name(icon):
        raise ExpertDefinitionError(f"icon {icon!r} is not an icon name")

    return ParsedExpert(
        name=name,
        display_name=display_name,
        display_name_i18n=display_name_i18n,
        title=title,
        title_i18n=title_i18n,
        description=description,
        description_i18n=description_i18n,
        icon=icon,
        instructions=instructions,
        skills=_skills(metadata.get("skills")),
        starters_i18n=_starters(metadata.get("starters")),
    )


def _skills(raw: Any) -> list[str]:
    """Skill names, deduplicated in order."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise ExpertDefinitionError("metadata.skills must be a list of skill names")
    skills = list(dict.fromkeys(raw))
    if len(skills) > _MAX_SKILLS:
        raise ExpertDefinitionError(f"metadata.skills names more than {_MAX_SKILLS} skills")
    return skills


def _starters(raw: Any) -> dict[str, list[str]] | None:
    """``{locale: [request, ...]}``, supported locales only; None when empty."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ExpertDefinitionError("metadata.starters must map a locale to a list of requests")
    starters: dict[str, list[str]] = {}
    for locale, items in raw.items():
        if locale not in localized_text.SUPPORTED_LOCALES:
            continue
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise ExpertDefinitionError(f"metadata.starters.{locale} must be a list of strings")
        cleaned = [item.strip()[:_MAX_STARTER_CHARS] for item in items if item.strip()]
        if cleaned:
            starters[locale] = cleaned[:_MAX_STARTERS]
    return starters or None


def resolve_starters(starters_i18n: dict[str, list[str]] | None, locale: str) -> list[str]:
    """The starters for *locale*, else the default language's, else none."""
    if not starters_i18n:
        return []
    return starters_i18n.get(locale) or starters_i18n.get(localized_text.DEFAULT_LOCALE) or []
