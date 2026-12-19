"""Object storage (S3-compatible, RustFS) — presigned URLs, uploads, downloads.

``UploadPolicy`` encapsulates per-asset-type config (bucket, extension →
Content-Type map, size cap). ``generate_upload_url`` mints presigned PUT URLs
for session-file uploads; skill bundles upload directly via the
backend (multipart POST). Generic ops (``upload``, ``download``,
``head_size``, ``delete``) take a policy so callers never touch raw
bucket names.

Orphan uploads: every browser upload is born tagged ``lifecycle=orphan``,
and a bucket lifecycle rule (``scripts/setup_bucket_lifecycle.py``) expires
tagged objects after a day. Whatever stores a key on a row calls
:func:`retain` before it commits, which removes the tag — so an upload
nothing ever referenced is reaped, and a referenced one never is.

Two clients: one on ``s3_endpoint`` for server-side calls, and one on
``s3_public_endpoint`` (falling back to ``s3_endpoint``) for URLs handed to
browsers — SigV4 signs the host, so a URL must be signed for the host it is
fetched from.
"""

import asyncio
import os
import threading
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.common.filenames import validate_input_filename
from app.errors import FileNotUploadedError, FileRetentionFailedError, FileTooLargeError
from app.schemas.file import UploadUrlResponse
from config import settings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


class FileObjectNotFoundError(ValueError):
    """The object doesn't exist (e.g. a presigned upload never happened).
    Translates the S3 404 at the storage boundary so callers don't import
    botocore. ``confirmed_sizes`` turns it into
    :class:`~app.errors.FileNotUploadedError` at bind time.
    """

    def __init__(self, file_key: str) -> None:
        self.file_key = file_key
        super().__init__(f"No object for key {file_key!r}")


class InlinePreviewNotAllowedError(ValueError):
    """File type may not be served with an ``inline`` disposition → HTTP 415.

    Inline preview renders the object as active content on the storage
    origin; a script-bearing ``.svg`` would be stored XSS there.
    The client should use the download URL instead.
    """

    def __init__(self, ext: str) -> None:
        self.ext = ext
        super().__init__(f"{ext!r} cannot be previewed inline; download it instead")


