"""Header logo images for meeting summary templates and meeting minutes.

Logos are stored in object storage under :data:`MEETING_LOGO_POLICY` and
tracked by :class:`MeetingLogo`. Newly uploaded or import-extracted logos
start tagged ``lifecycle=orphan`` so abandoned drafts expire after a day;
binding a logo to a saved template or meeting minutes validates ownership
and calls :func:`file_storage.retain` to keep it permanently.

Image format and dimension inspection is pure Python (magic bytes + header
parsing) with no Pillow dependency, accepting only raster formats supported
by both browsers and Word's ``docx`` ``ImageRun``: PNG, JPEG, GIF and BMP.
SVG is refused to prevent stored XSS.
"""

import asyncio
import re
import struct
import uuid
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime

from botocore.exceptions import ClientError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    FileNotUploadedError,
    MeetingLogoNotFoundError,
    MeetingLogoTooLargeError,
    MeetingLogoUnreadableError,
    MeetingLogoUnsupportedError,
)
from app.models.meeting_library import MeetingLogo
from app.schemas.meeting_library import LogoAlignment, MinutesLogo
from app.services import file_storage

MAX_LOGO_BYTES = file_storage.MEETING_LOGO_POLICY.max_bytes
MAX_LOGO_DIMENSION = 10_000

_JPEG_SOF_MARKERS = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)
_JPEG_STANDALONE_MARKERS = frozenset({0x01, *range(0xD0, 0xD9)})


@dataclass(frozen=True)
class ImageSpec:
    content_type: str
    extension: str
    width: int
    height: int


def too_large() -> MeetingLogoTooLargeError:
    return MeetingLogoTooLargeError(
        f"The logo image is larger than {MAX_LOGO_BYTES // (1024 * 1024)} MB."
    )


def inspect_image(data: bytes) -> ImageSpec:
    """Validate ``data`` as PNG, JPEG, GIF or BMP and read its dimensions."""
    if not data:
        raise MeetingLogoUnreadableError("The logo image is empty.")
    if len(data) > MAX_LOGO_BYTES:
        raise too_large()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        width, height = _png_size(data)
        return _checked("image/png", ".png", width, height)
    if data.startswith(b"\xff\xd8"):
        width, height = _jpeg_size(data)
        return _checked("image/jpeg", ".jpg", width, height)
    if data.startswith((b"GIF87a", b"GIF89a")):
        width, height = _gif_size(data)
        return _checked("image/gif", ".gif", width, height)
    if data.startswith(b"BM"):
        width, height = _bmp_size(data)
        return _checked("image/bmp", ".bmp", width, height)
    raise MeetingLogoUnsupportedError("Only PNG, JPEG, GIF and BMP logo images are supported.")


def _checked(content_type: str, extension: str, width: int, height: int) -> ImageSpec:
    if not (1 <= width <= MAX_LOGO_DIMENSION and 1 <= height <= MAX_LOGO_DIMENSION):
        raise MeetingLogoUnreadableError("The logo image has invalid dimensions.")
    return ImageSpec(content_type=content_type, extension=extension, width=width, height=height)


def _png_size(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[12:16] != b"IHDR":
        raise MeetingLogoUnreadableError("The PNG logo header is malformed.")
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def _jpeg_size(data: bytes) -> tuple[int, int]:
    pos = 2
    end = len(data)
    while pos < end:
        while pos < end and data[pos] != 0xFF:
            pos += 1
        while pos < end and data[pos] == 0xFF:
            pos += 1
        if pos >= end:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD9, 0xDA):  # EOI / SOS
            break
        if marker in _JPEG_STANDALONE_MARKERS:
            continue
        if pos + 2 > end:
            break
        length = struct.unpack(">H", data[pos : pos + 2])[0]
        if length < 2 or pos + length > end:
            break
        if marker in _JPEG_SOF_MARKERS:
            if length < 7:
                break
            height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
            return int(width), int(height)
        pos += length
    raise MeetingLogoUnreadableError("The JPEG logo header is malformed.")


def _gif_size(data: bytes) -> tuple[int, int]:
    if len(data) < 10:
        raise MeetingLogoUnreadableError("The GIF logo header is malformed.")
    width, height = struct.unpack("<HH", data[6:10])
    return int(width), int(height)


def _bmp_size(data: bytes) -> tuple[int, int]:
    if len(data) < 26:
        raise MeetingLogoUnreadableError("The BMP logo header is malformed.")
    dib_size = struct.unpack("<I", data[14:18])[0]
    if dib_size == 12:
        width, height = struct.unpack("<HH", data[18:22])
        return int(width), int(height)
    width, height = struct.unpack("<ii", data[18:26])
    return int(width), abs(int(height))


