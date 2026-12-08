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
      sort_order: 2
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
    sort_order: int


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

    display_name, display_name_i18n = _text(metadata, "display_name", name, _MAX_DISPLAY_NAME_CHARS)
    title, title_i18n = _text(metadata, "title", "", _MAX_TITLE_CHARS)
    description, description_i18n = _text(metadata, "description", "", _MAX_DESCRIPTION_CHARS)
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
        sort_order=_sort_order(metadata.get("sort_order")),
    )


def _text(
    metadata: dict[str, Any], key: str, fallback: str, max_chars: int
) -> tuple[str, dict[str, str] | None]:
    """A display field: one string, or ``{locale: text}`` in supported locales."""
    raw = metadata.get(key)
    texts = raw.items() if isinstance(raw, dict) else [(None, raw)] if raw is not None else []
    for locale, text in texts:
        if locale is not None and locale not in localized_text.SUPPORTED_LOCALES:
            raise ExpertDefinitionError(f"metadata.{key}: {locale!r} is not a supported locale")
        if not isinstance(text, str) or not text.strip():
            raise ExpertDefinitionError(f"metadata.{key} must be non-empty text")
        if len(text.strip()) > max_chars:
            raise ExpertDefinitionError(f"metadata.{key} is over {max_chars} characters")
    return localized_text.parse(raw, fallback)


def _skills(raw: Any) -> list[str]:
    """Skill names, in the order the expert reaches for them."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise ExpertDefinitionError("metadata.skills must be a list of skill names")
    _refuse_duplicates("metadata.skills", raw)
    if len(raw) > _MAX_SKILLS:
        raise ExpertDefinitionError(f"metadata.skills names more than {_MAX_SKILLS} skills")
    return raw


def _starters(raw: Any) -> dict[str, list[str]] | None:
    """``{locale: [request, ...]}`` in supported locales; None when absent."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw:
        raise ExpertDefinitionError("metadata.starters must map a locale to a list of requests")
    starters: dict[str, list[str]] = {}
    for locale, items in raw.items():
        field = f"metadata.starters.{locale}"
        if locale not in localized_text.SUPPORTED_LOCALES:
            raise ExpertDefinitionError(f"{field}: not a supported locale")
        if not isinstance(items, list) or not items:
            raise ExpertDefinitionError(f"{field} must be a non-empty list")
        if not all(isinstance(item, str) and item.strip() for item in items):
            raise ExpertDefinitionError(f"{field} must hold non-empty text")
        cleaned = [item.strip() for item in items]
        if len(cleaned) > _MAX_STARTERS:
            raise ExpertDefinitionError(f"{field} has more than {_MAX_STARTERS} requests")
        if any(len(item) > _MAX_STARTER_CHARS for item in cleaned):
            raise ExpertDefinitionError(
                f"{field} has a request over {_MAX_STARTER_CHARS} characters"
            )
        _refuse_duplicates(field, cleaned)
        starters[locale] = cleaned
    return starters


def _sort_order(raw: Any) -> int:
    """Where the experts page lists it; 0 when the file does not say."""
    if raw is None:
        return 0
    # ``bool`` is an ``int``: ``sort_order: yes`` is a typo, not position 1.
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise ExpertDefinitionError("metadata.sort_order must be an integer")
    return raw


def _refuse_duplicates(field: str, items: list[str]) -> None:
    if len(set(items)) != len(items):
        raise ExpertDefinitionError(f"{field} lists an item twice")