# The only extensions that may be served with an ``inline`` disposition.
#
# An allow-list, and it has to be: uploads accept any extension now, so a
# deny-list would have to enumerate every scriptable type the browser
# might ever execute on the storage origin (``.html``, ``.svg``,
# ``.xhtml``, ``.xml``, ``.mjs``, whatever ships next) and would be one
# omission away from stored XSS on our own domain. Inverting it means a
# type nobody vetted downloads instead of rendering — the safe default,
# and the only thing that changes for the user is one click.
#
# ``.html`` is here because it *is* the intended payload: agent-produced
# web deliverables render in an iframe, which is what this whole path
# exists for. It is also the reason the list can't simply be "images":
# raster images are inert, but HTML is not, and it is trusted here
# because the worker wrote it — not because someone uploaded it.
_INLINE_ALLOWED_EXTENSIONS = frozenset(
    {".html", ".htm", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
)


UPLOAD_URL_TTL_SECONDS = 15 * 60
_DOWNLOAD_URL_TTL_SECONDS = 60 * 60

# The tag a browser upload is born with; the bucket expires objects carrying it.
ORPHAN_TAG = ("lifecycle", "orphan")
_ORPHAN_TAGGING = "=".join(ORPHAN_TAG)


@dataclass(frozen=True)
class UploadPolicy:
    """Per-asset-type config scoping all storage operations."""

    bucket_name: str
    key_prefix: str
    max_bytes: int
    # extension → content-type. For session files this is a *lookup table*,
    # not a gate: an extension missing from it uploads as
    # ``application/octet-stream``. ``SKILL_POLICY`` still treats it as an
    # allow-list — see ``skill_registration._canonical_ext``.
    allowed_types: dict[str, str]


# Session file uploads (any extension, capped by ``max_file_bytes``). The
# ``key_prefix`` matches the ``SessionFile`` DB model. Pre-existing
# objects keep their ``documents/...`` keys — file_storage operations
# read full keys from the DB and never parse the prefix, so the two
# prefixes coexist on the bucket without code changes.
SESSION_FILE_POLICY = UploadPolicy(
    bucket_name=settings.s3_document_bucket,
    key_prefix="session-files",
    max_bytes=settings.max_file_bytes,
    allowed_types={
        # documents
        ".pdf": "application/pdf",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".doc": "application/msword",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".ppt": "application/vnd.ms-powerpoint",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        # spreadsheets
        ".csv": "text/csv",
        ".xls": "application/vnd.ms-excel",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        # data / config
        ".json": "application/json",
        ".yaml": "application/yaml",
        ".yml": "application/yaml",
        ".ipynb": "application/x-ipynb+json",
        # code
        ".py": "text/x-python",
        # archives
        ".zip": "application/zip",
        ".rar": "application/vnd.rar",
        ".7z": "application/x-7z-compressed",
        ".tar": "application/x-tar",
        ".gz": "application/gzip",
        ".tgz": "application/gzip",
        # images
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".svg": "image/svg+xml",
        ".heic": "image/heic",
        ".heif": "image/heif",
        # video
        ".webm": "video/webm",
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
        ".m4v": "video/x-m4v",
        ".mkv": "video/x-matroska",
        ".avi": "video/x-msvideo",
        # audio
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".oga": "audio/ogg",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".flac": "audio/flac",
        ".opus": "audio/opus",
        ".weba": "audio/webm",
        ".wma": "audio/x-ms-wma",
    },
)

# Meeting recordings uploaded to be handed to Meeting. Kept only until the
# archiver has put them into Meeting's own storage, or the recording fails
# for good; deleted either way. Unlike session files, ``allowed_types`` is
# an allow-list here (``recordings.media_extension`` enforces it): Meeting
# transcribes audio and video, nothing else. ``max_bytes`` is the larger of
# the audio and video caps; ``recordings`` holds each file to its own.
MEETING_MEDIA_POLICY = UploadPolicy(
    bucket_name=settings.s3_document_bucket,
    key_prefix="meeting-media",
    max_bytes=max(settings.meeting_max_audio_bytes, settings.meeting_max_video_bytes),
    allowed_types={
        ".mp3": "audio/mpeg",
        ".mpga": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".flac": "audio/flac",
        ".webm": "video/webm",
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
        ".mpeg": "video/mpeg",
    },
)

# Skill uploads (zip bundle or bare SKILL.md, separate bucket). 50 MiB cap
# matches the Agent Skills standard's maximum upload size.
SKILL_POLICY = UploadPolicy(
    bucket_name=settings.s3_skill_bucket,
    key_prefix="user_skills",
    max_bytes=50 * 1024 * 1024,
    allowed_types={
        ".zip": "application/zip",
        ".skill": "application/zip",  # a ``.skill`` is a renamed zip (portable Agent Skills package)
        ".md": "text/markdown",
    },
)

# Header logos for meeting summary templates and meeting minutes. Stored in
# the document bucket so newly staged logos inherit the bucket's 1-day orphan
# expiry rule until retained by a saved template or meeting minutes. Only
# raster formats supported by both browsers and Word (docx ImageRun) are kept.
MEETING_LOGO_POLICY = UploadPolicy(
    bucket_name=settings.s3_document_bucket,
    key_prefix="meeting-logos",
    max_bytes=2 * 1024 * 1024,
    allowed_types={
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    },
)


_S3_CONFIG = Config(signature_version="s3v4", s3={"addressing_style": "path"})
_clients_lock = threading.Lock()


@cache
def _client_for(endpoint: str) -> "S3Client":
    with _clients_lock:  # boto3 client creation is not thread-safe
        return boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            region_name=settings.s3_region,
            config=_S3_CONFIG,
        )


def _ops_client() -> "S3Client":
    """Client for server-side calls (get/put/head/delete)."""
    return _client_for(settings.s3_endpoint)


def _signing_client() -> "S3Client":
    """Client for presigned URLs handed to browsers."""
    return _client_for(settings.s3_public_endpoint or settings.s3_endpoint)


def generate_upload_url(
    filename: str,
    size_bytes: int,
    policy: UploadPolicy,
) -> UploadUrlResponse:
    """Validate + mint a presigned PUT URL per *policy*."""
    if size_bytes > policy.max_bytes:
        raise FileTooLargeError(size_bytes, policy.max_bytes)
    filename = validate_input_filename(filename)
    ext = os.path.splitext(filename)[1].lower()
    # Any extension uploads. The table still supplies a precise
    # Content-Type where we know one — it is signed into the URL and
    # becomes the object's stored type, which is what later decides
    # whether a browser renders or downloads it — and everything else
    # gets the inert generic. Nothing about "can this be uploaded"
    # depends on the extension any more; what a file is *allowed to do*
    # afterwards is decided at the point of use (see
    # ``_INLINE_ALLOWED_EXTENSIONS`` for the inline-preview gate).
    content_type = policy.allowed_types.get(ext, "application/octet-stream")
    file_key = f"{policy.key_prefix}/{uuid.uuid4()}/{filename}"
    # An orphan until something keeps it (:func:`retain`).
    return _presigned_put(policy, file_key, content_type, tagging=_ORPHAN_TAGGING)


