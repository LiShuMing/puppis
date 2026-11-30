"""Raw object durability and import failure contracts using synthetic inputs."""

import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from connectors.base import PullRecord
from lake.ingest import IngestError, ingest_pull_records
from lake.raw_store import LocalRawStore


def record():
    return PullRecord(
        item_id="item/1",
        connector_id="notion",
        kind="page",
        title="Recovery",
        url="https://example.test/page",
        captured_at="2026-10-30T00:00:00Z",
        text="Synthetic recovery evidence",
        raw={"version": 1},
        provenance={"source": "platform", "author_role": "user"},
    )


def test_local_versions_concurrent_and_legacy(tmp_path):
    store = LocalRawStore(tmp_path)
    when = datetime(2026, 10, 30, tzinfo=UTC)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: store.write("../../source", "../item", {"v": 1}, when=when),
                range(8),
            )
        )
    sha, uri = results[0]
    assert len(set(results)) == 1
    other, other_uri = store.write("../../source", "../item", {"v": 2}, when=when)
    assert other_uri != uri
    assert store.read(uri, sha) != store.read(other_uri, other)
    legacy = tmp_path / "legacy.json"
    legacy.write_bytes(b"old")
    assert store.read(legacy.as_uri(), hashlib.sha256(b"old").hexdigest()) == b"old"
    with pytest.raises(ValueError, match="outside"):
        store.read((tmp_path.parent / "other").as_uri(), sha)
    Path(uri.removeprefix("file://")).write_bytes(b"bad")
    with pytest.raises(ValueError, match="corrupt"):
        store.write("../../source", "../item", {"v": 1}, when=when)


def test_import_current_binding_history_and_metadata(tmp_path):
    db = tmp_path / "lake.db"
    store = LocalRawStore(tmp_path / "raw")
    rec = record()
    for value in [
        rec,
        rec,
        replace(rec, raw={"version": 2}, text="Changed"),
        replace(rec, provenance={"source": "agent"}),
    ]:
        ingest_pull_records([value], db_path=db, raw_store=store)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM item_versions").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM raw_objects").fetchone()[0] == 2
        uri, sha = conn.execute(
            "SELECT uri, content_hash FROM item_raw_refs JOIN raw_objects USING(raw_id)"
        ).fetchone()
        assert store.read(uri, sha)
        assert conn.execute("SELECT trust_level FROM items").fetchone()[0] == 0.5


def test_database_failure_preserves_diagnostics(tmp_path):
    db = tmp_path / "broken.db"
    db.write_text("not sqlite")
    store = LocalRawStore(tmp_path / "raw")
    with pytest.raises(IngestError) as caught:
        ingest_pull_records([record()], db_path=db, raw_store=store)
    assert caught.value.error_uri
    payload = json.loads(
        Path(caught.value.error_uri.removeprefix("file://")).read_text()
    )
    assert payload["stage"] == "database_write"
    assert payload["objects"][0]["sha256"]
    assert "Synthetic recovery evidence" not in json.dumps(payload)


def make_archive(tmp_path):
    from lake.archive import export_archive

    db = tmp_path / "source.db"
    store = LocalRawStore(tmp_path / "source raw")
    first = record()
    ingest_pull_records(
        [first], db_path=db, raw_store=store, config={"secret": "DO-NOT-EXPORT"}
    )
    ingest_pull_records(
        [replace(first, text="Changed recovery evidence", raw={"version": 2})],
        db_path=db,
        raw_store=store,
    )
    output = tmp_path / "archive"
    export_archive(db, store, output)
    return db, store, output


def test_archive_restores_history_current_and_search_without_source(tmp_path):
    from lake.archive import restore_archive
    from lake.query import get, pack_work, retrieve, search

    db, store, archive = make_archive(tmp_path)
    assert "DO-NOT-EXPORT" not in (archive / "manifest.json").read_text()
    db.unlink()
    import shutil

    shutil.rmtree(store.root)
    result = restore_archive(archive, tmp_path / "restored with spaces")
    new_db = result["db"]
    assert search("recovery", db_path=new_db)["count"] == 1
    assert get("item/1", db_path=new_db)["text"] == "Changed recovery evidence"
    assert retrieve("recovery", db_path=new_db)["count"] == 1
    assert pack_work(since_days=36500, db_path=new_db)["items"]
    new_store = LocalRawStore(result["raw_root"])
    with sqlite3.connect(new_db) as conn:
        objects = conn.execute("SELECT uri, content_hash FROM raw_objects").fetchall()
        assert len(objects) == 2
        for uri, digest in objects:
            assert new_store.read(uri, digest)
        assert conn.execute("SELECT COUNT(*) FROM item_versions").fetchone()[0] == 2
        assert conn.execute("SELECT config_json, status FROM sources").fetchone() == (
            "{}",
            "restored",
        )
    with pytest.raises(ValueError, match="must not exist"):
        restore_archive(archive, Path(result["directory"]))


