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

Nothing is guessed; what the preview reports
(``TemplatePreview.notes``, codes the client words) is what had to be left
out.

Documents are untrusted. DOCX is a zip of XML: the zip is bounded in entry
count and declared size before anything is decompressed, and the XML is
parsed with DTDs refused (no entity expansion) and with depth, element and
text-length limits.
"""

import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any
from xml.parsers import expat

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
_FENCE = re.compile(r"^\s*(```|~~~)")
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")


def too_large() -> TemplateImportTooLargeError:
    """The refusal of a document over :data:`MAX_UPLOAD_BYTES`."""
    return TemplateImportTooLargeError(
        f"The document is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
    )


def import_template(filename: str, data: bytes) -> TemplatePreview:
    """The template in a document of at most :data:`MAX_UPLOAD_BYTES`
    (the caller reads it capped), named ``filename``."""
    extension = filename.rpartition(".")[2].lower()
    if extension not in ("docx", "md", "txt"):
        raise TemplateImportUnsupportedError("Only DOCX, MD and TXT documents can be imported.")
    title = filename.rpartition(".")[0][:_MAX_NAME]
    if extension == "docx":
        return _preview(title, _docx_headings(data))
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
