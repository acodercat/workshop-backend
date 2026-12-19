"""Read a template's PDF text layer and an optional first-page logo."""

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_raw

from app.common.pdf_text import PDFIUM_LOCK as _PDFIUM_LOCK, document_text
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
# A header logo is a few hundred pixels a side; 2 megapixels is already print
# resolution for one. Decoding costs four bytes a pixel, more than once, so
# this is what bounds an import's memory: at most ~8 MB per copy.
_MAX_DECODED_LOGO_PIXELS = 2_000_000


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
        encoded = _pdf_image_bytes(obj, pixel_count=px_w * px_h)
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


def _pdf_image_bytes(obj: pdfium.PdfImage, *, pixel_count: int) -> bytes | None:
    """The image as logo bytes: its own JPEG stream, else a PNG of its bitmap.

    An embedded JPEG is passed through undecoded, so its pixel count costs
    nothing, and it is never decoded here at all: PDFium sizes a JPEG's
    bitmap from the stream, not from the size the PDF declares, so no check
    on ``pixel_count`` would bound it. Anything else is decoded at its
    declared size, which is checked first: an image past
    :data:`_MAX_DECODED_LOGO_PIXELS` is refused without being decoded.

    Only PDFium operations require the lock, not PNG encoding.
    """
    try:
        with _PDFIUM_LOCK:
            if obj.get_filters()[-1:] == ["DCTDecode"]:
                # Any filters wrapping the JPEG are undone; it is left encoded.
                jpeg = bytes(obj.get_data(decode_simple=True))
                if jpeg.startswith(b"\xff\xd8") and len(jpeg) <= logos.MAX_LOGO_BYTES:
                    return jpeg
                return None
    except (pdfium.PdfiumError, ValueError, TypeError):
        return None
    if pixel_count > _MAX_DECODED_LOGO_PIXELS:
        return None
    try:
        with _PDFIUM_LOCK:
            bitmap = obj.get_bitmap()
            try:
                width, height, channels = bitmap.width, bitmap.height, bitmap.n_channels
                mode = bitmap.mode
                pixels = _packed_pixels(bitmap)
            finally:
                bitmap.close()
    except (ValueError, pdfium.PdfiumError):
        return None
    if pixels is None:
        return None
    if mode in ("BGR", "BGRA", "BGRX"):
        # Swapped in place: the slices are one channel each, not the image.
        pixels[0::channels], pixels[2::channels] = pixels[2::channels], pixels[0::channels]
        if mode == "BGRX":
            pixels[3::4] = b"\xff" * (width * height)
    return logos.encode_png(width, height, pixels, channels=channels)


def _packed_pixels(bitmap: pdfium.PdfBitmap) -> bytearray | None:
    """The bitmap's rows without stride padding, as its one copy.

    Called with the lock held: it reads PDFium's buffer.
    """
    width, height = bitmap.width, bitmap.height
    stride, channels = bitmap.stride, bitmap.n_channels
    row_size = width * channels
    if width <= 0 or height <= 0 or channels not in (1, 3, 4):
        return None
    buffer = memoryview(bitmap.buffer).cast("B")
    if stride < row_size or len(buffer) < stride * height:
        return None
    if stride == row_size:
        return bytearray(buffer[: row_size * height])
    return bytearray().join(buffer[y : y + row_size] for y in range(0, stride * height, stride))


def read_pdf(data: bytes) -> DocumentReading:
    """A PDF's text layer, page after page, plus any header logo on page 1."""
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
            try:
                text = document_text(document, max_chars=MAX_TEXT)
            except OverflowError:
                raise too_long() from None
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
