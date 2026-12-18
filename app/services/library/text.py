"""On-demand plain-text views of team files. Never replace or render the source."""

import asyncio
import io
import re
import zipfile
from xml.parsers import expat

from app.common.pdf_text import pdf_text
from app.errors import GlossaryInvalidError
from app.integrations.mail.html_text import text_from_html
from app.models.library_file import LibraryFile
from app.schemas.library import TeamFileText
from app.services import file_storage
from app.services.library import glossary

# Preview work only. Larger files still open in the original viewer.
_MAX_BYTES = 16 * 1024 * 1024
_MAX_TEXT = 1_000_000
_EXTENSIONS = {"txt", "md", "markdown", "html", "htm", "xml", "pdf", "docx", "pptx"}


async def read_team_text(file: LibraryFile) -> TeamFileText:
    ext = file.filename.rpartition(".")[2].lower()
    if file.size_bytes > _MAX_BYTES or ext not in _EXTENSIONS:
        return TeamFileText(status="original_only")
    data = await asyncio.to_thread(
        file_storage.download, file_storage.SESSION_FILE_POLICY, file.file_key
    )
    try:
        text = await asyncio.to_thread(_extract, data, ext)
    except OverflowError:
        return TeamFileText(status="original_only")
    except (GlossaryInvalidError, ValueError, zipfile.BadZipFile, RuntimeError, expat.ExpatError):
        return TeamFileText(status="failed")
    if not text.strip():
        return TeamFileText(status="empty")
    if len(text) > _MAX_TEXT:
        return TeamFileText(status="original_only")
    return TeamFileText(status="ready", text=text)


def _extract(data: bytes, ext: str) -> str:
    if ext == "pdf":
        return pdf_text(data, max_pages=300, max_chars=_MAX_TEXT)
    if ext in ("docx", "pptx"):
        return _office_text(data, ext)
    if ext == "xml":
        parsed = glossary.parse(data)
        if parsed:
            return "\n".join(f"{eng} — {chi}" for _, eng, chi in parsed.terms)
    text = data.decode("utf-8-sig")
    return text_from_html(text) if ext in ("html", "htm") else text


def _office_text(data: bytes, ext: str) -> str:
    """Read only document or slide text, never an embedded object or external link."""
    output = io.StringIO()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if len(archive.infolist()) > 2000:
            raise OverflowError
        if ext == "docx":
            parts = [part for part in archive.infolist() if part.filename == "word/document.xml"]
        else:
            slides = [
                (int(match[1]), part)
                for part in archive.infolist()
                if (match := re.fullmatch(r"ppt/slides/slide([0-9]+)\.xml", part.filename))
            ]
            parts = [part for _, part in sorted(slides, key=lambda slide: slide[0])]
        if not parts:
            raise ValueError("No document text parts")
        if sum(part.file_size for part in parts) > _MAX_BYTES:
            raise OverflowError
        for part in parts:
            _read_paragraphs(archive.read(part), output)
    return output.getvalue().strip()


def _read_paragraphs(data: bytes, output: io.StringIO) -> None:
    in_text = False

    def refuse_dtd(*args: object) -> None:
        raise ValueError("DTD in Office document")

    def start(name: str, _: dict[str, str]) -> None:
        nonlocal in_text
        tag = name.rpartition(" ")[2]
        in_text = tag == "t"
        if tag in ("br", "tab"):
            output.write("\n" if tag == "br" else "\t")

    def end(name: str) -> None:
        nonlocal in_text
        in_text = False
        if name.rpartition(" ")[2] == "p":
            output.write("\n")

    def characters(text: str) -> None:
        if in_text:
            output.write(text)
            if output.tell() > _MAX_TEXT:
                raise OverflowError

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = refuse_dtd
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    parser.Parse(data, True)
