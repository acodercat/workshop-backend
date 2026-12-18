"""Read template sections, tables and page-header images from a DOCX."""

import io
import posixpath
import re
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from xml.parsers import expat

from app.errors import (
    MeetingLogoTooLargeError,
    MeetingLogoUnreadableError,
    MeetingLogoUnsupportedError,
    TemplateImportTooLargeError,
    TemplateImportUnreadableError,
)
from app.schemas.meeting_library import LogoAlignment
from app.services.meeting import logos
from app.services.meeting.template_document import (
    MAX_TEXT,
    MIN_LOGO_PX,
    DocumentReading,
    ExtractedLogo,
    collapse,
    too_long,
)

_MAX_ZIP_ENTRIES = 300
_MAX_UNZIPPED_BYTES = 10 * 1024 * 1024
_MAX_DEPTH = 128
_MAX_ELEMENTS = 250_000


def read_docx(data: bytes) -> DocumentReading:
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
        names = set(archive.namelist())
        try:
            document = archive.read("word/document.xml")
            styles = archive.read("word/styles.xml") if "word/styles.xml" in names else None
        except KeyError:
            raise TemplateImportUnreadableError("The DOCX file has no document.") from None
        except (zipfile.BadZipFile, RuntimeError, ValueError):
            raise TemplateImportUnreadableError("The DOCX file is malformed.") from None
        text = _word_text(document, styles)
        try:
            logo, logo_unsupported = _extract_docx_logo(archive, document, names)
        except (zipfile.BadZipFile, RuntimeError, ValueError):
            # An unreadable optional relationship must not discard the document text.
            logo, logo_unsupported = None, True
    return DocumentReading(text=text, logo=logo, logo_unsupported=logo_unsupported)


_WORD_NAMESPACES = frozenset(
    {
        "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "http://purl.oclc.org/ooxml/wordprocessingml/main",
    }
)
_MARKUP_COMPATIBILITY = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_KEEP = frozenset(
    "body p pStyle outlineLvl r rPr b u t tab br tbl tr tc style name basedOn".split()
)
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


def _parse_xml(
    xml: bytes,
    start: Callable[[str, dict[str, str]], None],
    end: Callable[[str], None] | None = None,
    characters: Callable[[str], None] | None = None,
) -> None:
    """All Word parts, including optional relationships, share the same bounds."""
    count = depth = 0

    def refuse_dtd(*_: Any) -> None:
        raise _TooComplex

    def enter(name: str, attrs: dict[str, str]) -> None:
        nonlocal count, depth
        count += 1
        depth += 1
        if depth > _MAX_DEPTH or count > _MAX_ELEMENTS:
            raise _TooComplex
        start(name, attrs)

    def leave(name: str) -> None:
        nonlocal depth
        if end is not None:
            end(name)
        depth -= 1

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = refuse_dtd
    parser.EntityDeclHandler = refuse_dtd
    parser.StartElementHandler = enter
    parser.EndElementHandler = leave
    parser.CharacterDataHandler = characters
    parser.buffer_text = True
    try:
        parser.Parse(xml, True)
    except (_TooComplex, expat.ExpatError):
        raise TemplateImportUnreadableError("The DOCX XML is invalid or too complex.") from None


def _read_word_xml(xml: bytes) -> _Node:
    """The parts of a WordprocessingML document the template reader uses.
    An element not kept passes its children up to the nearest one that is,
    so a paragraph in a content control is read as its container's."""
    root = _Node("")
    parents = [root]
    retained: list[bool] = []
    skipped = 0
    length = 0

    def split(name: str) -> tuple[str, str]:
        uri, _, local = name.rpartition(" ")
        return uri, local

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal skipped
        uri, local = split(name)
        word = uri in _WORD_NAMESPACES
        if (
            skipped
            or (word and local in _SKIP)
            or (uri == _MARKUP_COMPATIBILITY and local == "Fallback")
        ):
            skipped += 1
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
            if length > MAX_TEXT:
                raise too_long()
            node.text += value

    def end(_: str) -> None:
        nonlocal skipped
        if retained.pop():
            parents.pop()
        if skipped:
            skipped -= 1

    _parse_xml(xml, start, end, characters)
    return root


