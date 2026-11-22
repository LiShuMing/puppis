# SPEC-0006：章节派生切片（Segments）与同步可观测性

- 状态：draft
- 日期：2026-11-22（Asia/Shanghai）
- 需求来源：结合 [SPEC-0005](0005-local-markdown-web-mvp.md) 交付后的长文检索/定位需求，以及对 `pixeltable/pixeltable` 工程实践的调研（吸收其 `View + Iterator (document_splitter)` 1-to-N 派生切片、行级 `errortype/errormsg` 可查询错误与同事务索引同步思想，不引入其嵌入式 PostgreSQL 运行时依赖）。
- 关联：[SPEC.md](../SPEC.md)、[ARCHITECTURE.md](../ARCHITECTURE.md)、[SPEC-0004](0004-evidence-intelligence-roadmap.md)、[SPEC-0005](0005-local-markdown-web-mvp.md)

## 问题与证据

SPEC-0005 已实现本地 Markdown 接入、中英 BM25 文档级检索及查询时动态章节切分，但结合 652 篇长文档（单篇最大 ~94 KB）与单机 Web 生产体验，仍有两类直接痛点：

1. **检索与定位停留在文档级而非章节/行级**：
   - 当前 [lake/query.py](../../lake/query.py) 的 `items_search_fts` 按整篇文档建索引，仅在 `pack()` 编译时动态调用 `split_markdown_sections()` 切分；
   - 对 50–94 KB 多主题长文，整篇文档长度稀释了单一章节的 BM25 得分；在 Web 证据库点击搜索结果后，详情抽屉仅打开文首，无法直接跳转到命中的章节与精确行号范围。
2. **同步失败明细与同步历史不可在产品内观测**：
   - 当前 [console/service.py](../../console/service.py) 将单文件/单页同步失败写入 `sources/<connector>/errors/*.json`，Web 端只弹出一次性 toast 汇总数，刷新后无法查看历次同步记录、具体失败文件路径/原因，也难以核对删除（tombstone）明细。

## 目标与非目标

### 目标（本次必须交付）

1. **一级派生切片表（`segments` + `segments_search_fts`）**：
   - 借鉴 Pixeltable `document_splitter` 的 `1-to-N` 派生视图模式，在单机 SQLite 内新增 `segments` 表（记录 `segment_id`、`item_id`、`content_sha256`、`seq`、`heading_path`、`level`、`start_line`、`end_line`、`body`）与同事务同步的 `segments_search_fts`（沿用 CJK bigram + ASCII 归一化）；
   - 文档新增、更新或标记 `tombstone=1` 时，在同一 SQLite 事务内增量级联刷新或清理对应 `segments` 与索引，确保零漂移。
2. **章节级命中、精确行号引用与 Web 定位**：
   - `search()` 支持结合章节匹配返回最佳命中片段信息（`matched_section`、`start_line`、`end_line`、`snippet`）；
   - `pack()` 复用持久化 `segments` 直接装配高相关章节并附带行号区间（`L{start}-L{end}`），避免查询时重复解析整篇大文档；
   - Web 详情抽屉支持携带目标章节/行号打开并自动滚动定位到对应章节块。
3. **结构化同步账本与行级错误视图（`sync_runs` + `sync_errors`）**：
   - 借鉴 Pixeltable `errortype` / `errormsg` + `on_error='ignore'` 的可查询错误模式，在 SQLite 新增 `sync_runs` 与 `sync_errors` 表，同步保留写入 `raw/errors/` 的既有契约；
   - Web「数据接入」页展示最近同步历史（新增/更新/未变/移除/失败数与时间）以及可展开的失败文件/错误类型明细（不泄露密钥或服务器 traceback）。
4. **向后兼容**：现有 `items`、`raw_objects`、`items_fts`、`items_search_fts`、MCP 工具契约与 `workspace.py backup/restore` 完全兼容。

### 非目标（本次明确排除）

