"""The meeting library: reading templates out of documents, and the rules
templates are held to."""

import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import AsyncMock

import pypdfium2 as pdfium
import pytest
from pydantic import ValidationError

from app.errors import (
    MeetingModelUnavailableError,
    TemplateImportNoTextError,
    TemplateImportTooLargeError,
    TemplateImportUnreadableError,
    TemplateImportUnsupportedError,
)
from app.schemas.meeting_library import (
    GUIDANCE_MAX_CHARS,
    MAX_SECTIONS,
    NAME_MAX_CHARS,
    TemplateDraft,
    TemplatePreview,
)
from app.services.meeting import template_import, templates
from app.services.meeting.pdf_reader import _MAX_PDF_PAGES, read_pdf
from app.services.meeting.template_import import import_template
from app.services.meeting.templates import copy_title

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


def _paragraph(text: str, *, style: str = "", outline: int | None = None, marks: str = "") -> str:
    """A one-run paragraph. ``marks`` are its run properties, as XML."""
    props = f'<w:pStyle w:val="{style}"/>' if style else ""
    if outline is not None:
        props += f'<w:outlineLvl w:val="{outline}"/>'
    return f"<w:p><w:pPr>{props}</w:pPr><w:r><w:rPr>{marks}</w:rPr><w:t>{text}</w:t></w:r></w:p>"


def _styles(*styles: tuple[str, str]) -> bytes:
    """``(style id, the id it is based on)`` pairs."""
    body = "".join(
        f'<w:style w:styleId="{style}"><w:name w:val="{style}"/><w:basedOn w:val="{base}"/></w:style>'
        for style, base in styles
    )
    return f'<?xml version="1.0"?><w:styles xmlns:w="{_W}">{body}</w:styles>'.encode()


