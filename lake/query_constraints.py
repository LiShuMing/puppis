"""Conservative literal predicate guards and explicit source-message date windows."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

_TIME = re.compile(
    r"最近\d{1,3}天|今天|昨天|前天|(?:本周|上周)(?![一二三四五六日天\d])|本月|上个月"
)
_TIME_OPERATOR = re.compile(
    r"(?:不是|并非|不在)\s*(?:今天|昨天|前天|本周|上周|本月|上个月)|"
    r"(?:今天|昨天|前天|本周|上周|本月|上个月)(?:之前|以前|之后|以后|以外|之外|前后|左右|初|末|底|上旬|中旬|下旬)"
)
_NEGATIVE = re.compile(
    r"(?:不支持|不能|未启用|禁止)[\u3400-\u9fff]{2,8}(?=\s|[，。？！?]|$)"
)
_PRESENTATION = re.compile(
    r"哪些|哪个|方案|功能|系统|有哪些|资料|记录|请问|查找|查询|什么|关于|之前|讨论|的|呢|吗"
)
_DOUBLE = re.compile(r"(?:不是|并非|并不是|不一定|未必|不能说|不代表|不意味着)\s*$")
_COMPLEX = re.compile(r"并非|不是|未必|不一定|不代表|不意味着|不能说|但是|但|而且|或者")


@dataclass(frozen=True)
class QueryConstraints:
    """Literal predicates plus a half-open captured_at window, never event validity."""

    required_literals: tuple[str, ...] = ()
    captured_from: str | None = None
    captured_before: str | None = None
    warnings: tuple[str, ...] = ()


def literal_matches(text: str, phrases: tuple[str, ...]) -> bool:
    """Require each exact phrase outside a directly preceding double negation."""
    return all(
        any(
            not _DOUBLE.search(text[max(0, match.start() - 10) : match.start()])
            for match in re.finditer(re.escape(phrase), text)
        )
        for phrase in phrases
    )


def _time_window(value: str, now: datetime, zone: ZoneInfo) -> tuple[str, str]:
    local = now.astimezone(zone)
    today = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if value in ("今天", "昨天", "前天"):
        start = today - timedelta(days={"今天": 0, "昨天": 1, "前天": 2}[value])
        end = start + timedelta(days=1)
    elif value in ("本周", "上周"):
        start = today - timedelta(days=today.weekday() + (7 if value == "上周" else 0))
        end = start + timedelta(days=7)
    elif value in ("本月", "上个月"):
        current = today.replace(day=1)
        if value == "上个月":
            start, end = (current - timedelta(days=1)).replace(day=1), current
        else:
            start = current
            end = (current.replace(day=28) + timedelta(days=4)).replace(day=1)
    else:
        days = int(re.search(r"\d+", value).group())
        if not 1 <= days <= 365:
            raise ValueError("relative day window must be 1..365")
        # Rolling days are elapsed 24-hour durations, including across DST.
        end = now.astimezone(UTC)
        start = end - timedelta(days=days)
    return start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()


def parse_constraints(
    question: str, *, reference_time: str | None = None, timezone: str = "Asia/Shanghai"
) -> QueryConstraints:
    """Parse only the documented single-predicate/single-window forms.

    Unrecognized or ambiguous forms produce no inferred constraint. Callers must
    retain the original lexical parser's limitation warnings for those forms.
    """
    now = (
        datetime.fromisoformat(reference_time) if reference_time else datetime.now(UTC)
    )
    if now.tzinfo is None:
        raise ValueError("reference_time must have an explicit timezone")
    zone = ZoneInfo(timezone)
    warnings = []
    clean = _PRESENTATION.sub(" ", question)
    phrases = _NEGATIVE.findall(clean)
    required = (
        tuple(phrases) if len(phrases) == 1 and not _COMPLEX.search(question) else ()
    )
    if required:
        warnings.append("literal_negative_predicate_only; not_semantic_entailment")
    times = _TIME.findall(question)
    start = end = None
    if len(times) == 1 and not _TIME_OPERATOR.search(question):
        try:
            start, end = _time_window(times[0], now, zone)
        except ValueError:
            warnings.append("relative_day_window_out_of_bounds")
    elif times or re.search(r"本周|上周|本月|上个月", question):
        warnings.append("relative_time_expression_unsupported")
    return QueryConstraints(required, start, end, tuple(warnings))