- **不引入** Pixeltable 库本身、嵌入式 PostgreSQL、外部向量数据库、通用 UDF 表达式 AST 引擎或后台调度框架；
- **不推进** 向量嵌入（`sqlite-vec`）、LLM 调用或 Agent 运行时（保留给后续数据驱动评测）；
- **不推进** 阿里云 OSS / ECS 云端部署、PDF/音视频多媒体解析或 MCP 新协议扩展。

### 受影响模块

- `lake/`：`db.py`、`search_index.py`、`ingest.py`、`query.py`（新增 `segments` / `sync_runs` / `sync_errors` 增量迁移、级联同步与查询接口）；
- `console/`：`service.py`、`server.py`、`static/`（同步账本写入、查询接口与前端定位/同步日志面板）；
- `tests/`：新增/扩展单测与 `scripts/smoke_console_browser.py` 验收；
- 架构边界不变：不修改 `scripts/check_architecture.py` 规则或放宽豁免。

## 方案与架构

### 1. 为什么“借思路、不引 Pixeltable 依赖”

对 `https://github.com/pixeltable/pixeltable` 架构调研后的取舍结论：
- **采纳的思想**：
  1. `View + Iterator (document_splitter)` → SQLite `segments` 派生表 + `heading_path` / `start_line` / `end_line` 结构化定位元数据；
  2. 行级 `errortype`/`errormsg` 与 `on_error='ignore'` → SQLite `sync_errors` 可查询错误表，使部分失败可追踪、可展示；
  3. Co-located Index Sync → 主表、切片表、FTS 索引在同一 SQLite 事务内同生共死；
  4. Recipe/内容版本键控重算 → `segments` 绑定 `(item_id, content_sha256, splitter_version)`，内容与切分版本未变时不重切。
- **明确不采纳的部分**：
  - 不引入其嵌入式 PostgreSQL 与重型多模态运行栈，保持单文件 SQLite 零运维；
  - 不引入通用 UDF AST 编排引擎，保持 Evidplane 清晰的三层数据面与证据审阅/信任边界。

### 2. 数据模型增量设计（SQLite 单库）

```sql
-- 1-to-N 派生切片表（可由 items + raw 完全重建，同事务级联更新）
CREATE TABLE IF NOT EXISTS segments (
  segment_id       TEXT PRIMARY KEY,
  item_id          TEXT NOT NULL REFERENCES items(item_id) ON DELETE CASCADE,
  content_sha256   TEXT NOT NULL,
  splitter_version TEXT NOT NULL,
  seq              INTEGER NOT NULL,
  level            INTEGER NOT NULL DEFAULT 0,
  heading          TEXT,
  heading_path     TEXT,
  start_line       INTEGER NOT NULL,
  end_line         INTEGER NOT NULL,
  body             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_segments_item ON segments(item_id, seq);

CREATE VIRTUAL TABLE IF NOT EXISTS segments_search_fts USING fts5(
  segment_id UNINDEXED,
  item_id UNINDEXED,
  heading_path,
  body,
  tokenize='unicode61'
);

-- 同步运行账本与行级可查询错误
CREATE TABLE IF NOT EXISTS sync_runs (
  run_id      TEXT PRIMARY KEY,
  connector_id TEXT NOT NULL,
  source_id   TEXT,
  started_at  TEXT NOT NULL,
  finished_at TEXT NOT NULL,
  status      TEXT NOT NULL, -- ok | partial | failed
  inserted    INTEGER NOT NULL DEFAULT 0,
  updated     INTEGER NOT NULL DEFAULT 0,
  unchanged   INTEGER NOT NULL DEFAULT 0,
  removed     INTEGER NOT NULL DEFAULT 0,
  failed      INTEGER NOT NULL DEFAULT 0,
  summary_json TEXT
);

CREATE TABLE IF NOT EXISTS sync_errors (
  error_id    TEXT PRIMARY KEY,
  run_id      TEXT NOT NULL REFERENCES sync_runs(run_id) ON DELETE CASCADE,
  connector_id TEXT NOT NULL,
  stage       TEXT NOT NULL,
  target_ref  TEXT,          -- 脱敏相对路径或 page_id_last4，不含密钥
  error_type  TEXT NOT NULL,
  error_msg   TEXT NOT NULL,
  raw_err_uri TEXT,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_errors_run ON sync_errors(run_id);
```

