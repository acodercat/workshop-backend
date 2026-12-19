"""Unit tests for meeting template header logos and per-section tables:
image validation/dimensions, DOCX & PDF logo extraction, per-section table
parsing/validation, prompt stripping, logo ownership/retention, and
tri-state meeting minutes branding with backup/restore."""

import base64
import io
import json
import struct
import uuid
import zipfile
import zlib
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pypdfium2 as pdfium
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import make_transient_to_detached

from app.api.public import meeting_library
from app.errors import (
    MeetingChangedError,
    MeetingLogoNotFoundError,
    MeetingLogoTooLargeError,
    MeetingLogoUnreadableError,
    MeetingLogoUnsupportedError,
)
from app.integrations.meeting.records import Overviews
from app.models.meeting_library import MeetingLogo
from app.models.meeting_minutes_backup import MeetingMinutesBackup
from app.models.user import User
from app.schemas.meeting_library import LogoAlignment, MinutesLogo, TemplateDraft, TemplateOptions
from app.services import file_storage
from app.services.meeting import (
    hosted,
    logos,
    minutes,
    minutes_backup,
    minutes_branding,
    pdf_reader,
    template_import,
)
from app.services.meeting.template_document import ExtractedLogo

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_V = "urn:schemas-microsoft-com:vml"
_REL_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def _png(width: int = 120, height: int = 40) -> bytes:
    return logos.encode_png(width, height, bytes([180, 30, 30, 255] * (width * height)), channels=4)


def _jpeg_header(width: int = 200, height: int = 80) -> bytes:
    # Minimal valid SOI + SOF0 + EOI byte stream for header inspection.
    sof0 = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof0) + 2) + sof0 + b"\xff\xd9"


def _gif_header(width: int = 64, height: int = 32) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00"


def _bmp_header(width: int = 90, height: int = 30) -> bytes:
    return b"BM" + struct.pack("<IHHI", 54, 0, 0, 54) + struct.pack("<Iii", 40, width, -height)


def _rels_xml(entries: dict[str, str]) -> bytes:
    items = "".join(
        f'<Relationship Id="{rid}" Type="http://example.com" Target="{target}"/>'
        for rid, target in entries.items()
    )
    return (
        f'<?xml version="1.0"?><Relationships xmlns="{_REL_PKG}">{items}</Relationships>'.encode()
    )


def _docx_bytes(body: str, *, extra: dict[str, bytes] | None = None) -> bytes:
    doc = (
        f'<?xml version="1.0"?><w:document xmlns:w="{_W}" xmlns:r="{_R}" '
        f'xmlns:a="{_A}" xmlns:wp="{_WP}" xmlns:v="{_V}"><w:body>{body}</w:body></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("word/document.xml", doc)
        for name, content in (extra or {}).items():
            archive.writestr(name, content)
    return buf.getvalue()


def _header_xml(inner: str) -> bytes:
    return (
        f'<?xml version="1.0"?><w:hdr xmlns:w="{_W}" xmlns:r="{_R}" '
        f'xmlns:a="{_A}" xmlns:wp="{_WP}" xmlns:v="{_V}">{inner}</w:hdr>'
    ).encode()


def _mock_model(monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]) -> AsyncMock:
    mock = AsyncMock(return_value=json.dumps(payload, ensure_ascii=False))
    monkeypatch.setattr(template_import, "complete", mock)
    return mock


