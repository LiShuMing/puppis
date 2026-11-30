"""Private artifact replacement and failure preservation contracts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from analysis.artifacts import write_json, write_text


def test_json_replacement_preserves_format_and_private_permissions(tmp_path):
    path = tmp_path / "runs" / "candidate.json"
    write_json(path, {"question": "聚合", "findings": []})
    assert json.loads(path.read_text()) == {"question": "聚合", "findings": []}
    assert "聚合" in path.read_text() and path.read_text().endswith("\n")
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700

    path.chmod(0o644)
    write_json(path, {"status": "planned"})
    assert json.loads(path.read_text()) == {"status": "planned"}
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("failure", ["encoding", "replace"])
def test_failed_write_preserves_previous_artifact(tmp_path, monkeypatch, failure):
    path = tmp_path / "record.md"
    write_text(path, "previous complete record")
    if failure == "replace":

        def deny_replace(self, target):
            raise PermissionError("synthetic replacement failure")

        monkeypatch.setattr(Path, "replace", deny_replace)
        text, error = "new record", PermissionError
    else:
        text, error = "invalid surrogate: \ud800", UnicodeEncodeError
    with pytest.raises(error):
        write_text(path, text)
    assert path.read_text() == "previous complete record"
    assert list(tmp_path.iterdir()) == [path]


def test_serialization_failure_does_not_replace_or_leave_temporary_file(tmp_path):
    path = tmp_path / "record.json"
    write_json(path, {"status": "previous"})
    with pytest.raises(TypeError):
        write_json(path, {"not_json": object()})
    assert json.loads(path.read_text()) == {"status": "previous"}
    assert list(tmp_path.iterdir()) == [path]
