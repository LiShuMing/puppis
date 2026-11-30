"""Bounded Chinese lexical features; no semantic or date interpretation."""

from __future__ import annotations

import re
from dataclasses import dataclass

_HAN_RUN = re.compile(r"[\u3400-\u9fff]+")
_WORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{1,63}")
# Presentation phrases, never domain synonyms or a list of expected answers.
_SCAFFOLD = re.compile(
    r"有没有|有哪些|是什么|应该|之前|关于|如何|怎样|怎么|哪些|什么|"
    r"资料|记录|讨论|请问|查找|帮我|能否|一下|是否"
)
_NEGATION = re.compile(r"不|未|没有|禁止")
_RELATIVE_TIME = re.compile(
    r"昨天|今天|明天|最近|近期|上周|本周|上个月|这个月|去年|今年"
)


def chinese_bigrams(text: str) -> list[str]:
    """Return distinct adjacent Han pairs, preserving source order."""
    return list(
        dict.fromkeys(
            run[n : n + 2]
            for run in _HAN_RUN.findall(text)
            for n in range(len(run) - 1)
        )
    )


@dataclass(frozen=True)
class QueryAnalysis:
    """Literal recall features and limitations, separate from original terms."""

    chinese: tuple[str, ...] = ()
    identifiers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    phrase: str | None = None


def analyze_query(
    query: str, *, automatic_chinese: bool, identifier_terms: list[str] | None = None
) -> QueryAnalysis:
    """Extract at most 32 pairs and eight structured ASCII identifiers.

    Function phrases split runs instead of joining formerly separated words.
    Bigram matches indicate lexical overlap only. Explicit terms bypass the
    Chinese expansion, while exact structured-identifier guards still apply.
    """
    pairs = chinese_bigrams(_SCAFFOLD.sub(" ", query)) if automatic_chinese else []
    identifiers = list(
        dict.fromkeys(
            word.rstrip(".")
            for word in _WORD.findall(" ".join([query, *(identifier_terms or [])]))
            if re.search(r"[A-Za-z]", word) and re.search(r"[_0-9.+-]", word)
        )
    )
    warnings = []
    if len(pairs) > 32 or len(identifiers) > 8:
        warnings.append("query_features_truncated")
    if _NEGATION.search(query):
        warnings.append("lexical_only_negation_not_interpreted")
    if _RELATIVE_TIME.search(query):
        warnings.append("relative_time_not_inferred; supply_since_days")
    compact = query.strip()
    phrase = (
        compact
        if automatic_chinese and re.fullmatch(r"[\u3400-\u9fff]{2,4}", compact)
        else None
    )
    return QueryAnalysis(
        tuple(pairs[:32]), tuple(identifiers[:8]), tuple(warnings), phrase
    )


def identifier_pattern(identifiers: tuple[str, ...]) -> list[re.Pattern[str]]:
    """Require full ASCII token boundaries, allowing adjacent Chinese prose."""
    return [
        re.compile(
            r"(?<![A-Za-z0-9_.+\-])" + re.escape(value) + r"(?![A-Za-z0-9_.+\-])",
            re.IGNORECASE | re.ASCII,
        )
        for value in identifiers
    ]
