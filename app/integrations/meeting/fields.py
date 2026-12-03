"""Reading a field out of one of Meeting's JSON answers.

Meeting spells a field several ways (snake and camel case, alternative
names) and sends numbers and numeric strings interchangeably, so a field is
looked up under every spelling and read as text the way Meeting's own
JavaScript client would print it. Shared by every reader of its answers.
"""

import math
from typing import Any

Row = dict[str, Any]


def row_of(value: Any) -> Row:
    """``value`` if it is a JSON object, else an empty one."""
    return value if isinstance(value, dict) else {}


def coalesce(*values: Any) -> Any:
    """JavaScript's ``??`` chain: the first value that is not ``None``."""
    return next((value for value in values if value is not None), None)


def raw_text(row: Row, *keys: str) -> str:
    """The first of ``keys`` holding non-blank text, exactly as sent — a
    meeting's title and minutes are shown as Meeting has them; else ``""``."""
    for key in keys:
        text = _scalar_text(row.get(key))
        if text is not None and text.strip():
            return text
    return ""


def first_text(row: Row, *keys: str) -> str:
    """As :func:`raw_text`, trimmed."""
    return raw_text(row, *keys).strip()


def _scalar_text(value: Any) -> str | None:
    """A string or number as JavaScript would print it, else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        return str(int(value)) if value.is_integer() else repr(value)
    return None
