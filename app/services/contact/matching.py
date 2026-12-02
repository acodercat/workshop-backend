"""How two contacts are told to be the same person.

By a phone number or an email address they share, never by name. Both are
compared in one canonical form, and stored in it, so the comparison is a
plain array overlap in SQL (``app/services/contact/contacts.py``). Pure, so
the rules are pinned by tests without a database.
"""

import re

_NOT_A_DIAL_DIGIT = re.compile(r"\D")


def normalize_phone(phone: str) -> str:
    """A phone number as its digits, keeping a leading ``+``.

    ``+852 9123-4567`` and ``+85291234567`` are one number; the spaces,
    dashes and brackets people type are formatting. An empty result means
    there was no number in it.
    """
    value = phone.strip()
    digits = _NOT_A_DIAL_DIGIT.sub("", value)
    if not digits:
        return ""
    return f"+{digits}" if value.startswith("+") else digits


def distinct(values: list[str]) -> list[str]:
    """``values`` without repeats, in the order first given."""
    return list(dict.fromkeys(values))
