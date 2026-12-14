"""Filename helpers shared across upload, session-file, and listing code.

``validate_input_filename`` guards user-supplied names — uploads are
staged by agent-worker under a fixed sandbox input directory, so a name
accepted here must not later escape it. ``filename_from_key`` recovers a
display name from a storage key for rows that store no filename of their own.
``fit_filename`` shortens a name to a column's length.
"""

import re
from collections.abc import Collection
from pathlib import PurePosixPath


class InvalidFilenameError(ValueError):
    """Raised when a user-supplied filename is not a safe basename."""


def validate_input_filename(filename: object) -> str:
    """Return ``filename`` iff it is a safe single path component.

    Rejects absolute paths, nested paths, dot components, Windows-style
    separators, NUL bytes, and non-strings. The returned string is safe
    to append below the worker sandbox input directory.
    """
    if not isinstance(filename, str):
        raise InvalidFilenameError(f"Invalid filename: {filename!r}")

    path = PurePosixPath(filename)
    if (
        not filename
        or filename in {".", ".."}
        or path.is_absolute()
        or path.name != filename
        or "\\" in filename
        or "\0" in filename
    ):
        raise InvalidFilenameError(f"Invalid filename: {filename!r}")
    return filename


# A filename column's length (``String(255)``): a common filesystem's limit
# on one name.
_MAX_FILENAME_LENGTH = 255


def fit_filename(filename: str) -> str:
    """``filename`` cut to a filename column's length, keeping its
    extension, so the shortened name still opens as the same kind of file.
    A name with no extension, or a "extension" too long to be one, is cut
    like any other text."""
    if len(filename) <= _MAX_FILENAME_LENGTH:
        return filename
    stem, dot, extension = filename.rpartition(".")
    if not dot or not stem or len(extension) >= _MAX_FILENAME_LENGTH // 2:
        return filename[:_MAX_FILENAME_LENGTH]
    return f"{stem[: _MAX_FILENAME_LENGTH - len(extension) - 1]}.{extension}"


def numbered_name(filename: str, taken: Collection[str], *, start: int = 2) -> str:
    """``filename`` while ``taken`` has no such name, else the first of
    ``name (start).ext``, … it has not: the number goes before
    the extension, and the name is cut to the column as :func:`fit_filename`
    cuts it."""
    if filename not in taken:
        return filename
    stem, extension = _numbering_parts(filename)
    number = start
    while True:
        suffix = f" ({number}){extension}"
        candidate = stem[: _MAX_FILENAME_LENGTH - len(suffix)] + suffix
        if candidate not in taken:
            return candidate
        number += 1


def numbered_names_prefix(filename: str) -> str:
    """What :func:`numbered_name` names for ``filename`` start with — through
    ``(9999)``, and ``filename`` itself — so the names taken are looked for
    among those: a long stem is cut to fit the number."""
    stem, extension = _numbering_parts(filename)
    return stem[: _MAX_FILENAME_LENGTH - len(f" (9999){extension}")]


def _numbering_parts(filename: str) -> tuple[str, str]:
    """``filename``'s stem and the extension a number goes before; a
    "extension" too long to be one is part of the stem."""
    extension = PurePosixPath(filename).suffix
    if len(extension) >= _MAX_FILENAME_LENGTH // 2:
        extension = ""
    return filename.removesuffix(extension), extension


_OUTPUT_INDEX_PREFIX = re.compile(r"^\d+_")


def filename_from_key(file_key: str) -> str:
    """Recover a display filename from a storage key, for rows that store no
    filename of their own.

    The name is the key's last segment — the original filename for uploads
    (``session-files/{uuid}/{name}``, legacy ``documents/...``). Tool
    outputs (``outputs/{sid}/{tool_use_id}/{idx}_{name}``) additionally
    carry the result-index prefix, dropped here.
    """
    name = file_key.rsplit("/", 1)[-1]
    if file_key.startswith("outputs/"):
        name = _OUTPUT_INDEX_PREFIX.sub("", name, count=1)
    return name
