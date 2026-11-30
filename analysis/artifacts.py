"""Private, atomic file writes for derived analysis artifacts.

Each replacement is atomic within one filesystem. A set of files (for example,
a JSON record and its Markdown report) is not a transaction. No fsync-based
durability guarantee is made for a process or machine crash.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4


def write_text(path: Path, text: str) -> None:
    """Replace a UTF-8 artifact using a unique temporary file with mode 0600.

    Creates the immediate parent with mode 0700 if missing. Existing directory
    permissions are unchanged; callers must secure their output root separately.
    Write/replace failures propagate and leave any previous target intact.

    Args:
        path: Target in a caller-owned, trusted artifact directory.
        text: Text to encode as UTF-8. Redaction is the caller's responsibility.

    Raises:
        OSError: Directory creation, writing, replacement or cleanup fails.
        UnicodeEncodeError: Text contains characters UTF-8 cannot encode.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    # Never truncate the old artifact; O_EXCL also avoids sharing a temp file
    # between writers. Concurrent successful replacements are last-writer-wins.
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, value: object) -> None:
    """Write indented JSON with literal Unicode and a trailing newline.

    Serialization completes before creating a temporary file. TypeError or
    ValueError therefore leaves an existing artifact intact. File permissions,
    redaction responsibility and write failures follow write_text's contract.
    """
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