def _child(node: _Node, tag: str) -> _Node | None:
    return next((child for child in node.children if child.tag == tag), None)


def _content(node: _Node) -> str:
    if node.tag == "t":
        return node.text
    if node.tag in ("tab", "br"):
        return " "
    return "".join(_content(child) for child in node.children)


_HEADING_STYLE = re.compile(r"^(?:heading|標題|标题)\s*([1-9])$", re.IGNORECASE)
_OFF = frozenset({"0", "false", "off", "none"})
# Markdown has six heading levels; Word has nine.
_MAX_HEADING_LEVEL = 6


def _named_level(style_name: str) -> int | None:
    """The level in a heading style's name or id (``Heading 2``)."""
    match = _HEADING_STYLE.match(style_name)
    return int(match.group(1)) if match else None


def _outline_level(node: _Node) -> int | None:
    """The heading level a paragraph or style is given outright."""
    level = _child(node, "outlineLvl")
    return int(level.val) + 1 if level and re.fullmatch(r"[0-8]", level.val) else None


def _emphasized(paragraph: _Node) -> bool:
    """Whether all of a paragraph's text is bold or underlined: how a form
    with no heading styles marks its headings."""

    def marked(run: _Node) -> bool:
        properties = _child(run, "rPr")
        return properties is not None and any(
            mark.tag in ("b", "u") and mark.val.lower() not in _OFF for mark in properties.children
        )

    runs = [run for run in paragraph.children if run.tag == "r" and _content(run).strip()]
    return bool(runs) and all(marked(run) for run in runs)


def _word_text(document_xml: bytes, styles_xml: bytes | None) -> str:
    """A Word document as text: a heading as a Markdown heading, a wholly
    bold or underlined paragraph as ``**bold**``, and a table as
    ``<table>``, ``<row>`` and ``<cell>`` lines around its cells' own
    paragraphs."""
    body = _child(_read_word_xml(document_xml), "body")
    if body is None:
        raise TemplateImportUnreadableError("The DOCX file has no readable text.")
    styles = {
        node.style_id: node
        for node in (_read_word_xml(styles_xml).children if styles_xml else [])
        if node.tag == "style"
    }

    def style_level(style_id: str) -> int | None:
        """The heading level of a style, its own or the one it is based on."""
        seen: set[str] = set()
        while style_id and style_id not in seen:
            seen.add(style_id)
            style = styles.get(style_id)
            name = _child(style, "name") if style else None
            level = (
                _named_level(style_id)
                or (_outline_level(style) if style else None)
                or _named_level(name.val if name else "")
            )
            if level or style is None:
                return level
            based_on = _child(style, "basedOn")
            style_id = based_on.val if based_on else ""
        return None

    def lines(node: _Node) -> Iterator[str]:
        if node.tag == "tbl":
            yield "<table>"
            for row in node.children:
                if row.tag != "tr":
                    continue
                yield "<row>"
                for cell in row.children:
                    if cell.tag == "tc":
                        yield "<cell>"
                        for part in cell.children:
                            yield from lines(part)
                        yield "</cell>"
                yield "</row>"
            yield "</table>"
        elif node.tag == "p" and (text := collapse(_content(node))):
            style = _child(node, "pStyle")
            level = _outline_level(node) or style_level(style.val if style else "")
            if level:
                yield f"{'#' * min(level, _MAX_HEADING_LEVEL)} {text}"
            else:
                yield f"**{text}**" if _emphasized(node) else text

    return "\n".join(line for node in body.children for line in lines(node))


_REL_NAMESPACES = frozenset(
    {
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "http://purl.oclc.org/ooxml/officeDocument/2006/relationships",
    }
)
_DRAWING_NAMESPACES = frozenset(
    {
        "http://schemas.openxmlformats.org/drawingml/2006/main",
        "http://purl.oclc.org/ooxml/drawingml/main",
    }
)
_WP_DRAWING_NAMESPACES = frozenset(
    {
        "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
        "http://purl.oclc.org/ooxml/drawingml/wordprocessingDrawing",
    }
)
_VML_NAMESPACE = "urn:schemas-microsoft-com:vml"
_BODY_LOGO_BLOCK_LIMIT = 8