def test_archive_restores_reconciled_tombstone(tmp_path):
    from lake.archive import export_archive, restore_archive
    from lake.ingest import reconcile_source_tombstones
    from lake.query import get

    db = tmp_path / "lake.db"
    store = LocalRawStore(tmp_path / "raw")
    entry = record()
    ingest_pull_records([entry], db_path=db, raw_store=store)
    assert reconcile_source_tombstones("src_notion", set(), db_path=db) == 1

    archive = tmp_path / "archive"
    export_archive(db, store, archive)
    result = restore_archive(archive, tmp_path / "restored")
    assert get(entry.item_id, db_path=result["db"])["error"] == "tombstoned"
    with sqlite3.connect(result["db"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM item_versions").fetchone()[0] == 2


@pytest.mark.parametrize(
    "damage", ["missing", "corrupt", "reference", "version", "current"]
)
def test_archive_rejects_damaged_inputs_without_publishing(tmp_path, damage):
    from lake.archive import restore_archive

    _, _, archive = make_archive(tmp_path)
    manifest = json.loads((archive / "manifest.json").read_text())
    obj = next((archive / "objects").iterdir())
    if damage == "missing":
        obj.unlink()
    elif damage == "corrupt":
        obj.write_text("corrupt")
    elif damage == "reference":
        manifest["tables"]["item_raw_refs"][0]["raw_id"] = "missing"
    elif damage == "version":
        ev = json.loads(manifest["tables"]["item_versions"][0]["evidence_json"])
        ev["provenance"] = {"source": "agent"}
        manifest["tables"]["item_versions"][0]["evidence_json"] = json.dumps(ev)
    else:
        manifest["tables"]["items"][0]["body"] = "untracked new body"
    (archive / "manifest.json").write_text(json.dumps(manifest))
    output = tmp_path / "rejected"
    with pytest.raises((ValueError, FileNotFoundError)):
        restore_archive(archive, output)
    assert not output.exists()
    assert not list(tmp_path.glob(".evidplane-archive-*"))


def test_export_rejects_legacy_without_guessing_current_version(tmp_path):
    from lake.archive import export_archive

    db = tmp_path / "lake.db"
    store = LocalRawStore(tmp_path / "raw")
    ingest_pull_records([record()], db_path=db, raw_store=store)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM item_raw_refs")
    with pytest.raises(ValueError, match="binding"):
        export_archive(db, store, tmp_path / "archive")
    assert not (tmp_path / "archive").exists()


def test_failed_diagnostics_preserve_original_database_error(tmp_path):
    class FailingDiagnostics(LocalRawStore):
        def write_error(self, *args, **kwargs):
            raise OSError("synthetic diagnostics unavailable")

    db = tmp_path / "broken.db"
    db.write_text("not sqlite")
    with pytest.raises(IngestError) as caught:
        ingest_pull_records(
            [record()], db_path=db, raw_store=FailingDiagnostics(tmp_path / "raw")
        )
    assert caught.value.error_uri is None
    assert isinstance(caught.value.__cause__, sqlite3.DatabaseError)


def test_import_relocates_legacy_metadata_without_changing_evidence_identity(tmp_path):
    db = tmp_path / "lake.db"
    store = LocalRawStore(tmp_path / "raw")
    ingest_pull_records([record()], db_path=db, raw_store=store)
    with sqlite3.connect(db) as conn:
        raw_id, uri = conn.execute("SELECT raw_id,uri FROM raw_objects").fetchone()
        old_version = conn.execute(
            "SELECT version_sha256 FROM item_versions"
        ).fetchone()[0]
        old_uri = (store.root / "old.json").as_uri()
        conn.execute("UPDATE raw_objects SET uri=?", (old_uri,))
        conn.execute(
            "UPDATE item_versions SET evidence_json=json_set(evidence_json,'$.raw_uri',?)",
            (old_uri,),
        )
    ingest_pull_records([record()], db_path=db, raw_store=store)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT raw_id,uri FROM raw_objects").fetchone() == (
            raw_id,
            uri,
        )
        assert conn.execute("SELECT version_sha256 FROM item_versions").fetchall() == [
            (old_version,)
        ]
        assert (
            json.loads(
                conn.execute("SELECT evidence_json FROM item_versions").fetchone()[0]
            )["raw_uri"]
            == uri
        )


def test_symlinked_storage_subtree_is_rejected(tmp_path):
    store = LocalRawStore(tmp_path / "raw")
    store.root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (store.root / "sources").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        store.write("notion", "item", "text")
    assert not list(outside.iterdir())