def test_inspect_image_accepts_png_jpeg_gif_bmp_and_rejects_others() -> None:
    assert logos.inspect_image(_png(120, 40)) == logos.ImageSpec("image/png", ".png", 120, 40)
    assert logos.inspect_image(_jpeg_header(200, 80)) == logos.ImageSpec(
        "image/jpeg", ".jpg", 200, 80
    )
    assert logos.inspect_image(_gif_header(64, 32)) == logos.ImageSpec("image/gif", ".gif", 64, 32)
    assert logos.inspect_image(_bmp_header(90, 30)) == logos.ImageSpec("image/bmp", ".bmp", 90, 30)

    with pytest.raises(MeetingLogoUnreadableError):
        logos.inspect_image(b"")
    with pytest.raises(MeetingLogoTooLargeError):
        logos.inspect_image(b"\x89PNG\r\n\x1a\n" + b"0" * (logos.MAX_LOGO_BYTES + 1))
    with pytest.raises(MeetingLogoUnsupportedError):
        logos.inspect_image(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
    with pytest.raises(MeetingLogoUnsupportedError):
        logos.inspect_image(b"RIFF\x00\x00\x00\x00WEBP")
    with pytest.raises(MeetingLogoUnreadableError):
        logos.inspect_image(
            b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", 0, 10)
        )


async def test_docx_import_extracts_header_logo_with_alignment_and_per_section_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logo_bytes = _png(160, 48)
    docx = _docx_bytes(
        "<w:p><w:r><w:t>出席者</w:t></w:r></w:p>"
        '<w:sectPr><w:headerReference w:type="default" r:id="rIdH1"/>'
        '<w:headerReference w:type="first" r:id="rIdH2"/></w:sectPr>',
        extra={
            "word/_rels/document.xml.rels": _rels_xml(
                {"rIdH1": "header1.xml", "rIdH2": "header2.xml"}
            ),
            "word/header1.xml": _header_xml(
                '<w:p><w:r><w:drawing><a:blip r:embed="rIdImg1"/></w:drawing></w:r></w:p>'
            ),
            "word/_rels/header1.xml.rels": _rels_xml({"rIdImg1": "media/default.png"}),
            "word/header2.xml": _header_xml(
                '<w:p><w:pPr><w:jc w:val="right"/></w:pPr>'
                '<w:r><w:drawing><a:blip r:embed="rIdImg2"/></w:drawing></w:r></w:p>'
            ),
            "word/_rels/header2.xml.rels": _rels_xml({"rIdImg2": "media/first.png"}),
            "word/media/default.png": _png(50, 50),
            "word/media/first.png": logo_bytes,
        },
    )
    _mock_model(
        monkeypatch,
        {
            "title": "委員會會議紀錄",
            "description": "正式委員會紀錄",
            "sections": [
                {"name": "出席者", "guidance": "按職位列出", "table_fields": ["姓名", "職位"]},
                {
                    "name": "議程項目",
                    "guidance": "逐項記錄討論及跟進",
                    "table_fields": ["項目", "討論內容", "跟進"],
                },
                {"name": "會議結束", "guidance": "記錄結束時間", "table_fields": []},
            ],
            "tone": "正式",
            "instructions": "",
        },
    )

    staged_calls: list[tuple[bytes, str]] = []

    async def stage(raw: bytes, alignment: LogoAlignment) -> MinutesLogo:
        staged_calls.append((raw, alignment))
        return MinutesLogo(id="logo-1", alignment=alignment, width=160, height=48)

    preview = await template_import.import_template("erb.docx", docx, model="m", stage_logo=stage)
    assert len(staged_calls) == 1
    assert staged_calls[0] == (logo_bytes, "right")
    assert preview.draft.options.logo == MinutesLogo(
        id="logo-1", alignment="right", width=160, height=48
    )
    assert preview.draft.options.section_table_fields == [
        ["姓名", "職位"],
        ["項目", "討論內容", "跟進"],
        [],
    ]
    assert preview.draft.options.table_fields is None
    assert preview.notes == []


async def test_import_route_keeps_user_and_uses_only_horizontal_anchor_alignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = _png()
    docx = _docx_bytes(
        "<w:p><w:r><w:t>Title</w:t><w:drawing><wp:anchor>"
        "<wp:positionH><wp:align>right</wp:align></wp:positionH>"
        "<wp:positionV><wp:align>top</wp:align></wp:positionV>"
        '<a:blip r:embed="img"/></wp:anchor></w:drawing></w:r></w:p>',
        extra={
            "word/_rels/document.xml.rels": _rels_xml({"img": "media/logo.png"}),
            "word/media/logo.png": image,
        },
    )
    _mock_model(monkeypatch, {"sections": [{"name": "Title"}]})
    monkeypatch.setattr(meeting_library, "read_capped_body", AsyncMock(return_value=docx))
    monkeypatch.setattr(
        meeting_library.settings, "read", AsyncMock(return_value=SimpleNamespace(model="m"))
    )
    stage = AsyncMock(return_value=MinutesLogo(id="logo", alignment="right"))
    monkeypatch.setattr(logos, "stage_upload", stage)
    # A persistent ORM user, as returned by auth. No database is needed:
    # a rollback here would expire even the primary key and force a reload.
    async with AsyncSession(expire_on_commit=False) as db:
        user = User(id=42)
        make_transient_to_detached(user)
        db.add(user)
        commit = AsyncMock(wraps=db.commit)
        monkeypatch.setattr(db, "commit", commit)
        result = await meeting_library.preview_template_import(MagicMock(), "t.docx", db, user)
        stage.assert_awaited_once_with(db, 42, image, alignment="right")
        assert result.draft.options.logo == stage.return_value
        assert commit.await_count == 2  # end read, then persist the staged upload


async def test_docx_import_flags_unsupported_vector_logo_and_ignores_traversal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docx = _docx_bytes(
        "<w:p><w:r><w:t>會議資料</w:t></w:r></w:p>"
        '<w:sectPr><w:headerReference w:type="default" r:id="rIdH1"/></w:sectPr>',
        extra={
            "word/_rels/document.xml.rels": _rels_xml({"rIdH1": "header1.xml"}),
            "word/header1.xml": _header_xml(
                '<w:p><w:r><w:drawing><a:blip r:embed="rIdBad"/></w:drawing></w:r></w:p>'
                '<w:p><w:r><w:drawing><a:blip r:embed="rIdEscape"/></w:drawing></w:r></w:p>'
            ),
            "word/_rels/header1.xml.rels": _rels_xml(
                {"rIdBad": "media/logo.emf", "rIdEscape": "../../etc/passwd"}
            ),
            "word/media/logo.emf": b"\x01\x00\x00\x00not-a-raster-image",
        },
    )
    _mock_model(
        monkeypatch,
        {
            "title": "測試",
            "sections": [{"name": "會議資料", "guidance": "", "table_fields": []}],
        },
    )
    preview = await template_import.import_template("vector.docx", docx, model="m")
    assert preview.draft.options.logo is None
    assert preview.notes == ["logo_unsupported"]


async def test_docx_import_falls_back_to_body_top_vml_logo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logo_bytes = _png(100, 30)
    docx = _docx_bytes(
        '<w:p><w:pPr><w:jc w:val="center"/></w:pPr>'
        '<w:r><w:pict><v:shape><v:imagedata r:id="rIdVml"/></v:shape></w:pict></w:r></w:p>'
        "<w:p><w:r><w:t>會議紀要</w:t></w:r></w:p>",
        extra={
            "word/_rels/document.xml.rels": _rels_xml({"rIdVml": "media/vml.png"}),
            "word/media/vml.png": logo_bytes,
        },
    )
    _mock_model(
        monkeypatch,
        {
            "title": "舊版模板",
            "sections": [{"name": "會議紀要", "guidance": ""}],
        },
    )
    captured: list[tuple[bytes, str]] = []

    async def stage(raw: bytes, alignment: LogoAlignment) -> MinutesLogo:
        captured.append((raw, alignment))
        return MinutesLogo(id="logo-vml", alignment=alignment, width=100, height=30)

    preview = await template_import.import_template("old.docx", docx, model="m", stage_logo=stage)
    assert captured == [(logo_bytes, "center")]
    assert preview.draft.options.logo is not None
    assert preview.draft.options.logo.alignment == "center"


def test_pdf_top_logo_extraction_reads_image_and_alignment(monkeypatch: pytest.MonkeyPatch) -> None:
    encode = logos.encode_png

    def checked_encode(width: int, height: int, pixels: bytes, *, channels: int) -> bytes:
        assert not pdf_reader._PDFIUM_LOCK.locked()
        assert pixels[:3] == bytes([20, 80, 200])
        return encode(width, height, pixels, channels=channels)

    monkeypatch.setattr(logos, "encode_png", checked_encode)
    doc = pdfium.PdfDocument.new()
    try:
        page = doc.new_page(612, 792)
        bitmap = pdfium.PdfBitmap.new_native(60, 24, pdfium.raw.FPDFBitmap_BGRA)
        try:
            buf = bitmap.buffer
            for idx in range(0, len(buf), 4):
                buf[idx] = 200  # B
                buf[idx + 1] = 80  # G
                buf[idx + 2] = 20  # R
                buf[idx + 3] = 255  # A
            image = pdfium.PdfImage.new(doc)
            image.set_bitmap(bitmap)
            # Place in top-left header area (y near top=760, x near left=40).
            image.set_matrix(pdfium.PdfMatrix().scale(120, 48).translate(40, 710))
            page.insert_obj(image)
            page.gen_content()
            extracted, unsupported = pdf_reader._extract_pdf_page_logo(page)
        finally:
            bitmap.close()
            page.close()
    finally:
        doc.close()

    assert unsupported is False
    assert extracted is not None
    assert extracted.alignment == "left"
    spec = logos.inspect_image(extracted.data)
    assert (spec.content_type, spec.width, spec.height) == ("image/png", 60, 24)


def _pdf_header_logo(
    width: int, height: int, bitmap_format: int, bgr: tuple[int, int, int]
) -> tuple[ExtractedLogo | None, bool]:
    """What the reader extracts from a page whose header holds one solid image."""
    doc = pdfium.PdfDocument.new()
    try:
        page = doc.new_page(612, 792)
        bitmap = pdfium.PdfBitmap.new_native(width, height, bitmap_format)
        try:
            channels, stride = bitmap.n_channels, bitmap.stride
            row = bytes([*bgr, 255][:channels]) * width
            row += bytes(stride - len(row))
            bitmap.buffer[:] = row * height
            image = pdfium.PdfImage.new(doc)
            image.set_bitmap(bitmap)
            image.set_matrix(pdfium.PdfMatrix().scale(120, 48).translate(40, 710))
            page.insert_obj(image)
            page.gen_content()
            return pdf_reader._extract_pdf_page_logo(page)
        finally:
            bitmap.close()
            page.close()
    finally:
        doc.close()


def _png_rows(data: bytes) -> list[bytes]:
    """The scanlines of a PNG written by ``logos.encode_png``, filter byte dropped."""
    width, height, _, color_type = struct.unpack(">IIBB", data[16:26])
    row_bytes = width * {0: 1, 2: 3, 6: 4}[color_type]
    idat_length = struct.unpack(">I", data[33:37])[0]
    raw = zlib.decompress(data[41 : 41 + idat_length])
    assert len(raw) == (row_bytes + 1) * height
    return [raw[y + 1 : y + 1 + row_bytes] for y in range(0, len(raw), row_bytes + 1)]


def _never_decoded(monkeypatch: pytest.MonkeyPatch) -> None:
    def decode(self: pdfium.PdfImage, *args: object, **kwargs: object) -> pdfium.PdfBitmap:
        raise AssertionError("this image must not be decoded")

    monkeypatch.setattr(pdfium.PdfImage, "get_bitmap", decode)


def test_pdf_logo_past_the_pixel_cap_is_skipped_without_decoding_its_bitmap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _never_decoded(monkeypatch)
    # Each side is within the reader's per-side limit; only the area is over.
    width = 2000
    height = pdf_reader._MAX_DECODED_LOGO_PIXELS // width + 1

    extracted, unsupported = _pdf_header_logo(
        width, height, pdfium.raw.FPDFBitmap_BGRA, (200, 80, 20)
    )

    assert extracted is None
    assert unsupported is True


# A whole 64x32 grey JPEG: PDFium embeds only one it can read to the end.
_JPEG_64X32 = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP//////////////////////////////////////////////"
    "////////////////////////////////////////wAALCAAgAEABAREA/8QAFAABAAAAAAAAAAAAAAAA"
    "AAAAAP/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AAAAAAAAAAAD/2Q=="
)