### 3. 检索、引用与 Web 定位流

1. **写入/更新时**：`upsert_evidence()` 写入 `items` 后，在同一 SQLite 事务内调用确定性 `split_markdown_sections_with_lines()` 生成 `segments` 与 `segments_search_fts`；`reconcile_source_tombstones()` 将文档标为 `tombstone=1` 时，同事务删除对应 `segments` 与 `segments_search_fts` 行（保留 `raw_objects` 不可变）。
2. **检索时**：`search(q=...)` 对有词查询结合 `segments_search_fts` 与 `items_search_fts` 得分（同文档按最高匹配切片聚合去重），在每条结果中增量返回 `matched_section`、`start_line`、`end_line` 与以该章节为中心生成的 `snippet`。
3. **编译 `pack` 时**：直接读取已物化的 `segments` 按相关性筛选高信号章节（附带 `heading_path` 与 `L{start_line}-L{end_line}` 引用定位），无需重复解析长文。
4. **Web 交互**：
   - 证据库列表与上下文工作台引用均展示命中的章节名与行号区间；点击证据行或引用按钮打开详情抽屉时，自动高亮并滚动到对应章节块；
   - 「数据接入」页右侧/下方新增「最近同步记录」卡片，展示最近 10 次同步状态；若存在 `failed > 0`，可展开查看具体失败文件与错误类型。

## 契约与失败语义

- **行号口径**：`start_line` / `end_line` 为 1-based 闭区间，指向剥离 leading YAML frontmatter 后的 `items.body` 行号（同时与详情抽屉渲染的正文行号完全一致，避免前后端错位）。
- **切片稳定 ID**：`segment_id = "seg_" + sha256(f"{item_id}\0{content_sha256}\0{splitter_version}\0{seq}")[:24]`。
- **失败隔离与双写**：`sync_errors` 仅记录脱敏的 `target_ref`（如 `rel_path` 或 `page_id_last4`）、`error_type`、`error_msg`（截断 ≤300 字符、不含凭据）与 `raw_err_uri`；原有 `raw/errors/` 落盘行为保留，二者互补。
- **幂等与迁移**：旧 DB 升级时，`init_db()` 幂等建表，并自动为已存在活跃 `items` 补齐缺失的 `segments` 与 `segments_search_fts`（对 `tombstone=1` 条目不生成切片）。
- **API 增量契约**：
  - `GET /api/search`：每条 item 增量返回可选 `matched_section`、`start_line`、`end_line`；
  - `GET /api/pack`：每条 cite 增量返回可选 `segment_id`、`start_line`、`end_line`；
  - `GET /api/sync-runs`（新增只读接口）：返回最近同步记录及关联脱敏错误列表（默认 `limit=10`，夹取 `1–50`）。

## 数据、兼容、迁移与回滚

- **兼容**：完全增量表结构，不修改 `items`、`raw_objects`、`sources`、`items_fts` 原有字段和语义；`serve/mcp_server.py` 与 `workspace.py backup/restore` 保持 100% 兼容。
- **回滚**：`segments` / `segments_search_fts` 为纯派生表，可随时清空按 `items` 重建；回滚代码不损坏 `items` 或历史不可变 `raw_objects`。

## 验收标准

