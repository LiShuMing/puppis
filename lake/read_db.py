"""Read-only SQLite snapshots with a bounded query execution window."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from lake.db import default_db_path


def open_snapshot(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open an existing database without schema initialization or file creation."""
    path = Path(db_path or default_db_path()).resolve()
    if not path.is_file():
        raise ValueError("evidence database does not exist; import a source first")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        deadline = time.monotonic() + 3
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        conn.execute("BEGIN")
        return conn
    except sqlite3.Error:
        conn.close()
        raise