def _normalize_alignment(raw: str) -> LogoAlignment:
    value = raw.strip().lower()
    if value == "center":
        return "center"
    if value in ("right", "end"):
        return "right"
    return "left"


def _parse_rels(xml: bytes) -> dict[str, str]:
    """Parse an OOXML ``.rels`` file safely (DTDs refused), mapping ``Id`` -> ``Target``."""
    rels: dict[str, str] = {}

    def start(name: str, attributes: dict[str, str]) -> None:
        _, _, local = name.rpartition(" ")
        if local != "Relationship":
            return
        if attributes.get("TargetMode", "").lower() == "external":
            return
        rel_id = attributes.get("Id", "")
        target = attributes.get("Target", "")
        if rel_id and target:
            rels[rel_id] = target

    try:
        _parse_xml(xml, start)
    except TemplateImportUnreadableError:
        return {}
    return rels


def _find_header_rids(document_xml: bytes) -> list[str]:
    """Header relationship ids referenced by ``document.xml``, prioritizing
    first-page headers over default headers."""
    priority = {"first": 0, "default": 1, "even": 2}
    found: list[tuple[int, int, str]] = []

    def start(name: str, attributes: dict[str, str]) -> None:
        uri, _, local = name.rpartition(" ")
        if uri not in _WORD_NAMESPACES or local != "headerReference":
            return
        kind = ""
        rid = ""
        for key, value in attributes.items():
            attr_uri, _, attr_local = key.rpartition(" ")
            if attr_local == "type" and attr_uri in _WORD_NAMESPACES:
                kind = value.lower()
            elif attr_local == "id" and attr_uri in _REL_NAMESPACES:
                rid = value
        if rid:
            found.append((priority.get(kind, 3), len(found), rid))

    _parse_xml(document_xml, start)
    found.sort()
    return [rid for _, _, rid in found]


def _find_image_refs(
    xml: bytes, *, max_top_blocks: int | None = None
) -> list[tuple[str, LogoAlignment]]:
    """Embedded image relationship ids and inferred alignment from a Word XML part."""
    refs: list[tuple[str, LogoAlignment]] = []
    path: list[tuple[str, str]] = []
    top_blocks = 0
    paragraph_align: LogoAlignment = "left"
    anchor_align: LogoAlignment | None = None
    wp_align_buf: list[str] = []

    def horizontal_align() -> bool:
        # positionV also has an align element (e.g. "top"). It has no
        # bearing on the header's horizontal alignment.
        return (
            len(path) >= 2
            and path[-1][0] in _WP_DRAWING_NAMESPACES
            and path[-1][1] == "align"
            and path[-2] == (path[-1][0], "positionH")
        )

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal top_blocks, paragraph_align
        uri, _, local = name.rpartition(" ")
        path.append((uri, local))
        if uri in _WORD_NAMESPACES:
            if len(path) >= 2 and path[-2] == (uri, "body") and local in ("p", "tbl"):
                top_blocks += 1
            if local == "p":
                paragraph_align = "left"
            elif local == "jc" and (uri, "p") in path:
                for key, value in attributes.items():
                    attr_uri, _, attr_local = key.rpartition(" ")
                    if attr_local == "val" and attr_uri in _WORD_NAMESPACES:
                        paragraph_align = _normalize_alignment(value)
        if max_top_blocks is not None and top_blocks > max_top_blocks:
            return
        if uri in _DRAWING_NAMESPACES and local == "blip":
            attr = "embed"
        elif uri == _VML_NAMESPACE and local == "imagedata":
            attr = "id"
        else:
            return
        # DrawingML places positionH before the graphic containing the blip.
        for key, value in attributes.items():
            attr_uri, _, attr_local = key.rpartition(" ")
            if attr_local == attr and attr_uri in _REL_NAMESPACES and value:
                refs.append((value, anchor_align or paragraph_align))

    def characters(value: str) -> None:
        if horizontal_align():
            wp_align_buf.append(value)

    def end(_: str) -> None:
        nonlocal anchor_align
        if horizontal_align():
            text = "".join(wp_align_buf).strip()
            if text:
                anchor_align = _normalize_alignment(text)
            wp_align_buf.clear()
        uri, local = path.pop()
        if uri in _WP_DRAWING_NAMESPACES and local == "anchor":
            anchor_align = None

    try:
        _parse_xml(xml, start, end, characters)
    except TemplateImportUnreadableError:
        return []
    return refs


