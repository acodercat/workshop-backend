"""A typed preview failure always leaves the original file available."""

import io
import zipfile

import pytest

from app.models.library_file import LibraryFile
from app.services import file_storage
from app.services.library import text
from tests.test_meeting_library import _blank_pdf, _docx, _paragraph, _pdf


async def _read(monkeypatch, filename: str, data: bytes):
    monkeypatch.setattr(file_storage, "download", lambda *_: data)
    return await text.read_team_text(
        LibraryFile(filename=filename, file_key="sample", size_bytes=len(data))
    )


@pytest.mark.parametrize(
    ("name", "data", "expected"),
    [
        ("memo.TXT", "備忘".encode("utf-8-sig"), "備忘"),
        ("file.md", b"# Items\n- One", "# Items\n- One"),
        (
            "file.htm",
            b"<style>body{}</style><p>abc &amp; d</p><script>alert(1)</script>",
            "abc & d",
        ),
        ("memo.docx", _docx(_paragraph("first") + _paragraph("第二")), "first\n第二"),
        ("report.pdf", _pdf(["Proposal", "Actions"]), "Proposal\nActions"),
    ],
)
async def test_team_document_text(monkeypatch, name, data, expected):
    view = await _read(monkeypatch, name, data)
    assert view.status == "ready" and view.text == expected


def _slides(parts: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in parts.items():
            archive.writestr(f"ppt/{name}.xml", data)
    return buffer.getvalue()


async def test_slides_read_paragraphs_in_numeric_order_and_skip_other_parts(monkeypatch):
    data = _slides(
        {
            "slides/slide10": b"<p><t>ten</t></p>",
            "notesSlides/notesSlide1": b"<p><t>hidden</t></p>",
            "slides/slide2": b"<p><t>two</t><br/><t>lines</t></p>",
        }
    )
    view = await _read(monkeypatch, "budget.pptx", data)
    assert view.status == "ready" and view.text == "two\nlines\nten"


@pytest.mark.parametrize(
    ("name", "data", "status"),
    [
        ("blank.pdf", _blank_pdf(1), "empty"),
        ("empty.txt", b" \n", "empty"),
        ("broken.pdf", b"invalid", "failed"),
        ("broken.docx", b"not a zip", "failed"),
        ("invalid.pptx", _slides({"slides/slide1": b"<!DOCTYPE p><p/>"}), "failed"),
        ("image.png", b"", "original_only"),
    ],
)
async def test_preview_status(monkeypatch, name, data, status):
    view = await _read(monkeypatch, name, data)
    assert view.status == status and not view.text


async def test_preview_limits(monkeypatch):
    monkeypatch.setattr(text, "_MAX_TEXT", 4)
    assert (await _read(monkeypatch, "file.txt", b"abced")).status == "original_only"
    assert (
        await _read(monkeypatch, "file.docx", _docx(_paragraph("abcde")))
    ).status == "original_only"
    monkeypatch.setattr(file_storage, "download", lambda *_: pytest.fail("should not download"))
    large = LibraryFile(filename="file.txt", file_key="sample", size_bytes=text._MAX_BYTES + 1)
    assert (await text.read_team_text(large)).status == "original_only"