- **AC-1（切片物化与级联同步）**：Given 入库含多级标题与代码块的长 Markdown，When 入库、更新内容、删除（tombstone）及复活文件，Then `segments` 与 `segments_search_fts` 在同一事务内准确生成精确 `start_line`/`end_line`、随更新替换、随 tombstone 清除且随复活重建，代码块内的 `#` 不被误切为标题。
- **AC-2（旧库无损迁移）**：Given 仅含 SPEC-0005 schema 的旧 SQLite 数据库，When 调用 `init_db()` 或直接查询，Then 自动补建 `segments` 与 `segments_search_fts`，已有文档立即可按章节检索。
- **AC-3（章节级检索与行号引用）**：Given 同库存在多篇 20KB+ 混排中英长文，When 搜索深埋在后半章节的 2 字/多字中文或混合关键词，Then 准确命中目标章节并返回 `matched_section`、`start_line`、`end_line` 与对应 `snippet`；`pack(q=...)` 直接基于 `segments` 装配且 `token_estimate <= budget_tokens`，cite 携带行号区间并可 `get(item_id)` 回查。
- **AC-4（同步账本与错误可观测）**：Given 触发一次含正常文件与超限/坏 UTF-8/逃逸 symlink 的本地 Markdown 同步，When 查询 `GET /api/sync-runs`，Then 返回 `status="partial"`、准确增删改/失败计数以及每条脱敏 `sync_errors`（含 `stage`/`target_ref`/`error_type`/`raw_err_uri`，不泄露绝对路径凭据或 traceback）。
- **AC-5（Web 端定位与同步日志闭环）**：Given 启动本机 Web 工作台，When 同步包含异常文件的测试目录、在证据库搜索某后半章节并点击打开，Then 详情抽屉自动定位到目标章节，数据接入页可见同步历史与脱敏错误明细，且仍满足零 XSS、零外部请求、移动四视图无溢出与重启持久化。
- **AC-6（回归与边界检查）**：架构检查、`ruff`（变更文件）、全套 `pytest`、离线 L0 smoke、Playwright 浏览器 smoke、`git diff --check` 全部通过；本机隔离真实 Markdown 目录（652 篇）实测验证切片总数、同步耗时与章节检索效果（不将私有正文或路径入库或提交）。

## 验证计划

| AC | 方法 / 命令 | 通过条件 |
|---|---|---|
| AC-1 / AC-2 | 新增 `tests/test_segments_and_sync_runs.py` | 切片行号、代码块忽略、更新/tombstone/复活级联清理、旧库自动回填全部断言通过 |
| AC-3 | 扩展 `tests/test_search_and_pack.py` | 深层章节精准命中、`matched_section`/`start_line`/`end_line` 准确、`pack` 严守预算与 cite 回查 |
| AC-4 | 扩展 `tests/test_local_md.py` 与 `tests/test_console.py` | `GET /api/sync-runs` 返回准确统计与脱敏错误记录，缺失目录失败写入 `status="failed"` 且不误删 |
| AC-5 | 扩展 `scripts/smoke_console_browser.py` | Playwright 验证点击搜索结果/引用定位章节、数据接入同步日志与错误展开、移动端与 XSS 检查通过 |
| AC-6 | 完整离线验证命令 + 本机隔离真实目录实测 | 全绿灯，私有内容零泄漏 |

## 实施计划

1. **切片与行号解析（`lake/search_index.py`）**：升级 `split_markdown_sections()` 输出 1-based `start_line`、`end_line` 与 `SPLITTER_VERSION`。
2. **Schema 与事务同步（`lake/db.py`、`lake/ingest.py`）**：增量创建 `segments`、`segments_search_fts`、`sync_runs`、`sync_errors`，接入 upsert/tombstone 级联同步与旧库自动回填。
3. **查询与编译升级（`lake/query.py`）**：`search()` 融合章节命中定位；`pack()` 基于持久化 `segments` 装配并附行号；新增 `list_sync_runs()`。
4. **Console 编排与界面（`console/`）**：在 `sync_local_md` / `sync_notion` 记录 `sync_runs` / `sync_errors`，新增 `GET /api/sync-runs`，前端支持详情章节定位与同步历史/错误明细面板。
5. **测试、文档与验证**：补齐单测、浏览器验收、本机隔离真实目录实测与文档同步。

## 未决问题

无阻塞架构决策。实施前请负责人确认本 spec 范围与表结构契约；确认后方可设为 `approved` 并进入实施。

## 确认记录

待确认。

## 交付与验证记录

待实施完成后填写。
