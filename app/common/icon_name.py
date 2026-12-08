"""Icon names shared by every row that carries an icon (project, skill).

An icon is named, not drawn, here: a row stores a lowercase kebab-case name
from the client's catalog, and the client draws it. Only the name's shape is
checked on this side — which names exist is the client's catalog, so adding
an icon is a frontend change, and a name the client no longer knows falls
back to its default there.
"""

import re
from typing import Annotated

from pydantic import Field

ICON_NAME_MAX_LENGTH = 32
_ICON_NAME_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"
_ICON_NAME_RE = re.compile(_ICON_NAME_PATTERN)

IconName = Annotated[str, Field(max_length=ICON_NAME_MAX_LENGTH, pattern=_ICON_NAME_PATTERN)]


def is_icon_name(value: object) -> bool:
    """Whether *value* is shaped like an icon name — for input that does not
    pass through a schema, such as a skill bundle's frontmatter."""
    return (
        isinstance(value, str)
        and len(value) <= ICON_NAME_MAX_LENGTH
        and _ICON_NAME_RE.fullmatch(value) is not None
    )
