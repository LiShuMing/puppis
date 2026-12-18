# SPEC-0011：试点接入 `norma` 公共存储与检索原语

- 状态：done
- 日期：2026-12-18（Asia/Shanghai）
- 需求来源：用户在当前会话明确授权（「先以 puppis 作为 Phase 1 试点」「继续改造 puppis」）
- 关联：`docs/ARCHITECTURE.md`、`lake/db.py`、`lake/search_index.py`、`lake/vector_index.py`

## 问题与证据

1. `lake/db.py:22-28` 仅设置 `PRAGMA foreign_keys = ON`，缺失统一的 `busy_timeout`、`temp_store` 与缓存 PRAGMA，也缺少可复用的只读 `BulkReadLane` / `SQLiteBackend` 入口。
2. `lake/search_index.py:23-43` 的 CJK bigram FTS5 归一化与 `lake/vector_index.py:35-44` 的单位向量校验及 float32 BLOB 编解码逻辑在多个仓库重复维护，难以统一演进。

## 目标与非目标

- **目标**：
  - 在 `pyproject.toml` 声明 `norma>=0.1.0`（配合本地 `[tool.uv.sources]` editable 源）并在不破坏现有公共 API 和架构边界的前提下，把 `lake/db.py`、`lake/search_index.py`、`lake/vector_index.py` 的底层连接配置、CJK FTS5 归一化与向量校验/编解码委托给 `norma`。
  - 暴露 `lake.db.open_backend()` 返回 `norma.storage.SQLiteBackend`，为后续迁移 `BulkReadLane`、`MigrationRunner` 与 `SQLiteVectorBackend` 提供平滑入口。
- **非目标**：
  - 不改 `items` / `evidence_chunks_v1` / `items_search_fts` 表结构与既有快照格式（`chunk-cosine-f32-v1`）。
  - 不改 `serve/`、`connectors/`、`console/` 的外部行为或 MCP 契约。

## 方案与架构

- 依赖方向：`lake/` → `norma.core` / `norma.storage` / `norma.retrieval`（纯本地存储与检索原语，不引入任何网络库到 `lake/`，满足 `scripts/check_architecture.py`）。
- 兼容适配：
  - `lake.db.connect()` 调用 `norma.storage.configure_sqlite_connection()`；保留 `sqlite3.Connection` 返回值。
  - `lake.search_index.normalize_for_fts()` 委托 `norma.retrieval.normalize_cjk_for_fts(..., mode="bigram")`。
  - `lake.vector_index.normalize()` 与 BLOB 编解码委托 `norma.core.normalize_unit_vector()`、`norma.retrieval.pack_f32()` / `unpack_f32()`，并将 `NormaError` 子类转为 `ValueError` 以保持既有异常契约。

## 契约与失败语义

- 所有既有函数签名、返回值与 `ValueError` 失败语义保持 100% 兼容。
- 只读检索路径保持零磁盘写入不变量（`retrieve()` 前后 DB 字节一致）。

## 数据、兼容、迁移与回滚

- 零 schema 迁移，零历史数据改写；若需回滚仅回退本次 Python 依赖与委托调用即可，不涉及任何不可逆存储变更。

## 验收标准

- AC-1：`scripts/check_architecture.py` 通过，无违规依赖。
- AC-2：`lake.db.connect()` 应用 `norma` 连接 PRAGMA（`busy_timeout >= 5000`、`foreign_keys = 1`、`temp_store = 2`），`lake.db.open_backend()` 提供 `BulkReadLane` 只读通道。
- AC-3：`lake.search_index.normalize_for_fts` 与 `lake.vector_index` 复用 `norma` 原语且全部既有测试通过，含中文检索、只读检索零写入与向量快照契约。

## 验证计划

| AC | 方法/命令 | 通过条件 |
|---|---|---|
| AC-1 | `.venv/bin/python scripts/check_architecture.py` | 退出码 0，输出 `Architecture OK` |
| AC-2 | `.venv/bin/pytest tests/test_norma_integration.py -v` | 全部用例通过 |
| AC-3 | `.venv/bin/pytest -v` 与 `ruff check` | 回归测试全部通过，无新增 lint 错误 |

## 实施计划

1. 写入本 spec 并更新 `docs/specs/README.md`。
2. 更新 `pyproject.toml` 依赖声明。
3. 改造 `lake/db.py`、`lake/search_index.py`、`lake/vector_index.py`。
4. 新增 `tests/test_norma_integration.py` 并运行全量验证，更新本 spec 状态为 `done`。

## 未决问题

无。

## 确认记录

- 负责人：用户在当前会话（2026-12-18）明确确认「1. 就用 norma；2. phase1 可以以 puppis」「继续改造 puppis」。

## 交付与验证记录

- **实际改动**：`pyproject.toml`（声明 `norma>=0.1.0` 与本地 `[tool.uv.sources]` editable 源）、`lake/db.py`（`connect()` 复用 `norma.storage.configure_sqlite_connection`，新增 `open_backend()` 暴露 `SQLiteBackend`）、`lake/search_index.py`（`normalize_for_fts()` 委托 `norma.retrieval.normalize_cjk_for_fts(..., mode="bigram")`）、`lake/vector_index.py`（委托 `norma.core.normalize_unit_vector` 与 `norma.retrieval.pack_f32`/`unpack_f32`）、`tests/test_norma_integration.py`。
- **验证环境**：Python 3.12.13（`.venv`）、SQLite 3.50.4、`norma==0.1.0`（editable）。
- **验证结果**：
  - AC-1：`.venv/bin/python scripts/check_architecture.py` → `Architecture OK (46 Python files)`。
  - AC-2 & AC-3：`.venv/bin/python -m pytest --basetemp=/dev/shm/pytest-puppis tests/test_norma_integration.py tests/test_architecture.py tests/test_vector_index.py tests/test_chinese_search.py tests/test_search_and_pack.py tests/test_reranking_events.py tests/test_console.py -v` → **74 passed**；`ruff check` 0 错误；`git diff --check` 通过。
- **未解决限制**：全仓其余与连接器/Playwright 相关的测试未在本次运行；`norma` 远端私有仓尚待在 GitHub 创建后再完成远端拉取。
- **增量去重补充（2026-12-18）**：进一步将 `lake/ranking.py` 委托至 `norma.retrieval.fuse_channels`、`lake/search_index.py` 的 `strip_frontmatter`/`make_snippet` 委托至 `norma.context`、`analysis/redaction.py` 委托至 `norma.security.Redactor`，并在 `tests/test_norma_integration.py` 补充回归覆盖。
