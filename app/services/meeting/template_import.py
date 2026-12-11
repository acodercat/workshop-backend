"""Reading a summary template out of an uploaded document.

Read for *structure only* — the section names, never the example content
under them, which would otherwise be written into minutes as if it had
been said:

- ``.md`` exported from this app round-trips exactly: a fenced metadata
  block carries what Markdown cannot, and the text under each section is
  its writing guidance (:func:`_read_exported_markdown`).
- Any other ``.md``, and ``.txt``: its Markdown headings are the sections.
- ``.docx``: its headings are the sections — paragraphs with an outline
  level, or styled as a heading directly or through the style theirs is
  based on.
- ``.pdf``: its outline bookmarks are the sections. With no outline, a
  short line that stands alone and is numbered (``01 会议概览``,
  ``一、决议``, ``1. Background``) is a section; with none of those
  either, a short line set clearly larger than the body text is. A scan
  with no text layer has nothing to read. Numbered lines win over font
  size for the whole document, so a body list of short numbered items
  is what gets imported — the editor is where that is corrected.

Nothing under a heading is taken. What the preview reports
(``TemplatePreview.notes``, codes the client words) is what had to be left
out.

Documents are untrusted. DOCX is a zip of XML: the zip is bounded in entry
count and declared size before anything is decompressed, and the XML is
parsed with DTDs refused (no entity expansion) and with depth, element and
text-length limits. A PDF is bounded in page count, text-object count and
extracted text before its headings are read.
"""

import io
import json
import re
import threading
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from xml.parsers import expat

import pypdfium2 as pdfium
from pydantic import ValidationError

from app.errors import (
    TemplateImportTooLargeError,
    TemplateImportUnreadableError,
    TemplateImportUnsupportedError,
)
from app.schemas.meeting_library import MAX_SECTIONS, TemplateDraft, TemplatePreview

MAX_UPLOAD_BYTES = 2 * 1024 * 1024

_MAX_ZIP_ENTRIES = 300
_MAX_UNZIPPED_BYTES = 10 * 1024 * 1024
_MAX_TEXT = 100_000
_MAX_DEPTH = 128
_MAX_ELEMENTS = 250_000
# A template's title and section names are at most this long; a longer
# "heading" is a paragraph styled as one.
_MAX_NAME = 120
# A meeting template is a few pages. Past this it is not one, and a hostile
# file does not get to make PDFium walk it.
_MAX_PDF_PAGES = 30
_MAX_PDF_OBJECTS = 20_000
# PDFium must not run on two threads at once, not even for two documents
# (pypdfium2: "Incompatibility with Threading"), and imports run on
# ``asyncio.to_thread``'s pool. Every PDFium call here is made holding it.
_PDFIUM_LOCK = threading.Lock()
# The section name after a numbering prefix is stripped. Longer than this,
# the line is a sentence that happens to start with a number.
_HEADING_TITLE_MAX = 40
# Points above the document's body size. Two points is a different size,
# not bold body text.
_HEADING_SIZE_GAP = 2.0
_LINE_TOLERANCE = 3.0
_COLUMN_GAP = 36.0
_FENCE = re.compile(r"^\s*(```|~~~)")
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
# A heading's own number, then its name. ``2024 年`` is not one: the number
# has to end, and a Chinese numeral needs a separator so 「决议」 is not
# 「一」 plus 「决议」.
_NUMBERED_HEADING = re.compile(
    r"^(?:"
    r"(?:\d{1,2}(?:\.\d{1,2}){0,3}(?!\d)|[一二三四五六七八九十]{1,3})"
    r"[\s.、．)）:：\-—*]+"
    r"|(?:"
    r"[（(](?:\d{1,2}|[一二三四五六七八九十]{1,3})[）)]"
    r"|第(?:\d{1,2}|[一二三四五六七八九十百零〇]{1,3})[章节篇部分]"
    r")"
    r"[\s.、．:：\-—*]*"
    r")"
    r"(?P<title>\S.*?)\s*$"
)
_SENTENCE_MARK = re.compile(r"[。！？!?；;]")


def too_large() -> TemplateImportTooLargeError:
    """The refusal of a document over :data:`MAX_UPLOAD_BYTES`."""
    return TemplateImportTooLargeError(
        f"The document is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
    )


