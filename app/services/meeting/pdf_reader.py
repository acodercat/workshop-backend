"""Read a template's PDF text layer and an optional first-page logo."""

import threading

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_raw

from app.errors import (
    MeetingLogoTooLargeError,
    MeetingLogoUnreadableError,
    MeetingLogoUnsupportedError,
    TemplateImportUnreadableError,
)
from app.schemas.meeting_library import LogoAlignment
from app.services.meeting import logos
from app.services.meeting.template_document import (
    MAX_TEXT,
    MIN_LOGO_PX,
    DocumentReading,
    ExtractedLogo,
    too_long,
)

_MAX_PDF_IMAGE_OBJECTS = 50
# A meeting template is a few pages. Past this it is not one, and a hostile
# file does not get to make PDFium walk it.
_MAX_PDF_PAGES = 30
# PDFium must not run on two threads at once, not even for two documents
# (pypdfium2: "Incompatibility with Threading"), and documents are read on
# ``asyncio.to_thread``'s pool. Every PDFium call here is made holding it.
_PDFIUM_LOCK = threading.Lock()


def _candidates(page: pdfium.PdfPage) -> list[tuple[float, float, pdfium.PdfImage, LogoAlignment]]:
    """Images in the top 35% of PDF page 1, highest first."""
    page_w, page_h = page.get_size()
    if page_w <= 0 or page_h <= 0:
        return []
    candidates: list[tuple[float, float, pdfium.PdfImage, LogoAlignment]] = []
    scanned = 0
    for obj in page.get_objects(filter=[pdfium_raw.FPDF_PAGEOBJ_IMAGE]):
        scanned += 1
        if scanned > _MAX_PDF_IMAGE_OBJECTS:
            break
        if not isinstance(obj, pdfium.PdfImage):
            continue
        try:
            left, bottom, right, top = obj.get_bounds()
        except pdfium.PdfiumError:
            continue
        box_w = right - left
        box_h = top - bottom
        if box_w <= 0 or box_h <= 0:
            continue
        # Only header / top-area images, ignoring full-page backgrounds.
        center_y = (bottom + top) / 2
        if center_y < page_h * 0.65:
            continue
        if box_w >= page_w * 0.85 or box_h >= page_h * 0.35:
            continue
        center_x = (left + right) / 2
        if center_x < page_w * 0.4:
            alignment: LogoAlignment = "left"
        elif center_x > page_w * 0.6:
            alignment = "right"
        else:
            alignment = "center"
        # Highest on page first (larger ``top``), tie-break left-most.
        candidates.append((-top, left, obj, alignment))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates


def _extract_pdf_page_logo(page: pdfium.PdfPage) -> tuple[ExtractedLogo | None, bool]:
    with _PDFIUM_LOCK:
        candidates = _candidates(page)
    saw_unsupported = False
    for _, _, obj, alignment in candidates:
        try:
            with _PDFIUM_LOCK:
                px_w, px_h = obj.get_px_size()
        except pdfium.PdfiumError:
            continue
        if px_w < MIN_LOGO_PX or px_h < MIN_LOGO_PX:
            continue
        if px_w > 4096 or px_h > 4096:
            saw_unsupported = True
            continue
        encoded = _pdf_image_bytes(obj)
        if encoded is None:
            saw_unsupported = True
            continue
        try:
            logos.inspect_image(encoded)
        except (MeetingLogoUnsupportedError, MeetingLogoTooLargeError, MeetingLogoUnreadableError):
            saw_unsupported = True
            continue
        return ExtractedLogo(data=encoded, alignment=alignment), False
    return None, saw_unsupported


def _pdf_image_bytes(obj: pdfium.PdfImage) -> bytes | None:
    """Only PDFium operations require the lock, not PNG encoding."""
    try:
        with _PDFIUM_LOCK:
            if obj.get_filters() == ["DCTDecode"]:
                raw_jpeg = bytes(obj.get_data(decode_simple=False))
                if raw_jpeg.startswith(b"\xff\xd8") and len(raw_jpeg) <= logos.MAX_LOGO_BYTES:
                    return raw_jpeg
    except (pdfium.PdfiumError, ValueError, TypeError):
        pass
    try:
        with _PDFIUM_LOCK:
            bitmap = obj.get_bitmap()
            try:
                width, height = bitmap.width, bitmap.height
                stride, channels, mode = bitmap.stride, bitmap.n_channels, bitmap.mode
                raw = bytes(bitmap.buffer)
            finally:
                bitmap.close()
    except (ValueError, pdfium.PdfiumError):
        return None
    row_size = width * channels
    if width <= 0 or height <= 0 or channels not in (1, 3, 4):
        return None
    if stride < row_size or len(raw) < stride * height:
        return None
    if stride != row_size:
        raw = b"".join(raw[y : y + row_size] for y in range(0, stride * height, stride))
    if mode in ("BGR", "BGRA", "BGRX"):
        pixels = bytearray(raw)
        pixels[0::channels] = raw[2::channels]
        pixels[2::channels] = raw[0::channels]
        if mode == "BGRX":
            pixels[3::4] = b"\xff" * (width * height)
        raw = bytes(pixels)
    return logos.encode_png(width, height, raw, channels=channels)


def read_pdf(data: bytes) -> DocumentReading:
    """A PDF's text layer, page after page, plus any header logo on page 1."""
    pages: list[str] = []
    remaining = MAX_TEXT
    with _PDFIUM_LOCK:
        try:
            document = pdfium.PdfDocument(data)
        except pdfium.PdfiumError:
            raise TemplateImportUnreadableError("The PDF file is malformed.") from None
    try:
        with _PDFIUM_LOCK:
            page_count = len(document)
            if page_count > _MAX_PDF_PAGES:
                raise TemplateImportUnreadableError(
                    "The document has too many pages for a template."
                )
            for index in range(page_count):
                page = document[index]
                try:
                    textpage = page.get_textpage()
                    try:
                        # Counted before it is extracted: the count is what
                        # bounds the work.
                        remaining -= textpage.count_chars()
                        if remaining < 0:
                            raise too_long()
                        pages.append(textpage.get_text_range())
                    finally:
                        textpage.close()
                finally:
                    page.close()
        text = "\n".join(line for page in pages for line in page.splitlines() if line.strip())
        if not text:
            return DocumentReading(text="")
        with _PDFIUM_LOCK:
            first = document[0]
        try:
            logo, unsupported = _extract_pdf_page_logo(first)
            return DocumentReading(text=text, logo=logo, logo_unsupported=unsupported)
        finally:
            with _PDFIUM_LOCK:
                first.close()
    except pdfium.PdfiumError:
        raise TemplateImportUnreadableError("The PDF file is malformed.") from None
    finally:
        with _PDFIUM_LOCK:
            document.close()
