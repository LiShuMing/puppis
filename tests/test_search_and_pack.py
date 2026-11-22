"""Tests for CJK+ASCII BM25 search, collections, snippets, and topic/section pack (SPEC-0005 AC-4/5)."""

from __future__ import annotations

from connectors.base import PullRecord
from lake.ingest import ingest_pull_records
from lake.query import get, overview, pack, search
from lake.raw_store import LocalRawStore


def _seed_corpus(tmp_path):
    db = tmp_path / "search_pack.db"
    store = LocalRawStore(tmp_path / "raw")
    # Uniform historical timestamp (> 7 days old) to mirror bulk git checkout mtime.
    ts_old = "2026-08-10T08:00:00+00:00"
    ts_newer = "2026-08-12T08:00:00+00:00"

    long_chapter = "\n".join(
        [
            "---",
            'title: "Deep LLVM Guide"',
            'status: "needs-review"',
            "---",
            "",
            "# 第1章 编译器概览",
            "",
            "引言段落：" + ("通用背景介绍。" * 120),
            "",
            "## 1.1 词法与语法分析",
            "",
            "这一节讨论前端解析流程。" + ("解析细节占位。" * 80),
            "",
            "```python",
            "# 代码块里的井号注释不应被识别为章节标题",
            "def parse(): pass",
            "```",
            "",
            "## 1.2 三段式中间表示与索引优化",
            "",
            "核心结论：LLVM IR 作为统一中间表示，把前端与后端彻底解耦，并支持跨阶段 Pass 优化与元数据索引。",
            "补充说明：这一机制与查询优化器的逻辑计划高度同构。",
            "",
            "## 1.3 寄存器分配",
            "",
            "后端指令选择与寄存器分配细节。" + ("后端内容占位。" * 60),
        ]
    )

    records = [
        PullRecord(
            item_id="md_llvm_ch1",
            connector_id="local_md",
            kind="markdown",
            title="编译器的三段式哲学",
            url=None,
            captured_at=ts_old,
            text=long_chapter,
            raw={"id": "llvm"},
            provenance={
                "source": "export",
                "human_reviewed": False,
                "rel_path": "books/llvm/ch01.md",
                "collection": "books/llvm",
                "doc_status": "needs-review",
            },
            collection="books/llvm",
        ),
        PullRecord(
            item_id="md_iceberg_amt",
            connector_id="local_md",
            kind="markdown",
            title="Iceberg v4 自适应元数据树",
            url="https://example.com/iceberg-amt",
            captured_at=ts_old,
            text=(
                "# Iceberg v4 Adaptive Metadata Tree\n\n"
                "## 一句话\n\n"
                "元数据树等于索引。根 manifest 内联近期变更，避免每次 append 重写全表元数据。\n"
            ),
            raw={"id": "iceberg"},
            provenance={
                "source": "export",
                "human_reviewed": False,
                "rel_path": "research/iceberg/amt.md",
                "collection": "research/iceberg",
                "doc_status": "needs-review",
            },
            collection="research/iceberg",
        ),
        PullRecord(
            item_id="md_recent_mention",
            connector_id="local_md",
            kind="markdown",
            title="周报杂记",
            url=None,
            captured_at=ts_newer,
            text="本周顺带看了一眼元数据树这个词，后续再深入。",
            raw={"id": "recent"},
            provenance={
                "source": "export",
                "human_reviewed": False,
                "rel_path": "notes/weekly.md",
                "collection": "notes",
            },
            collection="notes",
        ),
    ]
    ingest_pull_records(records, raw_store=store, source_id="src_local_md_kb", db_path=db)
    return str(db)


def test_cjk_2char_multichar_mixed_bm25_ranking_and_collection_filter(tmp_path):
    db = _seed_corpus(tmp_path)

    # 2-char Chinese query ("索引") hits both docs containing it.
    res_2char = search(q="索引", db_path=db)
    assert res_2char["total"] == 2
    assert all("索引" in (item["snippet"] or "") for item in res_2char["items"])

    # 3+ char Chinese query ("元数据树"): title-matched doc outranks newer casual mention by BM25.
    res_rel = search(q="元数据树", db_path=db)
    assert res_rel["total"] == 2
    assert res_rel["items"][0]["item_id"] == "md_iceberg_amt"
    assert "元数据树" in res_rel["items"][0]["snippet"]

    # Explicit sort='recent' puts newer doc first.
    res_recent = search(q="元数据树", sort="recent", db_path=db)
    assert res_recent["items"][0]["item_id"] == "md_recent_mention"

    # Mixed English + Chinese query.
    res_mixed = search(q="LLVM 三段式", db_path=db)
    assert res_mixed["total"] == 1
    assert res_mixed["items"][0]["item_id"] == "md_llvm_ch1"

    # Collection prefix and exact filtering.
    res_prefix = search(collection="books", db_path=db)
    assert res_prefix["total"] == 1
    assert res_prefix["items"][0]["collection"] == "books/llvm"

    res_exact = search(collection="research/iceberg", db_path=db)
    assert res_exact["total"] == 1
    assert res_exact["items"][0]["item_id"] == "md_iceberg_amt"

    # Overview exposes collections list.
    ov = overview(db_path=db)
    cols = {c["collection"]: c["item_count"] for c in ov["collections"]}
    assert cols["books/llvm"] == 1
    assert cols["research/iceberg"] == 1


def test_topic_and_section_aware_pack_over_long_markdown(tmp_path):
    db = _seed_corpus(tmp_path)

    # Default 7-day window finds 0 items because all docs are older than 7 days.
    pk_7d = pack("work", budget_tokens=1000, since_days=7, db_path=db)
    assert pk_7d["item_count"] == 0

    # All-time topic pack focuses on matching section, strips frontmatter, and honors budget.
    pk = pack(
        "work",
        budget_tokens=450,
        q="LLVM IR 元数据索引",
        all_time=True,
        db_path=db,
    )
    assert pk["item_count"] >= 1
    assert pk["token_estimate"] <= 450
    assert "status:" not in pk["text"]
    assert "核心结论：LLVM IR" in pk["text"]
    assert pk["cites"][0]["item_id"] == "md_llvm_ch1"
    assert "1.2 三段式中间表示与索引优化" in (pk["cites"][0]["section"] or "")
    # Every cite round-trips get(item_id).
    for cite in pk["cites"]:
        detail = get(cite["item_id"], db_path=db)
        assert "error" not in detail
        assert detail["item_id"] == cite["item_id"]


def test_pack_collection_scope_filters_items(tmp_path):
    db = _seed_corpus(tmp_path)
    pk = pack(
        "work",
        budget_tokens=1500,
        collection="research/iceberg",
        all_time=True,
        db_path=db,
    )
    assert pk["item_count"] == 1
    assert pk["cites"][0]["item_id"] == "md_iceberg_amt"
    assert pk["cites"][0]["collection"] == "research/iceberg"