def _pdf_header_jpeg(jpeg: bytes) -> tuple[ExtractedLogo | None, bool]:
    """What the reader extracts from a page whose header holds one JPEG."""
    doc = pdfium.PdfDocument.new()
    try:
        page = doc.new_page(612, 792)
        try:
            image = pdfium.PdfImage.new(doc)
            image.load_jpeg(io.BytesIO(jpeg))
            image.set_matrix(pdfium.PdfMatrix().scale(120, 48).translate(40, 710))
            page.insert_obj(image)
            page.gen_content()
            return pdf_reader._extract_pdf_page_logo(page)
        finally:
            page.close()
    finally:
        doc.close()


def test_pdf_jpeg_logo_is_passed_through_undecoded(monkeypatch: pytest.MonkeyPatch) -> None:
    _never_decoded(monkeypatch)
    extracted, unsupported = _pdf_header_jpeg(_JPEG_64X32)

    assert unsupported is False
    assert extracted is not None
    assert extracted.data == _JPEG_64X32


def test_pdf_jpeg_too_big_for_a_logo_is_skipped_rather_than_decoded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PDFium decodes a JPEG at the size its own stream gives, whatever the PDF
    # declares, so decoding one is never bounded by the declared pixel count.
    _never_decoded(monkeypatch)
    padded = _JPEG_64X32[:-2] + bytes(logos.MAX_LOGO_BYTES) + _JPEG_64X32[-2:]

    extracted, unsupported = _pdf_header_jpeg(padded)

    assert extracted is None
    assert unsupported is True