def import_template(filename: str, data: bytes) -> TemplatePreview:
    """The template in a document of at most :data:`MAX_UPLOAD_BYTES`
    (the caller reads it capped), named ``filename``."""
    extension = filename.rpartition(".")[2].lower()
    if extension not in ("docx", "md", "txt", "pdf"):
        raise TemplateImportUnsupportedError(
            "Only DOCX, MD, TXT and PDF documents can be imported."
        )
    title = filename.rpartition(".")[0][:_MAX_NAME]
    if extension == "docx":
        return _preview(title, _docx_headings(data))
    if extension == "pdf":
        return _preview(title, _pdf_headings(data))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise TemplateImportUnreadableError("Text documents must be UTF-8.") from None
    if len(text) > _MAX_TEXT:
        raise TemplateImportUnreadableError("The document's text is too long for a template.")
    if extension == "md":
        exported = _read_exported_markdown(text)
        if exported is not None:
            return TemplatePreview(draft=exported, notes=[])
    return _preview(title, _markdown_headings(text))


def _preview(title: str, headings: list[str]) -> TemplatePreview:
    sections = list(dict.fromkeys(name for name in headings if len(name) <= _MAX_NAME))
    if not sections:
        raise TemplateImportUnreadableError("The document has no headings to take sections from.")
    try:
        draft = TemplateDraft(title=title, sections=sections[:MAX_SECTIONS])
    except ValidationError:
        raise TemplateImportUnreadableError("No usable template structure was found.") from None
    return TemplatePreview(
        draft=draft, notes=["sections_truncated"] if len(sections) > MAX_SECTIONS else []
    )


def _markdown_headings(text: str) -> list[str]:
    """The headings of Markdown text, outside fenced code."""
    headings: list[str] = []
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        heading = None if fenced else _MARKDOWN_HEADING.match(line.strip())
        if heading:
            headings.append(heading.group(1))
    return headings


# The marker of a Markdown file this app exported. What follows it is JSON
# with the title and the options Markdown has no syntax for.
_EXPORT_MARKER = "```aioffice-meeting-template-v1\n"


def _read_exported_markdown(source: str) -> TemplateDraft | None:
    """The template in an exported Markdown file, or ``None`` when the file
    is not one (it is then read for its headings)."""
    text = source.removeprefix("﻿").replace("\r\n", "\n").replace("\r", "\n")
    start = text.rfind("\n" + _EXPORT_MARKER)
    if start < 0:
        return None
    metadata = text[start + 1 + len(_EXPORT_MARKER) :].rstrip()
    invalid = TemplateImportUnreadableError(
        "The template file is incomplete; check its title and guidance."
    )
    if not metadata.endswith("\n```"):
        raise invalid
    try:
        header = json.loads(metadata[:-4])
    except ValueError:
        raise invalid from None
    if (
        not isinstance(header, dict)
        or not isinstance(header.get("title"), str)
        or not isinstance(header.get("options"), dict)
    ):
        raise invalid
    try:
        return _parse_markdown_sections(
            text[:start], title=header["title"], options=header["options"]
        )
    except ValidationError:
        raise invalid from None


def _parse_markdown_sections(source: str, *, title: str, options: dict[str, Any]) -> TemplateDraft:
    """``# Title``, an optional description, then ``## Section`` headings
    each followed by its writing guidance. :class:`TemplateDraft` holds the
    result to a template's limits."""
    sections: list[str] = []
    guidance: list[list[str]] = []
    before: list[str] = []
    has_title = False
    in_fence = False
    for line in source.split("\n"):
        if _FENCE.match(line):
            in_fence = not in_fence
        heading = None if in_fence else re.match(r"^(#{1,2})(?:\s+|$)(.*?)\s*$", line)
        name = re.sub(r"\s+#+\s*$", "", heading.group(2)).strip() if heading else ""
        if heading and heading.group(1) == "#" and not sections and not has_title:
            title = name
            has_title = True
        elif heading and heading.group(1) == "##":
            sections.append(name)
            guidance.append([])
        elif sections:
            guidance[-1].append(line)
        else:
            before.append(line)
    return TemplateDraft.model_validate(
        {
            "title": title,
            "description": "\n".join(before).strip(),
            "sections": sections,
            "options": {
                **options,
                "section_guidance": ["\n".join(lines).strip() for lines in guidance],
            },
        }
    )


