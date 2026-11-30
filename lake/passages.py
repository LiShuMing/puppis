"""Choose bounded, literal evidence previews without rewriting source text."""

from __future__ import annotations

import itertools
import re

_OCCURRENCES_PER_TERM = 4
_CONTEXT_CHARS = 180


def select_excerpt(
    text: str, terms: list[str], *, max_chars: int = 1600
) -> tuple[int, str]:
    """Choose a window covering distinct terms, then compactness and early offset.

    At most four occurrences per term generate two candidate starts each; window
    scoring searches the actual window, so later occurrences still count. Regex
    match coordinates refer to original Unicode text, unlike casefold offsets.
    This is lexical passage selection, not semantic ranking or answer generation.
    """
    if max_chars < 1 or len(terms) > 8:
        raise ValueError("positive excerpt size and at most eight terms required")
    patterns = [re.compile(re.escape(term), re.IGNORECASE) for term in terms if term]
    last_start = max(0, len(text) - max_chars)
    starts = {0}
    for pattern in patterns:
        for match in itertools.islice(pattern.finditer(text), _OCCURRENCES_PER_TERM):
            starts.add(min(last_start, max(0, match.start() - _CONTEXT_CHARS)))
            starts.add(
                min(last_start, max(0, match.end() - max_chars + _CONTEXT_CHARS))
            )

    def score(start: int) -> tuple[int, int, int]:
        hits = [
            match
            for pattern in patterns
            if (match := pattern.search(text, start, start + max_chars))
        ]
        span = max((hit.end() for hit in hits), default=start) - min(
            (hit.start() for hit in hits), default=start
        )
        return len(hits), -span, -start

    start = max(starts, key=score)
    return start, text[start : start + max_chars]