@pytest.mark.parametrize(
    ("width", "bitmap_format"),
    [
        (60, pdfium.raw.FPDFBitmap_BGRA),
        # 61 three-byte pixels do not fill a 4-byte-aligned row: stride padding.
        (61, pdfium.raw.FPDFBitmap_BGR),
    ],
)
def test_pdf_logo_within_the_pixel_cap_keeps_every_pixel(width: int, bitmap_format: int) -> None:
    extracted, unsupported = _pdf_header_logo(width, 24, bitmap_format, (200, 80, 20))

    assert unsupported is False
    assert extracted is not None
    assert extracted.alignment == "left"
    spec = logos.inspect_image(extracted.data)
    assert (spec.content_type, spec.width, spec.height) == ("image/png", width, 24)
    rows = _png_rows(extracted.data)
    pixel_bytes = len(rows[0]) // width
    assert rows == [bytes([20, 80, 200, 255][:pixel_bytes]) * width] * 24


def test_template_draft_validates_section_table_fields_alignment_and_model_strips_logo() -> None:
    draft = TemplateDraft(
        title="正式會議",
        sections=["出席者", "議程"],
        options=TemplateOptions(
            table_fields=["Legacy"],
            section_table_fields=[["姓名", "職位"], ["項目", "跟進"]],
            logo=MinutesLogo(id="abc", alignment="left", width=120, height=40),
        ),
    )
    options = minutes._template_for_model(draft)["options"]
    assert isinstance(options, dict)
    assert "table_fields" not in options
    assert "logo" not in options
    assert options["section_table_fields"] == [
        ["姓名", "職位"],
        ["項目", "跟進"],
    ]

    with pytest.raises(ValidationError):
        TemplateDraft(
            title="Mismatch",
            sections=["A", "B"],
            options=TemplateOptions(section_table_fields=[["Col1"]]),
        )


