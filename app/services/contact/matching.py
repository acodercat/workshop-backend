"""The canonical form of phone numbers, and what it is compared with.

Two contacts are the same person by a phone number or an email address
they share, never by name. Both are stored in one canonical form, so that
comparison is a plain array overlap in SQL, and a search typed like a
number is matched by its digits (``app/services/contact/contacts.py``).
Pure, so the rules are pinned by tests without a database.
"""

import re

_NOT_A_DIAL_DIGIT = re.compile(r"\D")
# Digits and what people type between them; nothing else.
_TYPED_LIKE_A_NUMBER = re.compile(r"[\d\s+\-().]+")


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


def phone_query(search: str) -> str | None:
    """The digits to look for among phone numbers, when ``search`` is typed
    like one — ``9123 4567``, ``+852-9123`` — and ``None`` otherwise.

    A search with anything else in it is not a number: the digits of
    ``张伟2`` or ``Room 1`` would match every phone that contains them.
    """
    if not _TYPED_LIKE_A_NUMBER.fullmatch(search.strip()):
        return None
    return _NOT_A_DIAL_DIGIT.sub("", search) or None


def distinct(values: list[str]) -> list[str]:
    """``values`` without repeats, in the order first given."""
    return list(dict.fromkeys(values))