def _docx_headings(data: bytes) -> list[str]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise TemplateImportUnreadableError("The DOCX file is malformed.") from None
    with archive:
        entries = archive.infolist()
        # Declared sizes bound what is read: ``zipfile`` stops at them.
        if (
            len(entries) > _MAX_ZIP_ENTRIES
            or sum(e.file_size for e in entries) > _MAX_UNZIPPED_BYTES
        ):
            raise TemplateImportTooLargeError("The DOCX file unpacks too large.")
        try:
            document = archive.read("word/document.xml")
            styles = (
                archive.read("word/styles.xml") if "word/styles.xml" in archive.namelist() else None
            )
        except KeyError:
            raise TemplateImportUnreadableError("The DOCX file has no document.") from None
        except (zipfile.BadZipFile, RuntimeError, ValueError):
            raise TemplateImportUnreadableError("The DOCX file is malformed.") from None
    return _word_headings(document, styles)


_WORD_NAMESPACES = frozenset(
    {
        "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "http://purl.oclc.org/ooxml/wordprocessingml/main",
    }
)
_MARKUP_COMPATIBILITY = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_KEEP = frozenset("body p pStyle outlineLvl r t tab br style name basedOn".split())
# Content that is not part of the document as it reads: deleted or moved
# text, text boxes, revision history, and the fallback half of alternate
# content.
_SKIP = frozenset({"del", "moveFrom", "txbxContent", "pPrChange", "rPrChange"})


@dataclass
class _Node:
    tag: str
    val: str = ""
    style_id: str = ""
    text: str = ""
    children: list["_Node"] = field(default_factory=list)


class _TooComplex(Exception):
    pass


class _TooLong(Exception):
    pass


def _read_word_xml(xml: bytes) -> _Node:
    """The parts of a WordprocessingML document the template reader uses.
    An element not kept passes its children up to the nearest one that is,
    so a table's paragraphs are read as the body's."""
    root = _Node("")
    parents = [root]
    retained: list[bool] = []
    skipped = 0
    count = 0
    length = 0

    def split(name: str) -> tuple[str, str]:
        uri, _, local = name.rpartition(" ")
        return uri, local

    def refuse_dtd(*_: Any) -> None:
        raise _TooComplex

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal skipped, count
        uri, local = split(name)
        word = uri in _WORD_NAMESPACES
        if (
            skipped
            or (word and local in _SKIP)
            or (uri == _MARKUP_COMPATIBILITY and local == "Fallback")
        ):
            skipped += 1
        count += 1
        if len(retained) >= _MAX_DEPTH or count > _MAX_ELEMENTS:
            raise _TooComplex
        keep = not skipped and word and local in _KEEP
        retained.append(keep)
        if not keep:
            return

        def attr(wanted: str) -> str:
            for key, value in attributes.items():
                attr_uri, attr_local = split(key)
                if attr_local == wanted and attr_uri in _WORD_NAMESPACES:
                    return value
            return ""

        node = _Node(local, val=attr("val"), style_id=attr("styleId"))
        parents[-1].children.append(node)
        parents.append(node)

    def characters(value: str) -> None:
        nonlocal length
        node = parents[-1]
        if not skipped and node.tag == "t":
            length += len(value)
            if length > _MAX_TEXT:
                raise _TooLong
            node.text += value

    def end(_: str) -> None:
        nonlocal skipped
        if retained.pop():
            parents.pop()
        if skipped:
            skipped -= 1

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = refuse_dtd
    parser.EntityDeclHandler = refuse_dtd
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    parser.buffer_text = True
    try:
        parser.Parse(xml, True)
    except _TooLong:
        raise TemplateImportUnreadableError(
            "The document's text is too long for a template."
        ) from None
    except (_TooComplex, expat.ExpatError):
        raise TemplateImportUnreadableError("The DOCX XML is invalid or too complex.") from None
    return root


def _child(node: _Node, tag: str) -> _Node | None:
    return next((child for child in node.children if child.tag == tag), None)


def _content(node: _Node) -> str:
    if node.tag == "t":
        return node.text
    if node.tag in ("tab", "br"):
        return " "
    return "".join(_content(child) for child in node.children)


def _is_heading_style(name: str) -> bool:
    return bool(re.match(r"^(?:heading|標題|标题)\s*[1-9]$", name, re.IGNORECASE))


