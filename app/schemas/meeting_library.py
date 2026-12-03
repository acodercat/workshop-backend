"""Wire shapes for the meeting library: summary templates."""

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
MAX_GUIDANCE_LENGTH = 1000

_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class TemplateOptions(BaseModel):
    """How the model should write to a template. Strict: an unknown option
    is a client bug, not something to store and ignore."""

    model_config = ConfigDict(extra="forbid")

    tone: Annotated[str, StringConstraints(max_length=80)] | None = None
    missing: Annotated[str, StringConstraints(max_length=40)] | None = None
    instructions: Annotated[str, StringConstraints(max_length=2000)] | None = None
    output_format: Annotated[str, StringConstraints(max_length=40)] | None = None
    table_fields: (
        Annotated[
            list[Annotated[str, StringConstraints(max_length=80)]],
            Field(max_length=MAX_TABLE_FIELDS),
        ]
        | None
    ) = None
    section_guidance: (
        Annotated[
            list[Annotated[str, StringConstraints(max_length=MAX_GUIDANCE_LENGTH)]],
            Field(max_length=MAX_SECTIONS),
        ]
        | None
    ) = None


class TemplateDraft(BaseModel):
    title: _Name
    description: Annotated[str, StringConstraints(max_length=500)] = ""
    sections: Annotated[list[_Name], Field(min_length=1, max_length=MAX_SECTIONS)]
    options: TemplateOptions = TemplateOptions()

    @model_validator(mode="after")
    def _guidance_per_section(self) -> "TemplateDraft":
        guidance = self.options.section_guidance
        if guidance is not None and len(guidance) != len(self.sections):
            raise ValueError("section_guidance needs one entry per section")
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


class TemplateList(BaseModel):
    personal: list[SummaryTemplate]
    public: list[SummaryTemplate]


class DefaultTemplate(BaseModel):
    template_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]


TemplateImportNote = Literal["sections_truncated"]


class TemplatePreview(BaseModel):
    """A template read out of an uploaded document, for the user to review
    before saving. Only the document's structure is taken, never its
    example content, which would otherwise be written into minutes.
    ``notes`` says what of the structure had to be left out:
    ``sections_truncated`` — more headings than a template holds sections,
    of which the first are kept."""

    draft: TemplateDraft
    notes: list[TemplateImportNote]