def test_exported_markdown_round_trips_section_table_fields_and_strips_logo() -> None:
    source = (
        "# 委員會\n\n"
        "## 出席者\n\n按序記錄\n\n"
        "## 議程\n\n"
        "```aioffice-meeting-template-v1\n"
        '{"title":"委員會","options":{"section_table_fields":[["姓名","職位"],[]],"logo":{"id":"foreign","alignment":"left"}}}\n'
        "```\n"
    )
    parsed = template_import._read_exported_markdown(source)
    assert parsed is not None
    assert parsed.options.section_table_fields == [["姓名", "職位"], []]
    assert parsed.options.logo is None


async def test_resolve_and_retain_enforces_ownership_and_retains_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logo_id = uuid.uuid4()
    row = MeetingLogo(
        id=logo_id,
        user_id=7,
        file_key=f"meeting-logos/{logo_id}.png",
        content_type="image/png",
        width=180,
        height=50,
        size_bytes=512,
        retained_at=None,
    )
    db = AsyncMock()
    found_result = MagicMock()
    found_result.scalar_one_or_none.return_value = row
    db.execute.return_value = found_result
    retain = AsyncMock()
    monkeypatch.setattr(file_storage, "retain", retain)

    _, resolved = await logos.resolve_and_retain(
        db, 7, MinutesLogo(id=str(logo_id), alignment="center")
    )
    retain.assert_awaited_once_with(file_storage.MEETING_LOGO_POLICY, [row.file_key])
    assert row.retained_at is not None
    assert resolved == MinutesLogo(id=str(logo_id), alignment="center", width=180, height=50)

    # Second call does not hit storage retain again.
    retain.reset_mock()
    await logos.resolve_and_retain(db, 7, MinutesLogo(id=str(logo_id), alignment="right"))
    retain.assert_not_awaited()

    # Another user cannot bind this logo.
    missing_result = MagicMock()
    missing_result.scalar_one_or_none.return_value = None
    db.execute.return_value = missing_result
    with pytest.raises(MeetingLogoNotFoundError):
        await logos.resolve_and_retain(db, 99, MinutesLogo(id=str(logo_id), alignment="left"))


