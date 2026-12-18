"""Bounded PDF text extraction for document previews and meeting templates."""

import threading

import pypdfium2 as pdfium

# PDFium must not run on two threads at once, not even for two documents
# (pypdfium2: "Incompatibility with Threading"), and documents are read on
# ``asyncio.to_thread``'s pool. Every PDFium call here is made holding it.
PDFIUM_LOCK = threading.Lock()


def pdf_text(data: bytes, *, max_pages: int, max_chars: int) -> str:
    """A PDF's text layer, page after page. A scan has none, and reads as
    empty."""
    with PDFIUM_LOCK:
        try:
            document = pdfium.PdfDocument(data)
        except pdfium.PdfiumError:
            raise ValueError("The PDF file is malformed.") from None
        try:
            if len(document) > max_pages:
                raise OverflowError("Too many PDF pages.")
            return document_text(document, max_chars=max_chars)
        except pdfium.PdfiumError:
            raise ValueError("The PDF file is malformed.") from None
        finally:
            document.close()


def document_text(document: pdfium.PdfDocument, *, max_chars: int) -> str:
    """Read the text layer while the caller holds PDFIUM_LOCK."""
    pages: list[str] = []
    remaining = max_chars
    for index in range(len(document)):
        page = document[index]
        try:
            textpage = page.get_textpage()
            try:
                # Counted before it is extracted: the count is what
                # bounds the work.
                remaining -= textpage.count_chars()
                if remaining < 0:
                    raise OverflowError("Too much PDF text.")
                pages.append(textpage.get_text_range())
            finally:
                textpage.close()
        finally:
            page.close()
    return "\n".join(line for page in pages for line in page.splitlines() if line.strip())
