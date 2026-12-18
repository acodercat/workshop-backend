"""Wire shapes for the meeting library: summary templates and terms."""

from collections.abc import Iterable
from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

# Template limits, shared with the document importer
# (:mod:`app.services.meeting.template_import`).
MAX_SECTIONS = 20
MAX_TABLE_FIELDS = 30

# How long a template's texts may be, in characters.
NAME_MAX_CHARS = 120
GUIDANCE_MAX_CHARS = 1000
DESCRIPTION_MAX_CHARS = 500
TONE_MAX_CHARS = 80
INSTRUCTIONS_MAX_CHARS = 2000
TABLE_FIELD_MAX_CHARS = 80
_Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=NAME_MAX_CHARS)
]


# The languages Meeting stores: Traditional Chinese, Simplified Chinese, English.
MinutesLanguage = Literal["tc", "sc", "en"]

# Horizontal alignment of a template/minutes header logo.
LogoAlignment = Literal["left", "center", "right"]

_TableField = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=TABLE_FIELD_MAX_CHARS)
]


class MinutesLogo(BaseModel):
    """A header logo attached to a summary template or a meeting's minutes."""

    model_config = ConfigDict(extra="forbid")

    id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    alignment: LogoAlignment = "left"
    width: int | None = Field(default=None, ge=1, le=10_000)
    height: int | None = Field(default=None, ge=1, le=10_000)


class TemplateOptions(BaseModel):
    """How the model should write to a template. Strict: an unknown option
    is a client bug, not something to store and ignore."""

    model_config = ConfigDict(extra="forbid")

    # Copied and exported with the template. Older drafts default to Traditional.
    output_language: MinutesLanguage | None = None
    tone: Annotated[str, StringConstraints(max_length=TONE_MAX_CHARS)] | None = None
    missing: Annotated[str, StringConstraints(max_length=40)] | None = None
    instructions: Annotated[str, StringConstraints(max_length=INSTRUCTIONS_MAX_CHARS)] | None = None
    output_format: Annotated[str, StringConstraints(max_length=40)] | None = None
    table_fields: (
        Annotated[
            list[Annotated[str, StringConstraints(max_length=TABLE_FIELD_MAX_CHARS)]],
            Field(max_length=MAX_TABLE_FIELDS),
        ]
        | None
    ) = None
    section_guidance: (
        Annotated[
            list[Annotated[str, StringConstraints(max_length=GUIDANCE_MAX_CHARS)]],
            Field(max_length=MAX_SECTIONS),
        ]
        | None
    ) = None
    # One column list per section (empty list = prose/bullets, non-empty = Markdown table).
    section_table_fields: (
        Annotated[
            list[Annotated[list[_TableField], Field(max_length=MAX_TABLE_FIELDS)]],
            Field(max_length=MAX_SECTIONS),
        ]
        | None
    ) = None
    # Optional header logo rendered above Web minutes and inside Word headers.
    logo: MinutesLogo | None = None


class TemplateDraft(BaseModel):
    title: _Name
    description: Annotated[str, StringConstraints(max_length=DESCRIPTION_MAX_CHARS)] = ""
    sections: Annotated[list[_Name], Field(min_length=1, max_length=MAX_SECTIONS)]
    options: TemplateOptions = TemplateOptions()

    @property
    def output_language(self) -> MinutesLanguage:
        return self.options.output_language or "tc"

    @model_validator(mode="after")
    def _guidance_per_section(self) -> "TemplateDraft":
        guidance = self.options.section_guidance
        if guidance is not None and len(guidance) != len(self.sections):
            raise ValueError("section_guidance needs one entry per section")
        section_tables = self.options.section_table_fields
        if section_tables is not None and len(section_tables) != len(self.sections):
            raise ValueError("section_table_fields needs one entry per section")
        return self


class TemplateUpdate(TemplateDraft):
    # The version the edit was made against.
    expected_version: int = Field(ge=1)


class SummaryTemplate(TemplateDraft):
    id: str
    scope: Literal["personal", "public"]
    version: int
    can_delete: bool
    is_default: bool


class TrashedTemplate(BaseModel):
    """A personal template sitting in the recycle bin."""

    id: str
    title: str
    description: str
    deleted_at: datetime


class TemplateList(BaseModel):
    personal: list[SummaryTemplate]
    public: list[SummaryTemplate]


class DefaultTemplate(BaseModel):
    template_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]


TemplateImportNote = Literal["sections_truncated", "logo_unsupported"]


class TemplatePreview(BaseModel):
    """A template read out of an uploaded document, for the user to review
    before saving. The document's structure is what is read, not the
    meeting it records, which would otherwise be written into minutes.
    ``notes`` says what of the structure had to be left out:
    ``sections_truncated`` — more sections than a template holds, of which
    the first are kept."""

    draft: TemplateDraft
    notes: list[TemplateImportNote]


# Term limits: how many a user keeps, and how long a spelling or variant is.
MAX_TERMS = 300
MAX_TERM_LENGTH = 64
MAX_VARIANTS = 20

TermText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TERM_LENGTH)
]


def distinct_variants(text: str, variants: Iterable[str]) -> list[str]:
    """``variants`` once each, in order, without the spelling ``text``."""
    kept: list[str] = []
    for variant in variants:
        if variant != text and variant not in kept:
            kept.append(variant)
    return kept


class TermDraft(BaseModel):
    """A spelling and the variants recognition hears instead. At least one
    variant different from the spelling is required; variants are kept once
    each, without the spelling itself."""

    text: TermText
    variants: Annotated[list[TermText], Field(min_length=1, max_length=MAX_VARIANTS)]
    enabled: bool = True

    @model_validator(mode="after")
    def _distinct_variants(self) -> "TermDraft":
        self.variants = distinct_variants(self.text, self.variants)
        if not self.variants:
            raise ValueError("at least one variant different from text is required")
        return self


class Term(BaseModel):
    """A stored term. Unlike :class:`TermDraft`, ``variants`` may be empty."""

    id: int
    text: TermText
    variants: list[TermText]
    enabled: bool


class TrashedTerm(Term):
    """A term sitting in the recycle bin."""

    deleted_at: datetime


class LibraryRecycleBin(BaseModel):
    """Deleted terms and personal templates, most recently deleted first."""

    terms: list[TrashedTerm]
    templates: list[TrashedTemplate]


class TermList(BaseModel):
    # Most recently edited first.
    items: list[Term]
    # How many a user may keep.
    limit: int


class TermImport(BaseModel):
    """Terms pasted as lines: ``variant => spelling`` with ``|`` between
    variants."""

    text: Annotated[str, StringConstraints(min_length=1, max_length=50_000)]


# Why a pasted line was not kept: it says no term, a word is too long, it
# has (or would leave its term with) too many variants, or it clashes with
# another term.
TermImportSkipReason = Literal["invalid", "too_long", "too_many_variants", "clash"]


class SkippedTermLine(BaseModel):
    # 1-based, counting blank lines, as the user sees the pasted text.
    line: int
    reason: TermImportSkipReason


class TermImportResult(BaseModel):
    added: int
    updated: int
    skipped: list[SkippedTermLine]
