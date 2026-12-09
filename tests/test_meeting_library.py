"""The meeting library: reading templates out of documents, and the rules
templates are held to."""

import io
import json
import zipfile

import pytest
from pydantic import ValidationError

from app.errors import (
    TemplateImportTooLargeError,
    TemplateImportUnreadableError,
    TemplateImportUnsupportedError,
)
from app.schemas.meeting_library import MAX_SECTIONS, TemplateDraft
from app.services.meeting.template_import import import_template
from app.services.meeting.templates import (
    builtin_draft,
    builtin_templates,
    copy_title,
    writing_prompt,
)

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _docx(body: str, *, extra: dict[str, bytes] | None = None) -> bytes:
    document = (
        f'<?xml version="1.0"?><w:document xmlns:w="{_W}"><w:body>{body}</w:body></w:document>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", document)
        for name, data in (extra or {}).items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _paragraph(text: str, *, style: str = "", outline: int | None = None) -> str:
    props = f'<w:pStyle w:val="{style}"/>' if style else ""
    if outline is not None:
        props += f'<w:outlineLvl w:val="{outline}"/>'
    return f"<w:p><w:pPr>{props}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>"


def _styles(*styles: tuple[str, str]) -> bytes:
    """``(style id, the id it is based on)`` pairs."""
    body = "".join(
        f'<w:style w:styleId="{style}"><w:name w:val="{style}"/><w:basedOn w:val="{base}"/></w:style>'
        for style, base in styles
    )
    return f'<?xml version="1.0"?><w:styles xmlns:w="{_W}">{body}</w:styles>'.encode()


def test_word_headings_become_sections_and_example_text_does_not() -> None:
    body = (
        _paragraph("董事會會議", style="Title")
        + _paragraph("出席者", style="Heading1")
        + _paragraph("陳大文、李小明")  # example content, not structure
        + _paragraph("討論事項", outline=0)
        + _paragraph("跟進", style="MyHeading")
    )
    styles = _styles(("MyHeading", "Heading2"))

    preview = import_template("board.docx", _docx(body, extra={"word/styles.xml": styles}))

    assert preview.draft.title == "board"
    assert preview.draft.sections == ["出席者", "討論事項", "跟進"]
    assert preview.draft.options.section_guidance is None
    assert preview.notes == []
    assert "陳大文" not in json.dumps(preview.model_dump(), ensure_ascii=False)


def test_a_heading_in_a_table_is_a_heading_and_the_rest_of_the_table_is_not() -> None:
    cells = f"<w:tc>{_paragraph('議程', style='Heading1')}</w:tc><w:tc>{_paragraph('a')}</w:tc>"
    body = f"<w:tbl><w:tr>{cells}</w:tr></w:tbl>"

    preview = import_template("tasks.docx", _docx(body))

    assert preview.draft.sections == ["議程"]


def test_a_document_without_headings_is_refused_not_guessed() -> None:
    with pytest.raises(TemplateImportUnreadableError):
        import_template("plain.docx", _docx(_paragraph("決議：")))


def test_headings_past_a_templates_limit_are_left_out_and_said_so() -> None:
    text = "".join(f"# {index}\n" for index in range(MAX_SECTIONS + 5))

    preview = import_template("many.md", text.encode())

    assert len(preview.draft.sections) == MAX_SECTIONS
    assert preview.notes == ["sections_truncated"]


def test_a_dtd_is_refused_rather_than_expanded() -> None:
    hostile = (
        '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaaaaaaaa">]>'
        f'<w:document xmlns:w="{_W}"><w:body><w:p><w:r><w:t>&a;</w:t></w:r></w:p></w:body></w:document>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", hostile)

    with pytest.raises(TemplateImportUnreadableError):
        import_template("x.docx", buffer.getvalue())


def test_a_zip_declaring_too_much_is_refused_before_unpacking() -> None:
    entries = {f"word/f{index}.xml": b"" for index in range(301)}

    with pytest.raises(TemplateImportTooLargeError):
        import_template("x.docx", _docx(_paragraph("a"), extra=entries))


def test_text_headings_are_markdown_headings_outside_fences() -> None:
    text = "# 議程\n```\n## 不是標題\n```\n決議：\n## 決議 ##\n"

    preview = import_template("notes.txt", text.encode())

    assert preview.draft.sections == ["議程", "決議"]


def test_an_exported_markdown_template_round_trips() -> None:
    metadata = json.dumps({"title": "週會", "options": {"tone": "正式"}}, ensure_ascii=False)
    text = f"# 週會\n\n用途說明\n\n## 進度\n\n逐項列出\n\n## 風險\n\n```aioffice-meeting-template-v1\n{metadata}\n```\n"

    preview = import_template("weekly.md", text.encode())

    assert preview.draft.title == "週會"
    assert preview.draft.description == "用途說明"
    assert preview.draft.sections == ["進度", "風險"]
    assert preview.draft.options.tone == "正式"
    assert preview.draft.options.section_guidance == ["逐項列出", ""]


def test_a_truncated_export_is_refused_not_guessed() -> None:
    text = '# t\n\n## a\n\n```aioffice-meeting-template-v1\n{"title": "t"'

    with pytest.raises(TemplateImportUnreadableError):
        import_template("t.md", text.encode())


@pytest.mark.parametrize(
    ("name", "data", "error"),
    [
        ("slides.pdf", b"x", TemplateImportUnsupportedError),
        ("latin.txt", "café".encode("latin-1"), TemplateImportUnreadableError),
    ],
)
def test_unacceptable_uploads(name, data, error) -> None:
    with pytest.raises(error):
        import_template(name, data)


def test_every_builtin_template_is_a_valid_draft() -> None:
    for template in builtin_templates():
        assert builtin_draft(template["id"]) is not None


def test_minutes_prompt_and_builtins_do_not_request_line_citations() -> None:
    assert "[L" not in writing_prompt()
    for template in builtin_templates():
        guidance = template.get("options", {}).get("section_guidance") or []
        for item in guidance:
            assert "[L" not in item


def test_guidance_must_cover_every_section() -> None:
    with pytest.raises(ValidationError):
        TemplateDraft(title="t", sections=["a", "b"], options={"section_guidance": ["only one"]})


def test_unknown_template_options_are_refused() -> None:
    with pytest.raises(ValidationError):
        TemplateDraft(title="t", sections=["a"], options={"colour": "red"})


def test_a_copy_keeps_its_title_until_the_user_has_one_by_it() -> None:
    assert copy_title("通用会议概要", {"決策與行動"}) == "通用会议概要"
    assert copy_title("通用会议概要", {"通用会议概要"}) == "通用会议概要 (2)"
    assert copy_title("通用会议概要", {"通用会议概要", "通用会议概要 (2)"}) == "通用会议概要 (3)"


def test_a_numbered_copy_title_stays_within_the_title_limit() -> None:
    title = "長" * 120
    copied = copy_title(title, {title})
    assert len(copied) == 120
    assert copied.endswith(" (2)")
    TemplateDraft.model_validate({"title": copied, "sections": ["一"]})
