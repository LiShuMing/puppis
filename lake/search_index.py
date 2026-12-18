"""CJK + ASCII FTS5 normalization, snippet extraction, and Markdown section splitting."""

from __future__ import annotations

import re
from typing import Any

from norma.context import make_excerpt
from norma.context import strip_frontmatter as _norma_strip_frontmatter
from norma.retrieval import normalize_cjk_for_fts

_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
_TOKEN_RUN_RE = re.compile(r"[\u3400-\u9fff]+|[0-9A-Za-z]+")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def strip_frontmatter(text: str) -> str:
    """Remove a leading YAML frontmatter block if present via ``norma.context``."""
    return _norma_strip_frontmatter(text)


def normalize_for_fts(text: str | None) -> str:
    """Convert mixed CJK/ASCII text into unicode61-indexable tokens via ``norma``."""
    return normalize_cjk_for_fts(text, mode="bigram")


def build_search_predicates(q: str) -> tuple[str | None, list[str]]:
    """Build (fts_match_query, exact_like_terms) for a user query.

    - Each contiguous CJK run (len >= 2) becomes an FTS5 phrase of its bigrams
      so multi-character Chinese terms match contiguously with BM25 ranking.
    - ASCII/digit runs become FTS5 terms.
    - Terms containing 1-char CJK runs or punctuation (e.g., ``100%``, ``C++``)
      also add a literal LIKE term to guarantee exact precision & 1-char recall.
    """
    raw_terms = [t for t in re.split(r"\s+", q.strip()) if t]
    if not raw_terms:
        return None, []
    fts_parts: list[str] = []
    like_terms: list[str] = []
    for raw in raw_terms:
        runs = _TOKEN_RUN_RE.findall(raw)
        needs_like = False
        if not runs:
            needs_like = True
        else:
            # Punctuation inside a term (e.g., "100%", "v4.0") requires literal LIKE.
            cleaned = "".join(runs)
            if cleaned != raw:
                needs_like = True
            for run in runs:
                if _CJK_RE.fullmatch(run):
                    if len(run) == 1:
                        needs_like = True
                    else:
                        bigrams = " ".join(run[i : i + 2] for i in range(len(run) - 1))
                        fts_parts.append(f'"{bigrams}"')
                else:
                    escaped = run.lower().replace('"', '""')
                    fts_parts.append(f'"{escaped}"')
        if needs_like:
            like_terms.append(raw)
    fts_query = " AND ".join(fts_parts) if fts_parts else None
    return fts_query, like_terms


def extract_query_terms(q: str | None) -> list[str]:
    """Return meaningful search terms for snippet/section matching."""
    if not q or not q.strip():
        return []
    terms: list[str] = []
    seen: set[str] = set()
    for raw in re.split(r"\s+", q.strip()):
        if not raw:
            continue
        low = raw.lower()
        if low not in seen:
            seen.add(low)
            terms.append(raw)
        for run in _TOKEN_RUN_RE.findall(raw):
            rlow = run.lower()
            if rlow not in seen and (len(run) >= 2 or _CJK_RE.fullmatch(run)):
                seen.add(rlow)
                terms.append(run)
    return terms


def make_snippet(body: str | None, query: str | None = None, max_chars: int = 180) -> str:
    """Create a plain-text contextual excerpt centered around query hits via ``norma``."""
    return make_excerpt(body or "", query or "", max_chars=max_chars)


def split_markdown_sections(text: str) -> list[dict[str, Any]]:
    """Split Markdown text into heading-scoped sections, ignoring fenced code."""
    clean = strip_frontmatter(text or "")
    if not clean.strip():
        return []
    lines = clean.splitlines()
    sections: list[dict[str, Any]] = []
    stack: list[tuple[int, str]] = []
    current_heading = ""
    current_path = ""
    current_level = 0
    buf: list[str] = []
    in_fence = False
    fence_marker = ""

    def flush() -> None:
        content = "\n".join(buf).strip()
        if content or current_heading:
            sections.append(
                {
                    "level": current_level,
                    "heading": current_heading,
                    "heading_path": current_path,
                    "body": content,
                }
            )

    for line in lines:
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            buf.append(line)
            continue
        if not in_fence:
            heading_match = _HEADING_RE.match(line)
            if heading_match:
                flush()
                buf = []
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, title))
                current_level = level
                current_heading = title
                current_path = " > ".join(item[1] for item in stack)
                continue
        buf.append(line)
    flush()
    return sections


def score_section(section: dict[str, Any], terms: list[str]) -> float:
    """Score a Markdown section against query terms (heading boosted over body)."""
    if not terms:
        return 0.0
    heading_low = (section.get("heading_path") or section.get("heading") or "").lower()
    body_low = (section.get("body") or "").lower()
    score = 0.0
    distinct_hits = 0
    for term in terms:
        t = term.lower()
        h_hits = heading_low.count(t)
        b_hits = body_low.count(t)
        if h_hits or b_hits:
            distinct_hits += 1
            score += min(h_hits, 3) * 4.0 + min(b_hits, 8) * 1.0
    # Prefer sections matching more distinct query terms.
    return score + distinct_hits * 3.0