async def test_save_minutes_tri_state_logo_and_restore_swaps_branding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_id = uuid.uuid4()
    new_id = uuid.uuid4()
    old_logo = MinutesLogo(id=str(old_id), alignment="left")
    ctx = MagicMock(user_id=1)
    db = AsyncMock()

    monkeypatch.setattr(
        hosted, "save_minutes", AsyncMock(return_value=Overviews(tc="舊文", sc="", en=""))
    )
    monkeypatch.setattr(
        hosted, "replace_minutes", AsyncMock(return_value=Overviews(tc="新文", sc="", en=""))
    )
    monkeypatch.setattr(
        logos,
        "resolve_and_retain",
        AsyncMock(
            return_value=(
                SimpleNamespace(id=new_id),
                MinutesLogo(id=str(new_id), alignment="center", width=100, height=30),
            )
        ),
    )
    read_binding = AsyncMock(return_value=(old_id, "left"))
    set_binding = AsyncMock()
    monkeypatch.setattr(minutes_branding, "read_binding", read_binding)
    monkeypatch.setattr(minutes_branding, "set_binding", set_binding)
    keep = AsyncMock()
    monkeypatch.setattr(minutes_backup, "_keep", keep)

    # 1) Omitted logo -> preserves current branding (set_binding not called).
    await minutes_backup.save_minutes(
        ctx,
        db,
        "m1",
        content="改動",
        revision="rev1",
        expected_logo=old_logo,
    )
    set_binding.assert_not_awaited()
    keep.assert_awaited_once()
    assert keep.await_args.kwargs["logo_id"] == old_id

    # 2) Explicit logo -> retains & writes new branding, backs up old branding.
    keep.reset_mock()
    await minutes_backup.save_minutes(
        ctx,
        db,
        "m1",
        content="套範本",
        revision="rev2",
        expected_logo=old_logo,
        logo=MinutesLogo(id=str(new_id), alignment="center"),
    )
    set_binding.assert_awaited_once_with(db, 1, "m1", logo_id=new_id, logo_alignment="center")
    assert keep.await_args.kwargs["logo_id"] == old_id
    assert keep.await_args.kwargs["logo_alignment"] == "left"

    # 3) Explicit None -> clears branding.
    set_binding.reset_mock()
    await minutes_backup.save_minutes(
        ctx,
        db,
        "m1",
        content="純文本",
        revision="rev3",
        expected_logo=old_logo,
        logo=None,
    )
    set_binding.assert_awaited_once_with(db, 1, "m1", logo_id=None, logo_alignment=None)

    # 4) Restore -> swaps both minutes text and branding with backup.
    set_binding.reset_mock()
    keep.reset_mock()
    read_binding.return_value = (new_id, "center")
    db.get.return_value = MeetingMinutesBackup(
        user_id=1,
        meeting_id="m1",
        tc="舊文",
        sc="",
        en="",
        logo_id=old_id,
        logo_alignment="left",
        replaced_at=datetime.now(UTC),
    )
    await minutes_backup.restore(
        ctx,
        db,
        "m1",
        revision="rev4",
        expected_logo=MinutesLogo(id=str(new_id), alignment="center"),
    )
    set_binding.assert_awaited_once_with(db, 1, "m1", logo_id=old_id, logo_alignment="left")
    assert keep.await_args.kwargs["logo_id"] == new_id
    assert keep.await_args.kwargs["logo_alignment"] == "center"


@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("conflict", ["locked", "changed", "removed", "added"])
async def test_stale_or_concurrent_logo_edit_is_rejected_before_remote_write(
    monkeypatch: pytest.MonkeyPatch, restore: bool, conflict: str
) -> None:
    ctx = MagicMock(user_id=3)
    db = AsyncMock()
    db.scalar.return_value = conflict != "locked"
    logo_id = uuid.uuid4()
    expected = None if conflict == "added" else MinutesLogo(id=str(logo_id), alignment="left")
    binding = (
        None if conflict == "removed" else SimpleNamespace(logo_id=logo_id, logo_alignment="right")
    )
    db.get.return_value = binding
    write = AsyncMock()
    monkeypatch.setattr(hosted, "save_minutes", write)
    monkeypatch.setattr(hosted, "replace_minutes", write)
    with pytest.raises(MeetingChangedError):
        if restore:
            await minutes_backup.restore(ctx, db, "m", revision="same", expected_logo=expected)
        else:
            await minutes_backup.save_minutes(
                ctx, db, "m", revision="same", content="same", expected_logo=expected, logo=None
            )
    write.assert_not_awaited()
    assert "pg_try_advisory_xact_lock" in str(db.scalar.await_args.args[0])
    if conflict == "locked":
        db.get.assert_not_awaited()
