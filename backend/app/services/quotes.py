"""
Finds where a quote produced by a model actually appears in its source text.

Models are asked for exact words but tidy them up: other punctuation, dropped
filler words, a skipped speaker label. Those are still the customer's words. A
quote that cannot be found at all may be invented and must not pass as evidence.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

# Share of the quote's words that must appear, in order, close together.
MIN_WORD_COVERAGE = 0.85
# Shorter quotes must match exactly: a few common words turn up anywhere.
MIN_FUZZY_WORDS = 5

_WORD = re.compile(r"\w+(?:['\u2019]\w+)*")


def _letters(text: str) -> tuple[str, list[int]]:
    """Letters and digits only, case-folded, with each one's source index."""
    chars: list[str] = []
    positions: list[int] = []
    for index, char in enumerate(text):
        if char.isalnum():
            for folded in char.casefold():
                chars.append(folded)
                positions.append(index)
    return "".join(chars), positions


def _words(text: str) -> tuple[list[str], list[tuple[int, int]]]:
    matches = list(_WORD.finditer(text))
    return (
        [match.group().casefold().replace("\u2019", "'") for match in matches],
        [match.span() for match in matches],
    )


def _continues_word(neighbor: str) -> bool:
    """Whether the character next to a match is part of the same word. Only
    upper/lower-case scripts and digits count: Chinese, Japanese or Thai put no
    spaces between words, so a neighbor there proves nothing."""
    return neighbor.isdigit() or neighbor.lower() != neighbor.upper()


class QuoteLocator:
    """Locates many quotes in one source text, which is indexed only once."""

    def __init__(self, source: str):
        self._source = source
        self._letters, self._positions = _letters(source)
        self._words, self._spans = _words(source)
        self._matcher = SequenceMatcher(None, autojunk=False)
        self._matcher.set_seq2(self._words)

    def locate(self, quote: str) -> tuple[int, int] | None:
        """(start, end) of the quote in the source text, or None."""
        quote = quote.strip()
        if not quote:
            return None
        start = self._source.find(quote)
        if start >= 0:
            return start, start + len(quote)
        return self._locate_ignoring_punctuation(quote) or self._locate_fuzzy(quote)

    def _locate_ignoring_punctuation(self, quote: str) -> tuple[int, int] | None:
        letters, _ = _letters(quote)
        if not letters:
            return None
        start = self._letters.find(letters)
        while start >= 0:
            first = self._positions[start]
            last = self._positions[start + len(letters) - 1]
            # Without spaces "lows you" is also in "slows you", so the match has
            # to start and end at the edge of a word.
            if not _continues_word(self._source[max(0, first - 1) : first]) and not (
                _continues_word(self._source[last + 1 : last + 2])
            ):
                return first, last + 1
            start = self._letters.find(letters, start + 1)
        return None

    def _locate_fuzzy(self, quote: str) -> tuple[int, int] | None:
        words, _ = _words(quote)
        if len(words) < MIN_FUZZY_WORDS:
            return None
        self._matcher.set_seq1(words)
        anchor = self._matcher.find_longest_match()
        if anchor.size == 0:
            return None
        # Look only around the longest shared run, with room for dropped words.
        slack = max(MIN_FUZZY_WORDS, len(words) // 3)
        low = max(0, anchor.b - anchor.a - slack)
        high = anchor.b + (len(words) - anchor.a) + slack
        blocks = [
            block
            for block in SequenceMatcher(
                None, words, self._words[low:high], autojunk=False
            ).get_matching_blocks()
            if block.size
        ]
        if sum(block.size for block in blocks) < MIN_WORD_COVERAGE * len(words):
            return None
        first, last = blocks[0], blocks[-1]
        return self._spans[low + first.b][0], self._spans[low + last.b + last.size - 1][1]
