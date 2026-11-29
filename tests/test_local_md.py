"""Tests for local Markdown connector, incremental sync, and safe tombstones (SPEC-0005 AC-1/2/3)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from starlette.testclient import TestClient

from connectors.local_md import LocalMarkdownConnector
from console.server import create_app
from console.service import Service
from lake.db import connect
from lake.ingest import ingest_pull_records, reconcile_source_tombstones
from lake.query import get, search
from lake.raw_store import LocalRawStore

ORIGIN = {"Origin": "http://localhost"}


def _write_md(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _post(client: TestClient, action: str, payload: dict):
    return client.post(f"/api/{action}", json=payload, headers=ORIGIN)


def test_local_md_metadata_collections_review_boundaries_and_ignores(tmp_path):
    root = tmp_path / "kb"
    _write_md(
        root / "books/compiler/ch01.md",
        """---
title: "编译器三段式架构"
type: "book-manuscript"
status: "needs-review"
curated_date: 2026-09-01
technical_verification: "not-performed"
sources:
  - url: https://example.com/llvm-notes
---

# 第1章

正文讨论 LLVM IR 与优化 Pass。
""",
    )
    _write_md(
        root / "research/iceberg/amt.md",
        """# Iceberg v4 元数据树

```yaml
title: Iceberg 自适应元数据树
status: finished
curated_date: 2026-10-14
sources:
  - url: https://example.com/iceberg-amt
```

## 摘要

