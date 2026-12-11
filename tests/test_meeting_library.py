"""The meeting library: reading templates out of documents, and the rules
templates are held to."""

import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pypdfium2 as pdfium
import pytest
from pydantic import ValidationError

from app.errors import (
    TemplateImportTooLargeError,
    TemplateImportUnreadableError,
    TemplateImportUnsupportedError,
)
from app.schemas.meeting_library import MAX_SECTIONS, TemplateDraft
from app.services.meeting.template_import import (
    _MAX_PDF_PAGES,
    _headings_from_lines,
    _lines_from_spans,
    _numbered_title,
    _PdfLine,
    _PdfSpan,
    import_template,
)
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


def _pdf_literal(text: str) -> str:
    if all(32 <= ord(char) < 127 and char not in "()\\" for char in text):
        return f"({text})"
    encoded = b"\xfe\xff" + text.encode("utf-16-be")
    return "<" + encoded.hex().upper() + ">"


def _pdf(
    lines: list[tuple[str, float]] | None = None,
    *,
    bookmarks: list[str] | None = None,
) -> bytes:
    """A one-page PDF. Each line is its own text object, so its font size
    is the size it was given. Bookmark titles may be Chinese; the page
    text is WinAnsi, because the font is Helvetica."""
    drawing: list[str] = []
    y = 720.0
    for text, size in lines or [("Body.", 11)]:
        drawing.append(f"BT /F1 {size:.2f} Tf 72 {y:.2f} Td {_pdf_literal(text)} Tj ET")
        y -= 28
    content = ("\n".join(drawing) + "\n").encode("ascii")
    bodies: dict[int, bytes] = {
        4: f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"endstream",
        5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    catalog = "<< /Type /Catalog /Pages 2 0 R"
    if bookmarks:
        catalog += " /Outlines 6 0 R"
        first = 7
        last = 6 + len(bookmarks)
        bodies[6] = (
            f"<< /Type /Outlines /First {first} 0 R /Last {last} 0 R /Count {len(bookmarks)} >>"
        ).encode()
        for index, title in enumerate(bookmarks):
            number = first + index
            parts = [
                f"/Title {_pdf_literal(title)}",
                "/Parent 6 0 R",
                "/Dest [3 0 R /XYZ 0 720 0]",
            ]
            if index:
                parts.append(f"/Prev {number - 1} 0 R")
            if index + 1 < len(bookmarks):
                parts.append(f"/Next {number + 1} 0 R")
            bodies[number] = f"<< {' '.join(parts)} >>".encode()
    bodies[1] = f"{catalog} >>".encode()
    bodies[2] = b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"
    bodies[3] = (
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
    )
    chunks: list[bytes] = []
    for number in range(1, max(bodies) + 1):
        chunks.append(f"{number} 0 obj\n".encode() + bodies[number] + b"\nendobj\n")
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for chunk in chunks:
        offsets.append(len(out))
        out += chunk
    xref = len(out)
    out += f"xref\n0 {len(chunks) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer << /Size {len(chunks) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _blank_pdf(pages: int) -> bytes:
    document = pdfium.PdfDocument.new()
    try:
        for _ in range(pages):
            document.new_page(612, 792)
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()
    finally:
        document.close()


def test_pdf_bookmarks_are_the_sections_and_the_page_text_is_not() -> None:
    preview = import_template(
        "board.pdf",
        _pdf(
            [("01 Ignore this numbered line", 18), ("Chan Tai Man attended.", 11)],
            bookmarks=["出席者", "Decisions"],
        ),
    )

    assert preview.draft.title == "board"
    assert preview.draft.sections == ["出席者", "Decisions"]
    assert preview.notes == []
    dumped = json.dumps(preview.model_dump(), ensure_ascii=False)
    assert "Chan Tai Man" not in dumped
    assert "Ignore" not in dumped


def test_a_pdf_without_bookmarks_uses_numbered_lines_not_the_body() -> None:
    preview = import_template(
        "weekly.pdf",
        _pdf(
            [
                ("Overview", 18),
                ("01 Agenda", 11),
                ("People spoke at length about the venue and the date.", 11),
                ("1. Decisions", 11),
                ("1. We decided to postpone the budget review until next week.", 11),
            ]
        ),
    )

    assert preview.draft.sections == ["Agenda", "Decisions"]
    assert "Overview" not in preview.draft.sections
    assert "venue" not in json.dumps(preview.model_dump())


def test_a_pdf_without_numbers_uses_lines_larger_than_the_body() -> None:
    preview = import_template(
        "notes.pdf",
        _pdf(
            [
                ("Attendees", 18),
                ("Chan Tai Man spoke about the venue.", 11),
                ("Decisions", 16),
                ("The board agreed to wait.", 11),
            ]
        ),
    )

    assert preview.draft.sections == ["Attendees", "Decisions"]
    assert "venue" not in json.dumps(preview.model_dump())


def test_a_pdf_with_no_headings_is_refused() -> None:
    with pytest.raises(TemplateImportUnreadableError):
        import_template("scan.pdf", _blank_pdf(1))
    with pytest.raises(TemplateImportUnreadableError):
        import_template("prose.pdf", _pdf([("Everyone agreed, and the meeting ended.", 11)]))


def test_a_pdf_with_too_many_pages_is_refused() -> None:
    with pytest.raises(TemplateImportUnreadableError):
        import_template("book.pdf", _blank_pdf(_MAX_PDF_PAGES + 1))


def test_pdfs_imported_at_once_each_get_their_own_sections() -> None:
    # Imports run on a thread pool, and PDFium crashes when two threads
    # enter it at once.
    outlined = _pdf(bookmarks=["出席者", "Decisions"])
    numbered = _pdf([("01 Agenda", 11), ("1. Decisions", 11)])
    with ThreadPoolExecutor(max_workers=8) as pool:
        previews = list(
            pool.map(
                import_template,
                ["outlined.pdf", "numbered.pdf"] * 16,
                [outlined, numbered] * 16,
            )
        )

    assert {tuple(preview.draft.sections) for preview in previews} == {
        ("出席者", "Decisions"),
        ("Agenda", "Decisions"),
    }


@pytest.mark.parametrize(
    ("line", "title"),
    [
        ("01 会议概览", "会议概览"),
        ("1. Background", "Background"),
        ("1.2.3 Detail", "Detail"),
        ("一、决议", "决议"),
        ("（一）背景", "背景"),
        ("(1) Actions", "Actions"),
        ("第一章 范围", "范围"),
        ("2024 年预算", None),
        ("1. We decided to postpone the budget review until next week.", None),
        ("出席者", None),
    ],
)
def test_which_numbered_lines_are_section_names(line: str, title: str | None) -> None:
    assert _numbered_title(line) == title


def test_chinese_numbered_lines_are_sections_and_a_numbered_sentence_is_not() -> None:
    lines = [
        _PdfLine("01 会议概览", 11, 0),
        _PdfLine("先看重点，再谈讨论。", 11, 0),
        _PdfLine("一、决议", 11, 0),
        _PdfLine("1. 我们决定下周再讨论预算，并请财务补上数字。", 11, 0),
    ]

    assert _headings_from_lines(lines) == ["会议概览", "决议"]


def test_chinese_lines_larger_than_the_body_are_sections() -> None:
    lines = [
        _PdfLine("出席者", 18, 0),
        _PdfLine("陈大文到场，讨论了议程的安排。", 11, 0),
        _PdfLine("讨论事项", 16, 0),
    ]

    assert _headings_from_lines(lines) == ["出席者", "讨论事项"]


def test_a_line_repeated_across_pages_is_not_a_section() -> None:
    lines = [_PdfLine("机密", 14, page) for page in range(3)]
    lines += [
        _PdfLine("第一页在谈场地。", 11, 0),
        _PdfLine("第二页在谈预算。", 11, 1),
        _PdfLine("第三页在谈人选。", 11, 2),
        _PdfLine("议程", 18, 0),
    ]

    assert _headings_from_lines(lines) == ["议程"]


def test_a_line_on_both_pages_of_two_is_not_a_section() -> None:
    lines = [_PdfLine("季度例会", 14, page) for page in range(2)]
    lines += [_PdfLine("议程", 18, 0), _PdfLine("会上谈了场地与预算。", 11, 1)]

    assert _headings_from_lines(lines) == ["议程"]


def test_words_on_one_baseline_join_and_a_second_column_stays_separate() -> None:
    lines = _lines_from_spans(
        [
            _PdfSpan("Notes", 12, 400, 450, 700, 0),
            _PdfSpan("Agenda", 12, 98, 150, 700, 0),
            _PdfSpan("01", 12, 72, 90, 700, 0),
        ]
    )

    assert [line.text for line in lines] == ["01 Agenda", "Notes"]


def test_a_truncated_export_is_refused_not_guessed() -> None:
    text = '# t\n\n## a\n\n```aioffice-meeting-template-v1\n{"title": "t"'

    with pytest.raises(TemplateImportUnreadableError):
        import_template("t.md", text.encode())


@pytest.mark.parametrize(
    ("name", "data", "error"),
    [
        ("slides.pdf", b"x", TemplateImportUnreadableError),
        ("notes.pptx", b"x", TemplateImportUnsupportedError),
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