def generate_overwrite_url(
    file_key: str, size_bytes: int, policy: UploadPolicy
) -> UploadUrlResponse:
    """Mint a presigned PUT URL that replaces the bytes of *file_key*, an
    object already kept. Untagged, so it stays kept."""
    if size_bytes > policy.max_bytes:
        raise FileTooLargeError(size_bytes, policy.max_bytes)
    # A key ends in the file's name (:func:`generate_upload_url`).
    ext = os.path.splitext(file_key)[1].lower()
    content_type = policy.allowed_types.get(ext, "application/octet-stream")
    return _presigned_put(policy, file_key, content_type, tagging=None)


def _presigned_put(
    policy: UploadPolicy, file_key: str, content_type: str, *, tagging: str | None
) -> UploadUrlResponse:
    params = {"Bucket": policy.bucket_name, "Key": file_key, "ContentType": content_type}
    # Signed into the URL: the PUT must send exactly these headers.
    headers = {"Content-Type": content_type}
    if tagging is not None:
        params["Tagging"] = headers["x-amz-tagging"] = tagging
    upload_url = _signing_client().generate_presigned_url(
        "put_object", Params=params, ExpiresIn=UPLOAD_URL_TTL_SECONDS
    )
    return UploadUrlResponse(
        upload_url=upload_url,
        file_key=file_key,
        content_type=content_type,
        headers=headers,
        expires_in=UPLOAD_URL_TTL_SECONDS,
    )


async def confirmed_sizes(policy: UploadPolicy, file_keys: list[str]) -> list[int]:
    """Each key's true size in storage, in the order given.

    The one place a persisted ``size_bytes`` becomes trustworthy. A client's
    declared size is a claim, and a low one slips past both the per-file cap
    and the per-user quota, which sums the column — so every write path that
    stores a size reconciles it here rather than each re-deriving how.

    Raises :class:`FileNotUploadedError` for a key with no object — the
    presigned upload never completed — and :class:`FileTooLargeError` for one
    over the policy's cap. Both are typed application errors, so every caller
    can let them propagate: that "no object" means "not uploaded" is decided
    once, here, rather than re-translated at each write path.

    Blocking boto3, threaded and fanned out, so N keys cost about one HEAD's
    latency rather than N serial ones. A single failure is raised rather than
    collected: none of the callers can store a partial set.
    """
    if not file_keys:
        return []
    sizes = await asyncio.gather(
        *(asyncio.to_thread(head_size, policy, key) for key in file_keys),
        return_exceptions=True,
    )
    confirmed: list[int] = []
    for size in sizes:
        if isinstance(size, FileObjectNotFoundError):
            raise FileNotUploadedError(f"file_key {size.file_key!r} was not uploaded") from size
        if isinstance(size, BaseException):
            raise size
        if size > policy.max_bytes:
            raise FileTooLargeError(size, policy.max_bytes)
        confirmed.append(size)
    return confirmed


async def retain(policy: UploadPolicy, file_keys: Collection[str]) -> None:
    """Take uploads off the orphan-expiry rule by removing their tag.

    Called by every path that stores an uploaded key on a row, before it
    commits: a key left tagged is deleted by the bucket about a day later,
    under the row. Idempotent, so a refused request can simply be retried.

    Raises :class:`FileNotUploadedError` for a key with no object, as
    :func:`confirmed_sizes` does, and :class:`FileRetentionFailedError` when
    storage refuses.
    """
    results = await asyncio.gather(
        *(asyncio.to_thread(_untag, policy, key) for key in file_keys),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, FileObjectNotFoundError):
            raise FileNotUploadedError(f"file_key {result.file_key!r} was not uploaded") from result
        if isinstance(result, (BotoCoreError, ClientError)):
            raise FileRetentionFailedError("Storage would not keep the file.") from result
        if isinstance(result, BaseException):
            raise result


def _untag(policy: UploadPolicy, file_key: str) -> None:
    try:
        _ops_client().delete_object_tagging(Bucket=policy.bucket_name, Key=file_key)
    except ClientError as exc:
        if _is_not_found(exc):
            raise FileObjectNotFoundError(file_key) from exc
        raise