def _has_outline(node: _Node) -> bool:
    level = _child(node, "outlineLvl")
    return bool(re.match(r"^[0-8]$", level.val if level else ""))


def _word_headings(document_xml: bytes, styles_xml: bytes | None) -> list[str]:
    body = _child(_read_word_xml(document_xml), "body")
    if body is None:
        raise TemplateImportUnreadableError("The DOCX file has no readable text.")
    styles = {
        node.style_id: node
        for node in (_read_word_xml(styles_xml).children if styles_xml else [])
        if node.tag == "style"
    }

    def styled_heading(style_id: str) -> bool:
        seen: set[str] = set()
        while style_id and style_id not in seen:
            if _is_heading_style(style_id):
                return True
            seen.add(style_id)
            style = styles.get(style_id)
            if style is None:
                return False
            name = _child(style, "name")
            if _has_outline(style) or _is_heading_style(name.val if name else ""):
                return True
            based_on = _child(style, "basedOn")
            style_id = based_on.val if based_on else ""
        return False

    headings = []
    for paragraph in body.children:
        if paragraph.tag != "p":
            continue
        style = _child(paragraph, "pStyle")
        text = re.sub(r"\s+", " ", _content(paragraph)).strip()
        if text and (_has_outline(paragraph) or styled_heading(style.val if style else "")):
            headings.append(text)
    return headings


@dataclass(frozen=True)
class _PdfSpan:
    text: str
    size: float
    left: float
    right: float
    bottom: float
    page: int


@dataclass(frozen=True)
class _PdfLine:
    text: str
    size: float
    page: int


def _pdf_headings(data: bytes) -> list[str]:
    """Section names from a PDF: its outline, else numbered lines, else
    lines larger than the body. Example text under them is not returned."""
    with _PDFIUM_LOCK:
        try:
            document = pdfium.PdfDocument(data)
        except pdfium.PdfiumError:
            raise TemplateImportUnreadableError("The PDF file is malformed.") from None
        try:
            if len(document) > _MAX_PDF_PAGES:
                raise TemplateImportUnreadableError(
                    "The document has too many pages for a template."
                )
            bookmarks = _bookmark_titles(document)
            if bookmarks:
                return bookmarks
            return _headings_from_lines(_pdf_lines(document))
        except pdfium.PdfiumError:
            raise TemplateImportUnreadableError("The PDF file is malformed.") from None
        finally:
            document.close()


def _bookmark_titles(document: pdfium.PdfDocument) -> list[str]:
    """Outline titles short enough to be section names, in document order.
    A longer title is a bookmarked paragraph and is left out. An empty
    result — no outline, or none of it usable — tells the caller to read
    the page text instead."""
    titles: list[str] = []
    for bookmark in document.get_toc():
        title = _collapse(bookmark.get_title())
        if title and len(title) <= _MAX_NAME:
            titles.append(title)
    return titles


def _pdf_lines(document: pdfium.PdfDocument) -> list[_PdfLine]:
    """The document's text lines, page by page, top to bottom. Text objects
    on one baseline are one line; a wide gap starts another, so two columns
    stay apart."""
    spans: list[_PdfSpan] = []
    object_count = 0
    extracted = 0
    for index in range(len(document)):
        page = document[index]
        try:
            textpage = page.get_textpage()
            try:
                objects = page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_TEXT], textpage=textpage)
                for obj in objects:
                    object_count += 1
                    if object_count > _MAX_PDF_OBJECTS:
                        raise TemplateImportUnreadableError(
                            "The document is too complex for a template."
                        )
                    span = _pdf_span(obj, index)
                    if span is None:
                        continue
                    extracted += len(span.text)
                    if extracted > _MAX_TEXT:
                        raise TemplateImportUnreadableError(
                            "The document's text is too long for a template."
                        )
                    spans.append(span)
            finally:
                textpage.close()
        finally:
            page.close()
    return _lines_from_spans(spans)


def _pdf_span(obj: pdfium.PdfTextObj, page: int) -> _PdfSpan | None:
    try:
        text = _collapse(obj.extract())
        size = float(obj.get_font_size())
        left, bottom, right, _top = obj.get_bounds()
    except pdfium.PdfiumError:
        return None
    if not text or size < 1:
        return None
    return _PdfSpan(text, size, left, right, bottom, page)


