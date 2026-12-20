"""Separate, revocable derived knowledge; never writes the source database."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from lake.evidence import snapshots
from lake.query_analysis import identifier_pattern
from lake.query_constraints import literal_matches
from lake.retrieval import query_terms


def record_review(path: Path, review: dict, findings: list[dict], source_db: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    path.chmod(0o600)
    conn = sqlite3.connect(path, timeout=3)
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS reviews (
              sequence INTEGER PRIMARY KEY AUTOINCREMENT, feedback_id TEXT UNIQUE,
              run_id TEXT, verdict TEXT, created_at TEXT, record_json TEXT);
            CREATE TABLE IF NOT EXISTS knowledge (
              knowledge_id TEXT PRIMARY KEY, run_id TEXT, source_db TEXT,
              finding_json TEXT, status TEXT, review_id TEXT);
        """)
        with conn:
            conn.execute(
                "INSERT INTO reviews(feedback_id,run_id,verdict,created_at,record_json) VALUES(?,?,?,?,?)",
                (
                    review["feedback_id"],
                    review["run_id"],
                    review["verdict"],
                    review["created_at"],
                    json.dumps(review, ensure_ascii=False),
                ),
            )
            numbers = review.get("finding_numbers")
            where = "run_id=?"
            values = [review["run_id"]]
            if numbers is not None:
                where += " AND knowledge_id IN (" + ",".join("?" for _ in numbers) + ")"
                values.extend(f"{review['run_id']}:{n - 1}" for n in numbers)
            conn.execute(
                f"UPDATE knowledge SET status=?,review_id=? WHERE {where}",
                [review["verdict"], review["feedback_id"], *values],
            )
            if review["verdict"] == "accepted":
                for n, finding in enumerate(findings):
                    if numbers is not None and n + 1 not in numbers:
                        continue
                    key = f"{review['run_id']}:{n}"
                    conn.execute(
                        "INSERT OR REPLACE INTO knowledge VALUES(?,?,?,?,?,?)",
                        (
                            key,
                            review["run_id"],
                            str(Path(source_db).resolve()),
                            json.dumps(finding, ensure_ascii=False),
                            "accepted",
                            review["feedback_id"],
                        ),
                    )
    finally:
        conn.close()


def search_reviewed(
    path: Path,
    source_db: Path,
    query: str,
    terms: list[str] | None = None,
    *,
    identifiers: tuple[str, ...] = (),
    phrase: str | None = None,
    required_literals: tuple[str, ...] = (),
) -> list[dict]:
    """Bounded exact-term search; expired/deleted sources are excluded live."""
    if not path.is_file():
        return []
    terms = query_terms(query, terms)
    if not terms:
        return []
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        patterns = identifier_pattern(identifiers)
        conn.create_function(
            "query_constraints",
            1,
            lambda text: int(
                all(p.search(text) for p in patterns)
                and (phrase is None or phrase in text)
                and literal_matches(text, required_literals)
            ),
        )
        deadline = time.monotonic() + 3
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        # Search only statements, never verdict notes or evidence JSON keys.
        hits = " + ".join(
            "(instr(lower(json_extract(finding_json,'$.statement')),?)>0)"
            for _ in terms
        )
        rows = conn.execute(
            f"""SELECT *, ({hits}) AS hits FROM knowledge
            WHERE status='accepted' AND source_db=? AND hits>0
              AND query_constraints(json_extract(finding_json,'$.statement'))
            ORDER BY hits DESC, knowledge_id LIMIT 12""",
            [*[t.lower() for t in terms], str(Path(source_db).resolve())],
        ).fetchall()
    finally:
        conn.close()
    candidates = [(r, json.loads(r["finding_json"])) for r in rows]
    ids = list({c["item_id"] for _, f in candidates for c in f["evidence"]})
    current = snapshots(source_db, ids)
    results = []
    for row, finding in candidates:
        if not all(
            c["item_id"] in current
            and c.get("version_sha256") == current[c["item_id"]]["version_sha256"]
            and c["quote"] in current[c["item_id"]]["text"]
            for c in finding["evidence"]
        ):
            continue
        results.append(
            {
                "knowledge_id": row["knowledge_id"],
                "review_id": row["review_id"],
                "run_id": row["run_id"],
                "review_state": "accepted",
                "finding": finding,
                "sources": [current[c["item_id"]] for c in finding["evidence"]],
            }
        )
        if len(results) == 2:
            break
    return results
