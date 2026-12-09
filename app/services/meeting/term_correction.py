"""Correcting what speech recognition misheard, by the user's terms.

A term is a correct spelling and the ways recognition gets it wrong — its
variants. Correcting replaces each variant with its spelling: Chinese as
written, Latin only as whole words and in any case, and a space inside a
variant matching any run of whitespace. Text already spelled as a term is
left as it is, even where a variant lies inside it. Nothing is guessed, so
the same text and terms always correct the same way. Saving a term refuses
one that clashes with another (:func:`app.services.meeting.terms.create`);
should clashing terms meet here anyway, a variant two terms claim, or that
is another term's spelling, is not used, since which is meant cannot be
told.
"""

import re
from collections.abc import Iterable

from app.schemas.meeting import CorrectedPart

_LATIN_EDGE = re.compile(r"[A-Za-z0-9]")


class Corrector:
    """Corrects text by a set of terms, each a spelling and its variants."""

    def __init__(self, terms: Iterable[tuple[str, Iterable[str]]]) -> None:
        terms = [(spelling, list(variants)) for spelling, variants in terms]
        spellings = {match_key(spelling): spelling for spelling, _ in terms}
        claims: dict[str, set[str]] = {}
        for spelling, variants in terms:
            for variant in variants:
                key = match_key(variant)
                if key and spellings.get(key, spelling) == spelling:
                    claims.setdefault(key, set()).add(spelling)
        self._spellings = {
            key: claimed.pop() for key, claimed in claims.items() if len(claimed) == 1
        }
        # Spellings are matched too, and kept: a variant inside one ("Office"
        # in "HKGAI Office") would otherwise correct text already right.
        # Longest first, so where they overlap the longer one is used.
        keys = dict.fromkeys([*self._spellings, *spellings])
        self._pattern = (
            re.compile(
                "|".join(_pattern(key) for key in sorted(keys, key=len, reverse=True)),
                re.IGNORECASE,
            )
            if self._spellings
            else None
        )

    def parts(self, text: str) -> list[CorrectedPart]:
        """``text`` corrected, as runs that say which were replaced."""
        if self._pattern is None:
            return [CorrectedPart(text=text)] if text else []
        parts: list[CorrectedPart] = []
        plain_from = 0
        for match in self._pattern.finditer(text):
            heard = match.group()
            spelling = self._spellings.get(match_key(heard))
            if spelling is None or heard == spelling:
                continue
            if match.start() > plain_from:
                parts.append(CorrectedPart(text=text[plain_from : match.start()]))
            parts.append(CorrectedPart(text=spelling, original=heard))
            plain_from = match.end()
        if plain_from < len(text):
            parts.append(CorrectedPart(text=text[plain_from:]))
        return parts

    def correct(self, text: str) -> str:
        return "".join(part.text for part in self.parts(text))


def match_key(text: str) -> str:
    """How a spelling or variant is matched: in one case, its whitespace as
    single spaces. Two that share a key are the same to correcting."""
    return " ".join(text.split()).casefold()


def _pattern(key: str) -> str:
    """Matching the variant known as ``key``: its spaces as any whitespace,
    and a Latin edge only at a word's edge — ``AI`` is not in ``SAID``."""
    body = r"\s+".join(re.escape(word) for word in key.split(" "))
    if _LATIN_EDGE.match(key[0]):
        body = rf"(?<![A-Za-z0-9]){body}"
    if _LATIN_EDGE.match(key[-1]):
        body = rf"{body}(?![A-Za-z0-9])"
    return body
