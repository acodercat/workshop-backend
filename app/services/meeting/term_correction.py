"""Correcting what speech recognition misheard, by the user's terms.

A term is a correct spelling and the ways recognition gets it wrong — its
variants. Correcting replaces each variant with its spelling: Chinese as
written, Latin only as whole words and in any case, and a space inside a
variant matching any run of whitespace. Nothing is guessed, so the same
text and terms always correct the same way, and a variant is not used when
correcting by it could be wrong:

- one that two terms claim, since which is meant cannot be told;
- one that is another term's spelling, which is a word the user wants;
- one whose numbers or negation differ from its spelling's, since that
  would change what was said rather than how it is spelled.
"""

import re
from collections.abc import Iterable

from app.schemas.meeting import CorrectedPart

# Words that turn a statement around: a correction must not add or drop one.
_NEGATION = re.compile(r"[不没沒未非无無别別勿莫]|\b(?:not|no|never|none|nor)\b", re.IGNORECASE)
_DIGITS = re.compile(r"\d+")
_LATIN_EDGE = re.compile(r"[A-Za-z0-9]")


class Corrector:
    """Corrects text by a set of terms, each a spelling and its variants."""

    def __init__(self, terms: Iterable[tuple[str, Iterable[str]]]) -> None:
        terms = [(spelling, list(variants)) for spelling, variants in terms]
        spellings = {_key(spelling): spelling for spelling, _ in terms}
        claims: dict[str, set[str]] = {}
        for spelling, variants in terms:
            for variant in variants:
                key = _key(variant)
                if (
                    key
                    and spellings.get(key, spelling) == spelling
                    and _meaning(variant) == _meaning(spelling)
                ):
                    claims.setdefault(key, set()).add(spelling)
        self._spellings = {
            key: claimed.pop() for key, claimed in claims.items() if len(claimed) == 1
        }
        # Longest first, so where variants overlap the longer one is used.
        self._pattern = (
            re.compile(
                "|".join(_pattern(key) for key in sorted(self._spellings, key=len, reverse=True)),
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
            spelling = self._spellings[_key(heard)]
            if heard == spelling:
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


def _key(text: str) -> str:
    """How a variant is known: in one case, its whitespace as single spaces."""
    return " ".join(text.split()).casefold()


def _meaning(text: str) -> tuple[list[str], list[str]]:
    """The numbers and negations ``text`` says, which spelling must not change."""
    return _DIGITS.findall(text), sorted(word.casefold() for word in _NEGATION.findall(text))


def _pattern(key: str) -> str:
    """Matching the variant known as ``key``: its spaces as any whitespace,
    and a Latin edge only at a word's edge — ``AI`` is not in ``SAID``."""
    body = r"\s+".join(re.escape(word) for word in key.split(" "))
    if _LATIN_EDGE.match(key[0]):
        body = rf"(?<![A-Za-z0-9]){body}"
    if _LATIN_EDGE.match(key[-1]):
        body = rf"{body}(?![A-Za-z0-9])"
    return body