def encode_png(width: int, height: int, pixels: bytes | bytearray, *, channels: int) -> bytes:
    """Encode raw scanline pixels (grayscale, RGB or RGBA) as a valid PNG.

    Rows are fed to the compressor one at a time, so encoding never holds a
    second copy of the image.
    """
    color_type = {1: 0, 3: 2, 4: 6}.get(channels)
    if color_type is None or width <= 0 or height <= 0:
        raise ValueError("Unsupported PNG encoding parameters.")
    row_bytes = width * channels
    if len(pixels) != row_bytes * height:
        raise ValueError("Pixel buffer size does not match dimensions.")
    rows = memoryview(pixels)
    compressor = zlib.compressobj(level=6)
    compressed = bytearray()
    for start in range(0, row_bytes * height, row_bytes):
        compressed += compressor.compress(b"\x00")  # filter type None
        compressed += compressor.compress(rows[start : start + row_bytes])
    compressed += compressor.flush()

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", bytes(compressed))
        + chunk(b"IEND", b"")
    )


# The minutes editor stores an uploaded picture as a Markdown image whose
# destination is this path. Matching Markdown image syntax (not bare paths
# in prose) ensures saving retains embedded pictures without rejecting text
# that merely mentions the URL.
_MINUTES_IMAGE_LOGO = re.compile(
    r"!\[[^\]]*\]\(\s*<?/api/meeting-library/logos/"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r">?(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
)


def referenced_logo_ids(content: str) -> list[str]:
    """Logo ids a minutes document embeds as Markdown images, once in order."""
    seen: list[str] = []
    for raw_id in _MINUTES_IMAGE_LOGO.findall(content):
        logo_id = raw_id.lower()
        if logo_id not in seen:
            seen.append(logo_id)
    return seen


async def retain_referenced(db: AsyncSession, user_id: int, content: str) -> None:
    """Keep pictures embedded in ``content`` past the orphan-upload expiry.

    The same retain a header logo gets when it is bound. A picture that is
    not this user's, or whose upload already expired, refuses the save.
    """
    for logo_id in referenced_logo_ids(content):
        await resolve_and_retain(db, user_id, MinutesLogo(id=logo_id))


def _parse_id(logo_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(logo_id)
    except ValueError:
        raise MeetingLogoNotFoundError("No such logo.") from None


def to_schema(row: MeetingLogo, alignment: LogoAlignment = "left") -> MinutesLogo:
    return MinutesLogo(
        id=str(row.id),
        alignment=alignment,
        width=row.width,
        height=row.height,
    )


async def stage_upload(
    db: AsyncSession,
    user_id: int,
    data: bytes,
    *,
    alignment: LogoAlignment = "left",
) -> MinutesLogo:
    """Validate and store a newly uploaded or extracted logo as an orphan
    object until a template or meeting save retains it. The caller commits."""
    spec = inspect_image(data)
    logo_id = uuid.uuid4()
    file_key = f"{file_storage.MEETING_LOGO_POLICY.key_prefix}/{logo_id}{spec.extension}"
    await asyncio.to_thread(
        file_storage.upload_orphan,
        file_storage.MEETING_LOGO_POLICY,
        file_key,
        data,
        content_type=spec.content_type,
    )
    row = MeetingLogo(
        id=logo_id,
        user_id=user_id,
        file_key=file_key,
        content_type=spec.content_type,
        width=spec.width,
        height=spec.height,
        size_bytes=len(data),
    )
    db.add(row)
    await db.flush()
    return to_schema(row, alignment)


async def _owned_row(db: AsyncSession, user_id: int, logo_id: str) -> MeetingLogo:
    key = _parse_id(logo_id)
    row = (
        await db.execute(
            select(MeetingLogo).where(MeetingLogo.id == key, MeetingLogo.user_id == user_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise MeetingLogoNotFoundError("No such logo.")
    return row


async def resolve_and_retain(
    db: AsyncSession, user_id: int, ref: MinutesLogo
) -> tuple[MeetingLogo, MinutesLogo]:
    """Verify ``ref.id`` belongs to ``user_id``, take its object off the
    orphan-expiry rule when needed, and return the row alongside the
    authoritative :class:`MinutesLogo`. The caller commits."""
    row = await _owned_row(db, user_id, ref.id)
    if row.retained_at is None:
        try:
            await file_storage.retain(file_storage.MEETING_LOGO_POLICY, [row.file_key])
        except FileNotUploadedError:
            raise MeetingLogoNotFoundError("The logo upload expired; upload it again.") from None
        row.retained_at = datetime.now(UTC)
        await db.flush()
    return row, to_schema(row, ref.alignment)


async def read_bytes(db: AsyncSession, user_id: int, logo_id: str) -> tuple[bytes, str]:
    """Read a user's logo bytes and content type from object storage."""
    row = await _owned_row(db, user_id, logo_id)
    try:
        data = await asyncio.to_thread(
            file_storage.download, file_storage.MEETING_LOGO_POLICY, row.file_key
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in ("404", "NoSuchKey", "NotFound"):
            raise MeetingLogoNotFoundError("No such logo.") from None
        raise
    return data, row.content_type