def _lines_from_spans(spans: list[_PdfSpan]) -> list[_PdfLine]:
    ordered = sorted(spans, key=lambda span: (span.page, -span.bottom, span.left))
    grouped: list[list[_PdfSpan]] = []
    for span in ordered:
        if (
            grouped
            and span.page == grouped[-1][0].page
            and abs(span.bottom - grouped[-1][0].bottom) <= _LINE_TOLERANCE
        ):
            grouped[-1].append(span)
        else:
            grouped.append([span])
    lines: list[_PdfLine] = []
    for group in grouped:
        for column in _columns(group):
            text = _join_spans(column)
            if text:
                lines.append(_PdfLine(text, _dominant_size(column), column[0].page))
    return lines


def _columns(group: list[_PdfSpan]) -> list[list[_PdfSpan]]:
    ordered = sorted(group, key=lambda span: span.left)
    columns: list[list[_PdfSpan]] = [[ordered[0]]]
    for span in ordered[1:]:
        if span.left - columns[-1][-1].right > _COLUMN_GAP:
            columns.append([span])
        else:
            columns[-1].append(span)
    return columns


def _join_spans(spans: list[_PdfSpan]) -> str:
    ordered = sorted(spans, key=lambda span: span.left)
    parts = [ordered[0].text]
    previous = ordered[0]
    for span in ordered[1:]:
        # Wider than a fraction of the font size: a space between words.
        # A gap past _COLUMN_GAP was already split off as another column.
        if span.left - previous.right > max(1.5, span.size * 0.15):
            parts.append(" ")
        parts.append(span.text)
        previous = span
    return _collapse("".join(parts))


def _size_weights(items: Iterable[_PdfSpan | _PdfLine]) -> dict[float, int]:
    """How many characters are set at each size, to a tenth of a point."""
    weights: dict[float, int] = {}
    for item in items:
        size = round(item.size, 1)
        weights[size] = weights.get(size, 0) + len(item.text)
    return weights


def _dominant_size(spans: list[_PdfSpan]) -> float:
    """The size most of a line is set in. A tie takes the larger size."""
    weights = _size_weights(spans)
    return max(weights, key=lambda size: (weights[size], size))


def _headings_from_lines(lines: list[_PdfLine]) -> list[str]:
    usable = _drop_running_headers(lines)
    numbered = [title for line in usable if (title := _numbered_title(line.text))]
    if numbered:
        return numbered
    body_size = _body_size(usable)
    return [title for line in usable if (title := _large_title(line, body_size))]


def _drop_running_headers(lines: list[_PdfLine]) -> list[_PdfLine]:
    """``lines`` without running headers. A line printed on every page, or
    on three pages or more, is one, and not a section."""
    page_count = max((line.page for line in lines), default=0) + 1
    if page_count < 2:
        return lines
    pages_by_text: dict[str, set[int]] = {}
    for line in lines:
        pages_by_text.setdefault(line.text, set()).add(line.page)
    header_pages = min(page_count, 3)
    return [line for line in lines if len(pages_by_text[line.text]) < header_pages]


def _numbered_title(text: str) -> str | None:
    """The section name in a numbered line, or ``None`` when the line is
    not one. The number itself is not part of the name."""
    match = _NUMBERED_HEADING.match(_collapse(text))
    if match is None:
        return None
    return _clean_title(match.group("title"))


def _large_title(line: _PdfLine, body_size: float) -> str | None:
    """A short line set clearly larger than ``body_size``. Numbered lines
    are handled first, so a line that reaches here is used whole."""
    if line.size < body_size + _HEADING_SIZE_GAP:
        return None
    return _clean_title(line.text)


def _body_size(lines: list[_PdfLine]) -> float:
    """The size most of the text is set in. A tie takes the smaller size,
    so a heading has to be clearly larger than the body."""
    weights = _size_weights(lines)
    if not weights:
        return 0
    return max(weights, key=lambda size: (weights[size], -size))


def _clean_title(text: str) -> str | None:
    title = _collapse(text).strip("：:").strip()
    if not title or len(title) > _HEADING_TITLE_MAX:
        return None
    if _SENTENCE_MARK.search(title):
        return None
    if not re.search(r"[A-Za-z\u4e00-\u9fff]", title):
        return None
    return title


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()
