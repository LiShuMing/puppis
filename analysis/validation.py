"""One literal-citation contract for batch analysis, application QA and agents.

This checks structure, source identity and roles, never statement entailment.
"""

from __future__ import annotations

from copy import deepcopy

CATEGORIES = {"知识主题", "项目决策", "明确偏好", "待核实", "可复用资料"}


def check_answer(payload: object, excerpts: list[dict]) -> dict:
    """Check answer shape and literal, role-aware citations without side effects.

    Args:
        payload: Untrusted JSON value expected to contain a findings list.
        excerpts: Caller-supplied trusted read pages with item_id, text and role,
            and optionally version_sha256. This function does not fetch pages,
            enforce read access or check whether their versions are still current.

    Returns:
        valid is true only when there are no issues; an empty findings list is
        structurally valid but supplies no answer. findings contains copies of
        fully valid findings, with source versions bound when available. issues
        uses zero-based finding/citation indices; None denotes the whole answer.
        A malformed top-level value has rejected=1; an oversized findings list
        is rejected in full. Semantic interpretation always needs human review.
    """
    issues: list[dict] = []
    accepted: list[dict] = []

    def issue(index: int, code: str, citation: int | None = None) -> None:
        issues.append({"finding": index, "citation": citation, "code": code})

    findings = payload.get("findings") if isinstance(payload, dict) else None
    if not isinstance(findings, list):
        return {
            "valid": False,
            "findings": [],
            "rejected": 1,
            "issues": [
                {"finding": None, "citation": None, "code": "findings_list_required"}
            ],
            "semantic_review": "required",
        }
    # Reject the entire oversized answer; never silently validate a truncated list.
    if len(findings) > 12:
        return {
            "valid": False,
            "findings": [],
            "rejected": len(findings),
            "issues": [
                {"finding": None, "citation": None, "code": "too_many_findings_max_12"}
            ],
            "semantic_review": "required",
        }
    for n, finding in enumerate(findings):
        before = len(issues)
        if not isinstance(finding, dict):
            issue(n, "finding_object_required")
            continue
        if (
            not isinstance(finding.get("statement"), str)
            or not finding["statement"].strip()
            or not 1 <= len(finding["statement"]) <= 1500
        ):
            issue(n, "invalid_statement")
        basis = finding.get("basis")
        if basis not in ("user_explicit", "assistant_suggestion", "inference"):
            issue(n, "invalid_basis")
        if finding.get("confidence") not in ("high", "medium", "low"):
            issue(n, "invalid_confidence")
        if finding.get("category") not in tuple(CATEGORIES):
            issue(n, "invalid_category")
        cites = finding.get("evidence")
        if not isinstance(cites, list) or not 1 <= len(cites) <= 6:
            issue(n, "citations_required_max_6")
            continue
        normalized = deepcopy(finding)
        # Different read pages can share an ID. Keep only pages satisfying the
        # quote, role and version together, rather than combining separate matches.
        for c, cite in enumerate(cites):
            if not isinstance(cite, dict) or not isinstance(cite.get("item_id"), str):
                issue(n, "invalid_citation", c)
                continue
            quote = cite.get("quote")
            candidates = [e for e in excerpts if e["item_id"] == cite["item_id"]]
            if not candidates:
                issue(n, "source_not_read", c)
                continue
            if (
                not isinstance(quote, str)
                or not quote.strip()
                or not 1 <= len(quote) <= 250
                or "[REDACTED" in quote
            ):
                issue(n, "invalid_quote", c)
                continue
            candidates = [e for e in candidates if quote in e["text"]]
            if not candidates:
                issue(n, "quote_not_literal_in_read_page", c)
                continue
            role = (
                "user"
                if basis == "user_explicit"
                else "assistant"
                if basis == "assistant_suggestion"
                else None
            )
            candidates = [
                e for e in candidates if role is None or e.get("role") == role
            ]
            if not candidates:
                issue(n, "basis_role_mismatch", c)
                continue
            version = cite.get("version_sha256")
            candidates = [
                e
                for e in candidates
                if version is None or version == e.get("version_sha256")
            ]
            if not candidates:
                issue(n, "source_version_mismatch", c)
                continue
            if candidates[0].get("version_sha256"):
                normalized["evidence"][c]["version_sha256"] = candidates[0][
                    "version_sha256"
                ]
        if len(issues) == before:
            accepted.append(normalized)
    return {
        "valid": not issues,
        "findings": accepted,
        "rejected": len(findings) - len(accepted),
        "issues": issues,
        "semantic_review": "required",
    }