def _is_not_found(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound")


def download(policy: UploadPolicy, file_key: str, *, max_bytes: int | None = None) -> bytes:
    """Read an object's bytes into memory.

    ``max_bytes`` bounds the read for a caller whose limit is below what an
    upload may hold. The size is the one this response declares, so unlike an
    earlier ``head_size`` it cannot be outrun by an upload that overwrites the
    object in between: :class:`FileTooLargeError` is raised with nothing read.
    """
    response = _ops_client().get_object(Bucket=policy.bucket_name, Key=file_key)
    # Closed either way: a refused body would otherwise hold its connection.
    with response["Body"] as body:
        if max_bytes is not None and response["ContentLength"] > max_bytes:
            raise FileTooLargeError(response["ContentLength"], max_bytes)
        return body.read()


def head_size(policy: UploadPolicy, file_key: str) -> int:
    """Return the actual byte size of an object.

    Raises :class:`FileObjectNotFoundError` if the object doesn't exist
    (a presigned upload that never happened) — the caller reconciles the
    trusted-at-mint client size against this real size. A missing bucket
    propagates: that is a deployment fault, not a missing upload. Blocking
    boto3 call; run it off the event loop (``asyncio.to_thread``).
    """
    client = _ops_client()
    try:
        head = client.head_object(Bucket=policy.bucket_name, Key=file_key)
    except ClientError as exc:
        if not _is_not_found(exc):
            raise
        # A HEAD 404 has no body, so a missing bucket looks the same; this
        # raises for one.
        client.head_bucket(Bucket=policy.bucket_name)
        raise FileObjectNotFoundError(file_key) from exc
    return head["ContentLength"]


def upload(policy: UploadPolicy, file_key: str, data: bytes) -> None:
    """Write (or overwrite) an object in the policy's bucket."""
    ext = os.path.splitext(file_key)[1].lower()
    _ops_client().put_object(
        Bucket=policy.bucket_name,
        Key=file_key,
        Body=data,
        ContentType=policy.allowed_types.get(ext, "application/octet-stream"),
    )


def upload_orphan(
    policy: UploadPolicy, file_key: str, data: bytes, *, content_type: str | None = None
) -> None:
    """Write an object tagged for orphan expiry until :func:`retain` untags it."""
    ext = os.path.splitext(file_key)[1].lower()
    _ops_client().put_object(
        Bucket=policy.bucket_name,
        Key=file_key,
        Body=data,
        ContentType=content_type or policy.allowed_types.get(ext, "application/octet-stream"),
        Tagging=_ORPHAN_TAGGING,
    )


def copy(policy: UploadPolicy, source_key: str, file_key: str) -> None:
    """Copy an object within the policy's bucket, server-side: the bytes
    never pass through this process."""
    _ops_client().copy_object(
        Bucket=policy.bucket_name,
        Key=file_key,
        CopySource={"Bucket": policy.bucket_name, "Key": source_key},
    )


def delete(policy: UploadPolicy, file_key: str) -> None:
    """Delete an object; a missing key is a no-op."""
    _ops_client().delete_object(Bucket=policy.bucket_name, Key=file_key)


def generate_download_url(
    policy: UploadPolicy,
    file_key: str,
    filename: str,
    *,
    expires_in: int = _DOWNLOAD_URL_TTL_SECONDS,
) -> tuple[str, int]:
    """Presigned GET URL with Content-Disposition for browser save-as.

    ``filename`` is what the browser saves as — typically derived from
    a human-friendly identifier (skill slug, original document name)
    rather than the UUID-suffixed key, which is meaningless to the user.
    ``expires_in`` is in seconds (SigV4 caps it at 7 days); a link the
    page fetches on demand keeps the short default.
    """
    url = _signing_client().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": policy.bucket_name,
            "Key": file_key,
            "ResponseContentDisposition": (
                f"attachment; filename*=UTF-8''{quote(filename, safe='')}"
            ),
        },
        ExpiresIn=expires_in,
    )
    return url, expires_in


def generate_inline_url(policy: UploadPolicy, file_key: str) -> tuple[str, int]:
    """Presigned GET URL the browser renders **inline** — for HTML previews.

    The mirror image of :func:`generate_download_url`: instead of forcing
    ``attachment`` (save-as), it signs ``inline`` so the object loads as a
    page inside an ``<iframe src>``. Serving it from the storage origin —
    not the app's — is the whole point: relative links in the delivered
    HTML resolve against storage, so the page can't navigate the frame back
    into the app and render the app nested inside itself.

    The response Content-Type is the object's *stored* one — delivered
    ``.html`` is uploaded as ``text/html``. HTML-only by design; binary
    previews (PDF / Office) fetch bytes through their own viewer and
    ignore Content-Disposition, so they keep using the download URL.

    Raises :class:`InlinePreviewNotAllowedError` for anything outside
    ``_INLINE_ALLOWED_EXTENSIONS`` — serving an unvetted type inline on the
    storage origin would be stored XSS. The single choke point for both
    the session and share preview endpoints, so neither can mint an inline
    URL for one.
    """
    ext = os.path.splitext(file_key)[1].lower()
    if ext not in _INLINE_ALLOWED_EXTENSIONS:
        raise InlinePreviewNotAllowedError(ext)
    url = _signing_client().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": policy.bucket_name,
            "Key": file_key,
            "ResponseContentDisposition": "inline",
        },
        ExpiresIn=_DOWNLOAD_URL_TTL_SECONDS,
    )
    return url, _DOWNLOAD_URL_TTL_SECONDS