def _pdf(lines: list[str]) -> bytes:
    """A one-page PDF with one text object per line."""
    drawing = [
        f"BT /F1 11 Tf 72 {720 - 28 * index} Td ({line}) Tj ET" for index, line in enumerate(lines)
    ]
    content = ("\n".join(drawing) + "\n").encode("ascii")
    bodies = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(bodies, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(bodies) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer << /Size {len(bodies) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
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


def _model_answers(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | str) -> AsyncMock:
    """Have the model give ``answer``; the mock records what it was asked."""
    text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
    complete = AsyncMock(return_value=text)
    monkeypatch.setattr(template_import, "complete", complete)
    return complete


def _document_read(complete: AsyncMock) -> str:
    """The document text the model was given."""
    assert complete.await_args is not None
    return str(complete.await_args.kwargs["material"]["document"])


async def _import(filename: str, data: bytes) -> TemplatePreview:
    return await import_template(filename, data, model="the-model")


_ONE_SECTION = {"sections": [{"name": "議程"}]}


async def test_a_word_document_reaches_the_model_with_its_headings_emphasis_and_tables(
    monkeypatch,
) -> None:
    complete = _model_answers(monkeypatch, _ONE_SECTION)
    body = (
        _paragraph("會議紀錄", style="Custom")
        + _paragraph("出席者", outline=1)
        + _paragraph("召集人", marks="<w:b/>")
        + _paragraph("秘書", marks='<w:u w:val="single"/>')
        + _paragraph("陳大文先生", marks='<w:b w:val="0"/>')
        + "<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>日期：</w:t></w:r><w:r><w:t>待定</w:t></w:r></w:p>"
        + "<w:p><w:del><w:r><w:t>已刪除</w:t></w:r></w:del></w:p>"
        + "<w:tbl><w:tr>"
        + f"<w:tc>{_paragraph('議程（1）', marks='<w:b/>')}{_paragraph('討論內容')}</w:tc>"
        + f"<w:tc>{_paragraph('跟進')}</w:tc>"
        + "</w:tr></w:tbl>"
    )
    styles = _styles(("Custom", "Heading1"))

    await _import("minutes.docx", _docx(body, extra={"word/styles.xml": styles}))

    assert _document_read(complete).splitlines() == [
        "# 會議紀錄",
        "## 出席者",
        "**召集人**",
        "**秘書**",
        "陳大文先生",
        "日期：待定",
        "<table>",
        "<row>",
        "<cell>",
        "**議程（1）**",
        "討論內容",
        "</cell>",
        "<cell>",
        "跟進",
        "</cell>",
        "</row>",
        "</table>",
    ]


async def test_the_models_answer_becomes_the_draft(monkeypatch) -> None:
    complete = _model_answers(
        monkeypatch,
        {
            "title": "委員會會議紀錄",
            "description": "委員會例會",
            "sections": [
                {"name": "出席者", "guidance": "按召集人、委員、秘書分列"},
                {"name": "議程 項目", "guidance": ""},
            ],
            "table_fields": ["會議紀錄", "跟進"],
            "tone": "正式",
            "instructions": "兩欄呈現",
        },
    )

    preview = await _import("erb.txt", "出席者\n".encode())

    assert preview.notes == []
    assert preview.draft == TemplateDraft.model_validate(
        {
            "title": "委員會會議紀錄",
            "description": "委員會例會",
            "sections": ["出席者", "議程 項目"],
            "options": {
                "section_guidance": ["按召集人、委員、秘書分列", ""],
                "table_fields": ["會議紀錄", "跟進"],
                "tone": "正式",
                "instructions": "兩欄呈現",
            },
        }
    )
    # The document travels as material, never as part of the instruction.
    assert complete.await_args.args == ("the-model",)
    assert complete.await_args.kwargs["material"] == {"filename": "erb.txt", "document": "出席者\n"}
    assert "出席者\n" not in complete.await_args.kwargs["instructions"]


async def test_what_the_model_leaves_out_is_left_unset_and_the_file_names_the_template(
    monkeypatch,
) -> None:
    _model_answers(monkeypatch, _ONE_SECTION)

    preview = await _import("週會紀要.txt", b"x")

    assert preview.draft == TemplateDraft(title="週會紀要", sections=["議程"])


async def test_an_answer_wrapped_in_a_code_fence_is_read(monkeypatch) -> None:
    _model_answers(monkeypatch, f"```json\n{json.dumps(_ONE_SECTION, ensure_ascii=False)}\n```")

    assert (await _import("a.txt", b"x")).draft.sections == ["議程"]


async def test_sections_past_a_templates_limit_are_left_out_and_said_so(monkeypatch) -> None:
    sections = [{"name": f"第 {n} 項", "guidance": f"說明 {n}"} for n in range(MAX_SECTIONS + 2)]
    _model_answers(monkeypatch, {"sections": sections})

    preview = await _import("long.txt", b"x")

    assert preview.draft.sections == [f"第 {n} 項" for n in range(MAX_SECTIONS)]
    assert preview.draft.options.section_guidance == [f"說明 {n}" for n in range(MAX_SECTIONS)]
    assert preview.notes == ["sections_truncated"]


async def test_a_section_named_twice_is_one_section_with_its_first_guidance(monkeypatch) -> None:
    _model_answers(
        monkeypatch,
        {
            "sections": [
                {"name": "議程", "guidance": "第一次"},
                {"name": " ", "guidance": "沒有名稱"},
                {"name": "議程", "guidance": "第二次"},
            ]
        },
    )

    draft = (await _import("a.txt", b"x")).draft

    assert draft.sections == ["議程"]
    assert draft.options.section_guidance == ["第一次"]


async def test_an_answer_that_runs_long_is_cut_to_a_templates_limits(monkeypatch) -> None:
    _model_answers(
        monkeypatch,
        {"title": "題" * 500, "sections": [{"name": "節" * 500, "guidance": "寫" * 5000}]},
    )

    draft = (await _import("a.txt", b"x")).draft

    assert draft.title == "題" * NAME_MAX_CHARS
    assert draft.sections == ["節" * NAME_MAX_CHARS]
    assert draft.options.section_guidance == ["寫" * GUIDANCE_MAX_CHARS]


async def test_a_document_the_model_finds_no_sections_in_is_refused(monkeypatch) -> None:
    _model_answers(monkeypatch, {"sections": []})

    with pytest.raises(TemplateImportUnreadableError):
        await _import("letter.txt", b"Dear all")


@pytest.mark.parametrize("answer", ["抱歉，我無法處理。", '{"sections": "議程"}', "{"])
async def test_an_answer_that_is_not_a_template_is_the_models_failure(monkeypatch, answer) -> None:
    _model_answers(monkeypatch, answer)

    with pytest.raises(MeetingModelUnavailableError):
        await _import("a.txt", b"x")


async def test_a_dtd_is_refused_rather_than_expanded(monkeypatch) -> None:
    complete = _model_answers(monkeypatch, _ONE_SECTION)
    hostile = (
        '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaaaaaaaa">]>'
        f'<w:document xmlns:w="{_W}"><w:body><w:p><w:r><w:t>&a;</w:t></w:r></w:p></w:body></w:document>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", hostile)

    with pytest.raises(TemplateImportUnreadableError):
        await _import("x.docx", buffer.getvalue())
    complete.assert_not_awaited()


async def test_a_zip_declaring_too_much_is_refused_before_unpacking() -> None:
    entries = {f"word/f{index}.xml": b"" for index in range(301)}

    with pytest.raises(TemplateImportTooLargeError):
        await _import("x.docx", _docx(_paragraph("a"), extra=entries))


async def test_an_exported_markdown_template_round_trips_without_the_model(monkeypatch) -> None:
    complete = _model_answers(monkeypatch, _ONE_SECTION)
    metadata = json.dumps({"title": "週會", "options": {"tone": "正式"}}, ensure_ascii=False)
    text = f"# 週會\n\n用途說明\n\n## 進度\n\n逐項列出\n\n## 風險\n\n```aioffice-meeting-template-v1\n{metadata}\n```\n"

    preview = await _import("weekly.md", text.encode())

    assert preview.draft.title == "週會"
    assert preview.draft.description == "用途說明"
    assert preview.draft.sections == ["進度", "風險"]
    assert preview.draft.options.tone == "正式"
    assert preview.draft.options.section_guidance == ["逐項列出", ""]
    complete.assert_not_awaited()


async def test_a_truncated_export_is_refused_not_guessed() -> None:
    text = '# t\n\n## a\n\n```aioffice-meeting-template-v1\n{"title": "t"'

    with pytest.raises(TemplateImportUnreadableError):
        await _import("t.md", text.encode())


async def test_markdown_this_app_did_not_export_is_read_by_the_model(monkeypatch) -> None:
    complete = _model_answers(monkeypatch, _ONE_SECTION)

    await _import("notes.md", "# 議程\n".encode())

    assert _document_read(complete) == "# 議程\n"


async def test_a_pdfs_text_reaches_the_model_line_by_line(monkeypatch) -> None:
    complete = _model_answers(monkeypatch, _ONE_SECTION)

    await _import("board.pdf", _pdf(["Attendees", "1. The chair opened the meeting."]))

    assert _document_read(complete).splitlines() == [
        "Attendees",
        "1. The chair opened the meeting.",
    ]


async def test_a_pdf_with_no_text_layer_is_refused_as_having_nothing_to_read(monkeypatch) -> None:
    complete = _model_answers(monkeypatch, _ONE_SECTION)

    with pytest.raises(TemplateImportNoTextError):
        await _import("scan.pdf", _blank_pdf(1))
    complete.assert_not_awaited()


async def test_a_pdf_with_too_many_pages_is_refused() -> None:
    with pytest.raises(TemplateImportUnreadableError):
        await _import("book.pdf", _blank_pdf(_MAX_PDF_PAGES + 1))


def test_pdfs_read_at_once_each_keep_their_own_text() -> None:
    # Documents are read on a thread pool, and PDFium crashes when two
    # threads enter it at once.
    first, second = _pdf(["Agenda"]), _pdf(["Decisions"])
    with ThreadPoolExecutor(max_workers=8) as pool:
        texts = [result.text for result in pool.map(read_pdf, [first, second] * 20)]

    assert texts == ["Agenda", "Decisions"] * 20


@pytest.mark.parametrize(
    ("name", "data", "error"),
    [
        ("slides.pdf", b"x", TemplateImportUnreadableError),
        ("notes.pptx", b"x", TemplateImportUnsupportedError),
        ("latin.txt", "café".encode("latin-1"), TemplateImportUnreadableError),
        ("empty.txt", b" \n", TemplateImportNoTextError),
    ],
)
async def test_unacceptable_uploads(name, data, error) -> None:
    with pytest.raises(error):
        await _import(name, data)


@pytest.mark.parametrize(
    ("locale", "language", "titles", "headings", "owner", "instruction"),
    [
        (
            "zh-HK",
            "tc",
            ["通用會議概要", "決策與行動"],
            ["會議概覽", "會議背景"],
            "負責人",
            "正文使用繁體中文。",
        ),
        (
            "zh-CN",
            "sc",
            ["通用会议概要", "决策与行动"],
            ["会议概览", "会议背景"],
            "负责人",
            "正文使用简体中文。",
        ),
        (
            "en-US",
            "en",
            ["General meeting summary", "Decisions and actions"],
            ["Meeting Overview", "Meeting Background"],
            "Owner",
            "Write the body in English.",
        ),
    ],
)
async def test_public_templates_follow_locale(
    locale, language, titles, headings, owner, instruction, monkeypatch
) -> None:
    monkeypatch.setattr(templates, "_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(templates, "_default_id", AsyncMock(return_value="public-decision"))
    db = AsyncMock()
    public = (await templates.list_templates(db, 1, locale)).public
    assert [item.id for item in public] == ["public-general", "public-decision"]
    assert [item.is_default for item in public] == [False, True]
    assert [item.title for item in public] == titles
    assert [item.sections[0] for item in public] == headings
    assert "[L" not in templates.writing_prompt(language)
    for item, count in zip(public, [5, 4], strict=True):
        assert item.options.output_language == language
        assert item.options.instructions.endswith(instruction)
        assert len(item.sections) == len(item.options.section_guidance) == count
        assert all("[L" not in text for text in item.options.section_guidance)
        assert item.options.table_fields[1] == owner
        assert item.description and item.options.tone
        assert item.options.missing
        if locale == "en-US":
            assert not any("\u4e00" <= ch <= "\u9fff" for ch in item.model_dump_json())


async def test_public_copy_freezes_the_selected_locale(monkeypatch) -> None:
    db = AsyncMock()
    db.scalars.return_value = []
    create = AsyncMock()
    monkeypatch.setattr(templates, "create", create)
    await templates.copy(db, 1, "public-decision", "en-US")
    copied = create.await_args.args[2]
    assert copied.title == "Decisions and actions"
    assert copied.output_language == "en"
    assert copied.sections[0] == "Meeting Background"


async def test_public_default_is_an_id_not_a_language(monkeypatch) -> None:
    save = AsyncMock()
    monkeypatch.setattr(templates, "_save_default", save)
    db = AsyncMock()
    selected = await templates.set_default(db, 1, "public-general", "en-US")
    save.assert_awaited_once_with(db, 1, "public-general")
    assert selected.is_default and selected.output_language == "en"
    fallback = await templates.set_default(db, 1, selected.id, "unsupported")
    assert fallback.output_language == templates.default_draft().output_language == "tc"


def test_legacy_templates_and_unrecognized_languages() -> None:
    assert TemplateDraft(title="t", sections=["a"]).output_language == "tc"
    with pytest.raises(ValidationError):
        TemplateDraft(title="t", sections=["a"], options={"output_language": "unknown"})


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