元数据树等于索引。
""",
    )
    _write_md(
        root / "notes/plain.md",
        "# 无 Frontmatter 笔记\n\n纯 Markdown 内容。\n",
    )
    _write_md(
        root / "README.md",
        "根目录概览正文，没有 H1 标题。\n",
    )
    # Ignored directories and hidden files
    _write_md(root / ".git/ignored.md", "# Should never be scanned\n")
    _write_md(root / "node_modules/pkg/readme.md", "# Ignored dep\n")
    _write_md(root / "notes/.hidden.md", "# Hidden file\n")

    connector = LocalMarkdownConnector(roots=[("demo_kb", root)])
    health = connector.health()
    assert health["ok"] is True
    assert health["root_count"] == 1
    assert health["roots"][0]["alias"] == "demo_kb"

    records = connector.pull()
    assert connector.last_errors == []
    assert len(records) == 4
    by_rel = {r.provenance["rel_path"]: r for r in records}

    ch01 = by_rel["books/compiler/ch01.md"]
    assert ch01.title == "编译器三段式架构"
    assert ch01.collection == "books/compiler"
    assert ch01.url == "https://example.com/llvm-notes"
    assert ch01.captured_at == "2026-09-01T00:00:00+00:00"
    assert ch01.provenance["human_reviewed"] is False
    assert ch01.provenance["doc_status"] == "needs-review"
    assert "---" not in ch01.text
    assert "---" in ch01.raw["content"]

    amt = by_rel["research/iceberg/amt.md"]
    assert amt.title == "Iceberg 自适应元数据树"
    assert amt.collection == "research/iceberg"
    assert amt.url == "https://example.com/iceberg-amt"
    assert amt.provenance["human_reviewed"] is True

    plain = by_rel["notes/plain.md"]
    assert plain.title == "无 Frontmatter 笔记"
    assert plain.collection == "notes"
    assert plain.url is None
    assert plain.provenance["human_reviewed"] is False

    readme = by_rel["README.md"]
    assert readme.title == "README"
    assert readme.collection == "demo_kb"


def test_local_md_incremental_idempotency_and_raw_version_preservation(tmp_path):
    root = tmp_path / "docs"
    doc = _write_md(root / "guide/intro.md", "# 入门指南\n\n第一版正文内容。\n")
    db = tmp_path / "lake.db"
    store = LocalRawStore(tmp_path / "raw")

    connector = LocalMarkdownConnector(roots=[root])
    records1 = connector.pull()
    sid = connector.last_root_results[0]["source_id"]
    first = ingest_pull_records(
        records1, raw_store=store, source_id=sid, db_path=db, skip_unchanged=True
    )
    assert first["inserted"] == 1
    assert first["unchanged"] == 0

    # Second pass without edits skips raw rewrite and DB updates.
    records2 = connector.pull()
    second = ingest_pull_records(
        records2, raw_store=store, source_id=sid, db_path=db, skip_unchanged=True
    )
    assert second["inserted"] == 0
    assert second["updated"] == 0
    assert second["unchanged"] == 1

    # Edit file -> new immutable raw version; old version remains readable and valid.
    doc.write_text("# 入门指南\n\n第二版更新后的正文。\n", encoding="utf-8")
    records3 = connector.pull()
    third = ingest_pull_records(
        records3, raw_store=store, source_id=sid, db_path=db, skip_unchanged=True
    )
    assert third["updated"] == 1

    item = get(records1[0].item_id, db_path=str(db))
    assert "第二版更新后的正文" in item["text"]
    with connect(db) as conn:
        rows = conn.execute("SELECT content_hash, uri FROM raw_objects").fetchall()
    assert len(rows) == 2
    assert len({r["uri"] for r in rows}) == 2
    for row in rows:
        raw_bytes = Path(row["uri"].removeprefix("file://")).read_bytes()
        assert hashlib.sha256(raw_bytes).hexdigest() == row["content_hash"]


def test_local_md_tombstone_resurrection_failure_isolation_and_missing_root(
    tmp_path, monkeypatch
):
    root = tmp_path / "vault"
    outside = _write_md(tmp_path / "secret_outside.md", "# Outside Secret\n")
    keep = _write_md(root / "notes/keep.md", "# 保留文档\n\n保留正文。\n")
    victim = _write_md(root / "notes/victim.md", "# 将被删除\n\n旧文档正文。\n")

    service = Service(tmp_path / "workspace.db", LocalRawStore(tmp_path / "raw"))
    monkeypatch.setenv("EVIDPLANE_MD_ROOTS", f"vault={root}")
    with TestClient(create_app(service), base_url="http://localhost") as client:
        res1 = _post(client, "sync-local-md", {}).json()
        assert res1["inserted"] == 2 and res1["removed"] == 0 and not res1["partial"]

        # Delete victim + add oversized file + escaping symlink + invalid UTF-8 file.
        victim.unlink()
        _write_md(root / "notes/too_big.md", "x" * 4096)
        (root / "notes/bad_utf8.md").write_bytes(b"\xff\xfe\x00\x80")
        (root / "notes/escape.md").symlink_to(outside)
        monkeypatch.setenv("EVIDPLANE_MD_MAX_FILE_BYTES", "1024")

        res2 = _post(client, "sync-local-md", {}).json()
        assert res2["unchanged"] == 1
        assert res2["removed"] == 1
        assert res2["partial"] is True
        assert res2["failed"] == 3
        assert client.get("/api/search?q=保留").json()["total"] == 1
        assert client.get("/api/search?q=将被删除").json()["total"] == 0

        # Historical raw_objects for tombstoned item remain intact.
        with connect(service.db_path) as conn:
            raw_count = conn.execute("SELECT COUNT(*) FROM raw_objects").fetchone()[0]
            assert raw_count == 2
        errors = list(Path(service.store.root).rglob("errors/**/*.json"))
        assert len(errors) == 3

        # Resurrect deleted file.
        _write_md(victim, "# 将被删除\n\n文件恢复后的内容。\n")
        (root / "notes/too_big.md").unlink()
        (root / "notes/bad_utf8.md").unlink()
        (root / "notes/escape.md").unlink()
        res3 = _post(client, "sync-local-md", {}).json()
        assert res3["updated"] == 1 and res3["removed"] == 0
        assert client.get("/api/search?q=文件恢复").json()["total"] == 1

        # Missing root fails loudly and must NOT tombstone existing active items.
        monkeypatch.setenv("EVIDPLANE_MD_ROOTS", f"vault={tmp_path / 'does_not_exist'}")
        failed = _post(client, "sync-local-md", {})
        assert failed.status_code == 400
        assert client.get("/api/search").json()["total"] == 2
        assert keep.is_file()


def test_unconfigured_local_md_returns_actionable_error(tmp_path, monkeypatch):
    monkeypatch.delenv("EVIDPLANE_MD_ROOTS", raising=False)
    service = Service(tmp_path / "empty.db", LocalRawStore(tmp_path / "raw"))
    with TestClient(create_app(service), base_url="http://localhost") as client:
        status = client.get("/api/status").json()
        assert status["local_md"]["ok"] is False
        assert status["local_md"]["root_count"] == 0
        resp = _post(client, "sync-local-md", {})
        assert resp.status_code == 400
        assert "EVIDPLANE_MD_ROOTS" in resp.json()["error"]


def test_reconcile_source_tombstones_scoped_to_source_id(tmp_path):
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    _write_md(root_a / "one.md", "# A1\n\nalpha")
    _write_md(root_b / "two.md", "# B1\n\nbeta")
    db = tmp_path / "multi.db"
    store = LocalRawStore(tmp_path / "raw")

    conn_a = LocalMarkdownConnector(roots=[("a", root_a)])
    recs_a = conn_a.pull()
    sid_a = conn_a.last_root_results[0]["source_id"]
    ingest_pull_records(recs_a, raw_store=store, source_id=sid_a, db_path=db)

    conn_b = LocalMarkdownConnector(roots=[("b", root_b)])
    recs_b = conn_b.pull()
    sid_b = conn_b.last_root_results[0]["source_id"]
    ingest_pull_records(recs_b, raw_store=store, source_id=sid_b, db_path=db)

    # Reconciling root_a with empty set must only tombstone root_a, leaving root_b intact.
    assert reconcile_source_tombstones(sid_a, set(), db_path=db) == 1
    found = search(db_path=str(db))
    assert found["total"] == 1
    assert found["items"][0]["title"] == "B1"


def test_source_file_reload_errors_and_existing_environment(tmp_path, monkeypatch):
    first = tmp_path / "First notes"
    second = tmp_path / "Second"
    _write_md(first / "one.md", "# Alpha")
    _write_md(second / "two.md", "# Beta")
    config = tmp_path / "sources.conf"
    monkeypatch.delenv("EVIDPLANE_MD_ROOTS", raising=False)
    monkeypatch.setenv("EVIDPLANE_MD_ROOTS_FILE", str(config))
    service = Service(tmp_path / "file.db", LocalRawStore(tmp_path / "raw"))
    first_entry = f"# local directories\n\nnotes={first}\n"
    with TestClient(create_app(service), base_url="http://localhost") as client:
        def health():
            return client.get("/api/status").json()["local_md"]

        def sync():
            return _post(client, "sync-local-md", {})

        assert "无法读取" in health()["config_error"]
        assert sync().status_code == 400
        config.write_text(first_entry, encoding="utf-8-sig")
        assert [r["alias"] for r in health()["roots"]] == ["notes"]
        assert sync().json()["inserted"] == 1
        item_id = client.get("/api/search?q=Alpha").json()["items"][0]["item_id"]
        config.write_text(first_entry + f"papers={second}\n")
        updated = sync().json()
        assert updated["inserted"] == updated["unchanged"] == 1
        for invalid in ("missing_alias", "bad=relative/path", f"Notes={second}"):
            config.write_text(first_entry + invalid)
            assert "第 4 行" in health()["config_error"]
            assert sync().status_code == 400
            assert client.get("/api/search").json()["total"] == 2
        config.write_bytes(b"\xff")
        assert "UTF-8" in health()["config_error"]
        monkeypatch.setenv("EVIDPLANE_MD_ROOTS", f"notes={first}")
        assert health()["ok"] and sync().json()["unchanged"] == 1
        assert client.get("/api/search?q=Alpha").json()["items"][0]["item_id"] == item_id
        monkeypatch.delenv("EVIDPLANE_MD_ROOTS")
        config.write_text(first_entry + f"papers={second}\n")
        assert health()["ok"] and sync().json()["unchanged"] == 2
