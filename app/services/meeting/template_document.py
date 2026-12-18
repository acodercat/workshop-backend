"""Shared output and limits for meeting template document readers."""

import re
from dataclasses import dataclass

from app.errors import TemplateImportUnreadableError
from app.schemas.meeting_library import LogoAlignment

MAX_TEXT = 100_000
MIN_LOGO_PX = 16


@dataclass(frozen=True)
class ExtractedLogo:
    """A raster header logo found inside an uploaded DOCX or PDF."""

    data: bytes
    alignment: LogoAlignment = "left"


@dataclass(frozen=True)
class DocumentReading:
    text: str
    logo: ExtractedLogo | None = None
    logo_unsupported: bool = False


def too_long() -> TemplateImportUnreadableError:
    return TemplateImportUnreadableError("The document's text is too long for a template.")


def collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()