def _resolve_zip_target(part_path: str, target: str) -> str | None:
    if target.startswith("/"):
        normalized = posixpath.normpath(target.lstrip("/"))
    else:
        base = posixpath.dirname(part_path)
        normalized = posixpath.normpath(posixpath.join(base, target))
    if (
        normalized.startswith("..")
        or normalized.startswith("/")
        or not normalized.startswith("word/")
    ):
        return None
    return normalized


def _rels_path_for(part_path: str) -> str:
    directory, filename = posixpath.split(part_path)
    return posixpath.join(directory, "_rels", f"{filename}.rels")


def _extract_docx_logo(
    archive: zipfile.ZipFile, document_xml: bytes, names: set[str]
) -> tuple[ExtractedLogo | None, bool]:
    """Find the first supported raster logo in a DOCX header or top of body.

    Returns ``(logo, logo_unsupported)`` where ``logo_unsupported`` is True
    only when at least one image was found but none were usable (e.g. vector
    EMF/WMF/SVG or oversized).
    """
    doc_rels = (
        _parse_rels(archive.read("word/_rels/document.xml.rels"))
        if "word/_rels/document.xml.rels" in names
        else {}
    )
    header_parts: list[str] = []
    for rid in _find_header_rids(document_xml):
        target = doc_rels.get(rid)
        if not target:
            continue
        resolved = _resolve_zip_target("word/document.xml", target)
        if resolved and resolved in names and resolved not in header_parts:
            header_parts.append(resolved)
    # Fallback: any header*.xml in the package if sectPr had no explicit reference.
    for candidate in sorted(n for n in names if n.startswith("word/header") and n.endswith(".xml")):
        if candidate not in header_parts:
            header_parts.append(candidate)

    parts_to_scan: list[tuple[str, bytes, int | None]] = []
    for part in header_parts:
        try:
            parts_to_scan.append((part, archive.read(part), None))
        except (KeyError, zipfile.BadZipFile, RuntimeError, ValueError):
            continue
    parts_to_scan.append(("word/document.xml", document_xml, _BODY_LOGO_BLOCK_LIMIT))

    saw_unsupported = False
    for part_path, part_xml, limit in parts_to_scan:
        refs = _find_image_refs(part_xml, max_top_blocks=limit)
        if not refs:
            continue
        rels_path = _rels_path_for(part_path)
        rels = _parse_rels(archive.read(rels_path)) if rels_path in names else {}
        for rid, alignment in refs:
            target = rels.get(rid)
            if not target:
                continue
            member = _resolve_zip_target(part_path, target)
            if not member or member not in names:
                continue
            info = archive.getinfo(member)
            if info.file_size > logos.MAX_LOGO_BYTES:
                saw_unsupported = True
                continue
            try:
                raw = archive.read(member)
                spec = logos.inspect_image(raw)
            except (
                MeetingLogoUnsupportedError,
                MeetingLogoTooLargeError,
                MeetingLogoUnreadableError,
            ):
                saw_unsupported = True
                continue
            except (KeyError, zipfile.BadZipFile, RuntimeError, ValueError):
                continue
            if spec.width < MIN_LOGO_PX or spec.height < MIN_LOGO_PX:
                continue
            return ExtractedLogo(data=raw, alignment=alignment), False
    return None, saw_unsupported
