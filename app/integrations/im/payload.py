"""Reading the JSON a platform sends, whose shape nobody checks before us.

A field may be missing, ``null``, or of another type than its platform's
documentation (where there is any) says. These read it as what the caller
expects or as empty, so one odd message cannot raise out of a parser — in a
feed that would end the channel, and a channel reopened from the same
cursor gets the same message again.
"""

from typing import Any


def as_object(value: Any) -> dict[str, Any]:
    """``value`` if it is a JSON object, else an empty one."""
    return value if isinstance(value, dict) else {}


def as_objects(value: Any) -> list[dict[str, Any]]:
    """The JSON objects in ``value`` if it is an array; anything else in it,
    or anything else instead of it, is skipped."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def as_int(value: Any) -> int | None:
    """``value`` as a whole number — a JSON number, or a string of digits as
    some platforms send them — or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None
