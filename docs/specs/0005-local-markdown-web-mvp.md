# SPEC-0005：本地 Markdown 接入与单机 Web 产品闭环

- 状态：done
- 日期：2026-11-22（Asia/Shanghai）
- 需求来源：负责人调整最短生产落地路径——先跑通单机 Web 产品，再推进 MCP；首个真实生产源为本地个人 Markdown 目录。
- 关联：[SPEC.md](../SPEC.md)、[ARCHITECTURE.md](../ARCHITECTURE.md)、[SPEC-0002](0002-raw-versioning.md)、[SPEC-0003](0003-local-product-platform.md)、[SPEC-0004](0004-evidence-intelligence-roadmap.md)

## 问题与证据

当前仓库已完成基础数据面与本机 Web 工作台（SPEC-0001/0002/0003），但尚未接入真实个人工作文档形成日常可用的单机生产闭环。结合本地个人 Markdown 知识库参考样本（652 篇 `.md`、总计 ~8 MB、单篇最大 ~94 KB、中英混合技术长文、分目录组织、含 YAML frontmatter 审阅状态，且因批量 checkout 导致文件 `mtime` 集中）与现有代码对照，存在以下已验证缺口：

1. **无本地 Markdown 目录连接器**：[console/service.py](../../console/service.py) 仅支持手写笔记、单次 ≤100 条 / 2 MB JSON 上传和 Notion API，无法扫描、增量同步和感知删除本地 Markdown 目录。
2. **中英混合检索无相关性排序**：[lake/query.py](../../lake/query.py) 中 `search()` 遇中文退化为全表 `LIKE '%term%'`，所有结果固定按 `julianday(captured_at) DESC` 排序，既无 BM25 相关度排序，也不返回命中摘录或支持目录集合筛选。实测本机 SQLite 3.45.1 的 FTS5 `trigram` 无法命中 2 字中文词（如“索引”），需采用适配 2+ 字中文与英文的词法索引方案。
3. **`pack()` 不适配真实长文与集中 `mtime`**：[lake/query.py](../../lake/query.py) 中 `pack_work()` 固定按最近 7 天盲取最新 50 条、每条硬截前 600 字符；对批量 checkout 超过 7 天的文档会返回空包，对带 frontmatter 的长文前 600 字符几乎只有元数据而非正文，且不支持按任务/主题关键词编译上下文。
4. **Web 详情与工作台未针对长 Markdown 资料优化**：[console/static/app.js](../../console/static/app.js) 列表不展示目录集合与命中摘录，详情无章节导航与 frontmatter 审阅状态/路径展示，工作台无主题检索输入与“全部时间”选项。

## 目标与非目标

### 目标（本次必须交付）

1. **单机本地 Markdown 连接器（`connectors/local_md/`）**：只读扫描服务端环境变量配置的本地目录，提取标题/正文/目录集合/frontmatter 元信息与审阅边界，支持增量同步与安全删除检测（tombstone）。
2. **中英混合相关性检索与摘录（`lake/`）**：在单机 SQLite 内新增支持中文（含 2 字词）与英文混合查询的 FTS5 索引，提供 BM25 相关性排序、命中摘录 `snippet` 与 `collection` 目录集合筛选。
3. **任务导向与章节感知的 `pack` 编译（`lake/`）**：支持可选 `q`（主题关键词）、`source`、`collection` 与“全部时间”；长 Markdown 按标题章节切分，剥离 frontmatter 噪声并优先选取命中查询的章节片段，继续严格满足 `token_estimate <= budget_tokens` 与引用可回查。
4. **单机 Web 产品闭环（`console/`）**：数据接入默认提供「本地 Markdown」同步面板；证据库支持集合筛选、相关度/时间排序、命中摘录与长文章节导航；上下文工作台支持输入主题/范围生成可复制工作包。
5. **向后兼容**：现有 MCP 工具面（`serve/mcp_server.py`）、已有 DB/raw、已有 Notion/Calendar/手动/JSON 导入能力与全部现有测试保持兼容不退化。

### 非目标（本次明确排除）

- **不推进** 阿里云 OSS / ECS 远端部署与多机同步（本阶段专注单机运行）。
- **不推进** MCP 新工具扩展或 Cursor 侧新协议改动（保持现有 MCP 兼容，Web 跑通后再做 MCP 增强）。
- **不推进** 向量检索（`sqlite-vec`）、LLM 调用、LangGraph Agent（SPEC-0004 S2/S4）与 Claim 人工审核流（S5）。
- **不提供** 浏览器端自由输入任意本机磁盘路径的接口（防止路径穿越），也不引入常驻后台文件 watcher 线程（首版采用 Web 一键同步 + CLI 脚本，可选自行配 cron）。
- **不把** 任何真实私有 Markdown 目录的正文或本机路径硬编码进仓库、测试或 fixture。

### 受影响模块

- 新增：`connectors/local_md/`（`__init__.py`、`adapter.py`）、`scripts/ingest_local_md.py`、相关单元测试与合成 fixture。
- 修改：`lake/schema.sql`、`lake/db.py`、`lake/models.py`、`lake/ingest.py`、`lake/query.py`、`console/service.py`、`console/server.py`、`console/static/`（`index.html`、`app.js`、`style.css`）、相关文档。
- 不修改：`serve/mcp_server.py`（除非保持兼容所需的零破坏适配）、`scripts/check_architecture.py` 边界放宽（不增加豁免）。

## 方案与架构

### 1. 数据流与架构边界

完全复用既有四包单仓架构，不新增框架或第三方运行时依赖（不引入 PyYAML / 向量库 / 前端构建链）：

```text
EVIDPLANE_MD_ROOTS（服务端只读目录配置）
        │
        ▼
connectors/local_md/adapter.py     扫描 .md → 解析 frontmatter/标题/集合 → PullRecord[]
        │
        ▼  （console.service 或 scripts/ingest_local_md.py 编排）
lake/ingest.py                     内容未变跳过写 raw；变更写不可变 raw → SQLite upsert + 同步搜索索引；
        │                          完整扫描无错时对已删文件标 tombstone=1
        ▼
lake/query.py                      CJK-bigram + ASCII FTS5 (BM25) + collection 过滤 + 章节感知 pack
        ├──► console/service.py → console/server.py → 本机 Web 工作台
        └──► serve/mcp_server.py（保持既有只读契约完全兼容）
```

静态依赖检查（`scripts/check_architecture.py`）约束保持不变：
- `connectors/local_md` 仅依赖标准库与 `connectors.base`，不导入 `lake`/`serve`/`console` 或网络库；
- `lake/` 仅 `ingest.py` 依赖 `connectors.base`；
- `console/server.py` 仅依赖 `console.service`；
- `serve/` 仅依赖 `lake.query`。

### 2. 中英混合检索索引选型与取舍

- **备选 1：SQLite FTS5 `trigram`**：实测本机 SQLite 3.45.1 可用，但 2 字中文查询（如“索引”“事务”“算子”）召回为 0，不能满足工程资料高频短词搜索。
- **备选 2：引入 `jieba` 等第三方分词库**：增加依赖与词典维护成本，且对未登录技术复合词（如“元数据树”“向量化”）易切偏。
- **选定方案：标准库归一化 + 独立 FTS5 索引表（`items_search_fts`）**：
  - 将 `title`、`collection` 与 `body` 经确定性函数归一化：ASCII/数字保留完整词（小写），连续 CJK 字符拆为重叠 **bigram**（2 字词直接精确命中，3+ 字词转化为相邻 bigram 的 `AND` 查询，单字 CJK 查询走受控 `LIKE` 回退）；
  - 使用 SQLite FTS5 `unicode61` 存储归一化文本，查询直接调用原生 `bm25(items_search_fts, 6.0, 2.0, 1.0)`（标题 > 集合 > 正文权重）；
  - 保留原有 `items_fts` 表与触发器不变，确保历史脚本与测试 100% 兼容；`init_db()` 自动对已有行补建缺失的 `items_search_fts` 记录；
  - 命中摘录 `snippet` 由 Python 在原始正文上围绕命中词截取纯文本上下文，避免暴露归一化空格，也不输出 HTML 标签。

### 3. 长 Markdown 章节感知编译（`pack`）

- 剥离文档开头的 YAML frontmatter，按 Markdown 标题行（`#` / `##` / `###`，忽略围栏代码块内的 `#`）将长文档切分为有序章节段落。
- 当传入 `q` 时：先按相关性召回候选文档，再在每篇候选文档内对章节按查询词命中度打分，优先装入最高相关章节（附带章节路径标题），单篇最多占可控片段数以保证多文档覆盖。
- 当未传入 `q` 时：按选定过滤范围取最新/代表性文档的引言或首节正文（剥离 frontmatter 噪声），同样严格受 `budget_tokens` 约束。

## 契约与失败语义

### 1. 环境变量与目录配置

- `EVIDPLANE_MD_ROOTS`：服务端环境变量，配置允许扫描的本地目录（支持 `os.pathsep` 即 Linux/macOS 下 `:` 分隔多目录，支持可选 `alias=/path/to/dir` 命名；未指定 alias 时取目录名）。
- `EVIDPLANE_MD_MAX_FILE_BYTES`：单文件大小上限，默认 `2097152`（2 MiB）。
- 安全规则：
  - 仅扫描真实位于配置根目录内部的 `.md` 文件（`resolve()` 后校验 `is_relative_to(root)`，跳过逃逸出根目录的 symlink）；
  - 默认忽略隐藏目录（以 `.` 开头如 `.git`、`.venv`、`.claude`、`.cursor`）以及 `node_modules`、`__pycache__`、`build`、`dist`；
  - `health()` 仅返回配置状态、目录别名、可读性与文件发现概况，不向公网暴露，本机仅返回已配置别名与状态摘要。

### 2. 身份、元数据、时间与 Provenance

- `connector_id`：`"local_md"`。
- `source_id`：每个根目录独立，格式为 `src_local_md_<safe_alias>_<sha256(canonical_root)[:8]>`，避免多目录同步互相误删。
- `item_id`：`"md_" + sha256(f"{source_id}\0{rel_posix_path}")[:32]`，对中文路径、重命名内容更新保持稳定且不碰撞。
- `collection`：相对目录路径（如 `books/Deep_Understanding_LLVM`、`research/iceberg`；根目录直接文件用 `<alias>`）。
- 标题提取优先级：YAML frontmatter `title` → 首个 H1 标题 → 去扩展名文件名。
- 时间语义：优先记录 frontmatter 中合法日期（`curated_date` / `date` / `updated`）作为文档日期（若缺失则取文件 `mtime` UTC ISO8601）填入 `captured_at`，同时在 `provenance` 中保留 `file_mtime` 与 `doc_date`，避免批量 checkout 抹平文档原日期。
- `provenance`：
  ```json
  {
    "source": "export",
    "human_reviewed": false,
    "root_alias": "kb",
    "rel_path": "books/Deep_Understanding_LLVM/Chapter01.md",
    "collection": "books/Deep_Understanding_LLVM",
    "doc_status": "needs-review",
    "external_urls": ["https://..."]
  }
  ```
  - 仅当 frontmatter 明确声明 `human_reviewed: true` 或（`status: finished` 且未标 `technical_verification: not-performed`）时 `human_reviewed` 才为 `true`；`needs-review` / `in-progress` / 缺失状态一律为 `false`。
  - `url` / `source_url`：若 frontmatter 提取到合法 `http://` 或 `https://` 主来源链接则填入，否则为 `None`（不伪造平台链接，本地路径保存在 `provenance.rel_path` 中供回查）。

### 3. 幂等、增量与失败语义

- **增量跳过**：同步前检查同 `source_id` 下已存在活跃记录的 `content_sha256`（对规范化后的 raw payload 计算）；若内容和关键元数据未变，不重写 raw、不改写 DB，计入 `unchanged`。
- **内容更新**：文件修改后 `content_sha256` 变化，按 SPEC-0002 追加写入新版本 raw（旧版本 URI 与字节不变），更新 `items` 与 `items_search_fts`，计入 `updated`。
- **文件级失败隔离**：单个文件超大小上限、无读权限、非 UTF-8 严重损坏或逃逸 symlink 时，记录错误到 `sources/local_md/errors/` 与返回结果的 `failed` 计数，继续处理其余文件；返回 `partial=True`。
- **安全删除（tombstone）**：**仅当**该根目录存在、可读且本次扫描**无目录遍历错误**时，才将该 `source_id` 下本次未见到的旧 `item_id` 标记 `tombstone=1`（同时从 `items_search_fts` 移除，历史 `raw_objects` 保留不删），计入 `removed`；若目录不存在、无权限或扫描中断，**禁止**将任何已有条目设为 tombstone，返回明确错误。
- **删除后恢复**：若曾标记 tombstone 的文件重新出现，下次同步自动恢复 `tombstone=0` 并重新建索引。

### 4. 查询、Pack 与 Web API 契约

- `lake.query.search(q=None, source=None, since_days=None, limit=None, *, db_path=None, offset=0, collection=None, sort=None)`：
  - `sort`：`None` 时有 `q` 默认 `"relevance"`、无 `q` 默认 `"recent"`；显式支持 `"relevance"` / `"recent"`；
  - 返回结构保持 `{items, count, total, has_more}`，每个 item 增量增加 `collection`、`snippet`（可空）、`rel_path`（可空）、`doc_status`（可空）；旧字段名与含义不变。
- `lake.query.pack(template="work", budget_tokens=None, since_days=None, *, db_path=None, q=None, source=None, collection=None, all_time=False)`：
  - 现有调用 `pack("work", budget_tokens=3000, since_days=7)` 保持完全兼容；
  - 当 `all_time=True` 时不做 `since_days` 时间截断；
  - 当传入 `q` 时，按相关性与章节匹配编译，cites 中增量携带 `section`（命中章节标题，可空）与 `collection`；
  - 硬约束不变：`token_estimate <= budget_tokens`，所有 cite 必须能 `get(item_id)` 回查。
- Web API（`console/server.py`）：
  - `GET /api/status`：新增 `local_md` 配置与可读状态、`collections` 列表（含条数）；
  - `GET /api/search`：新增可选 `collection`、`sort` 参数；
  - `GET /api/pack`：新增可选 `q`、`source`、`collection`；`days=all`（或空）表示全部时间；
  - `POST /api/sync-local-md`：受原有同源 + `application/json` 保护，执行配置的本地目录同步，返回 `{upserted, inserted, updated, unchanged, removed, failed, partial, roots}`。

## 数据、兼容、迁移与回滚

- **增量 Schema 迁移**：在 [lake/db.py](../../lake/db.py) `init_db()` 中幂等执行：
  1. `items` 新增可空列 `collection TEXT`（历史记录为 `NULL`）；
  2. 创建独立 FTS5 虚表 `items_search_fts(item_id UNINDEXED, title, collection, body, tokenize='unicode61')`；
  3. 检测到存在未入 `items_search_fts` 的活跃 `items` 行时自动回填（幂等，不修改 `raw_objects` 与 `items` 正文）。
- **旧数据兼容**：
  - 既有 `items_fts`、旧 `item_id`、旧 `raw_uri` 与 `workspace.py backup/restore` 完全兼容；
  - `serve/mcp_server.py` 工具名、参数、返回结构保持向后兼容，不因本次 Web 变更破坏既有 MCP 调用方。
- **回滚**：
  - 回滚代码不会删除已写入的不可变 raw 版本；
  - 新增的 `collection` 列与 `items_search_fts` 表对旧查询无破坏性影响（旧代码仅读原有列与 `items_fts`）。

## 验收标准

- **AC-1（本地 Markdown 接入与元数据提取）**：Given 配置 `EVIDPLANE_MD_ROOTS` 指向含多级子目录、YAML frontmatter、中英长文与无 frontmatter 文件的临时目录，When 触发本地 Markdown 同步，Then 所有合法 `.md` 入库并落盘不可变 raw，正确提取 `title`、`collection`、外部 URL 与 `human_reviewed` 边界（`needs-review` 为 `False`），忽略 `.git`/隐藏目录。
- **AC-2（增量幂等与版本不可变）**：Given 同步完成后不做修改再次同步，When 再次触发同步，Then `inserted=0, updated=0, unchanged=N` 且不新增 raw 版本；当修改其中 1 篇后重同步，Then `updated=1`，旧版本 raw URI 与 SHA-256 仍可读取校验，正文更新为最新内容。
- **AC-3（安全删除与失败隔离）**：Given 同步后删除 1 篇文件并放入 1 个超限文件或逃逸 symlink，When 再次同步，Then 被删文件在完整扫描后标为 `tombstone=1` 且不再出现在搜索结果中（历史 raw 保留），异常文件写入 `errors/` 并计入 `failed`、`partial=True`，不阻塞其余正常文件；当根目录临时不存在时同步报错且**不**把旧数据标为 tombstone。
- **AC-4（中英混合相关性检索与筛选）**：Given 入库含中英混排长文与多集合文档（包含统一 `mtime` 场景），When 搜索 2 字中文词（如“索引”）、3+ 字中文词（如“元数据树”）、英文词及中英混合查询，Then 默认按 BM25 相关性排序命中目标文档、返回包含关键词的 `snippet` 摘录，且支持 `collection` 筛选与相关度/时间排序切换。
- **AC-5（主题与章节感知 `pack`）**：Given 入库超长 Markdown（含 frontmatter 与多级章节，且文件时间早于 7 天），When 在“全部时间”下按主题 `q` 调用 `pack`，Then 命中对应章节正文而非前 600 字 frontmatter，`token_estimate <= budget_tokens`，每条 cite 可通过 `get(item_id)` 回查。
- **AC-6（单机 Web 产品闭环与安全边界）**：Given 启动本机 Web 工作台，When 在浏览器完成“本地 Markdown 一键同步 → 按集合与中英文搜索 → 打开长文详情查看章节/路径/审阅状态 → 在上下文工作台按主题生成工作包并点击引用回查 → 重启服务数据保留”，Then 全流程无 JS 报错、无外部资源请求、恶意 `<script>` Markdown 文本不执行 HTML/脚本、未配置路径时给出清晰引导且无路径穿越。
- **AC-7（回归与边界检查）**：Given 全部变更完成，When 运行架构检查、`pytest`、离线 L0 smoke、浏览器 smoke 与 `git diff --check`，Then 全部通过，现有 MCP 契约与备份恢复不回归。
- **AC-8（真实目录本机现场验证，非仓库测试）**：在隔离或个人本机运行环境下配置 `EVIDPLANE_MD_ROOTS` 指向本地 652 篇真实文档目录，验证首次同步、二次增量同步耗时、中英文搜索与主题 `pack` 效果（结果仅记录指标，不将私有正文或路径写入仓库）。

## 验证计划

| AC | 方法 / 命令 | 通过条件 |
|---|---|---|
| AC-1 / AC-2 / AC-3 | 新增 `tests/test_local_md.py`（纯合成临时目录 fixture） | 覆盖嵌套目录、frontmatter、`needs-review`、忽略 `.git`、二次幂等、更新保留旧 raw、删除 tombstone、超限/逃逸 symlink 隔离、缺失根目录不误删 |
| AC-4 / AC-5 | 新增 `tests/test_search_and_pack.py`（中英长文 + 统一 `mtime`） | 2 字/多字中文/英文/混合词 BM25 排序准确、`snippet` 存在、`collection` 过滤准确、长文主题 `pack` 命中目标章节且严守 `budget_tokens` |
| AC-6 | 扩展 `tests/test_console.py` + `scripts/smoke_console_browser.py` | HTTP 边界 + Playwright 真浏览器验证同步、检索、筛选、详情章节跳转、主题 pack、XSS 文本防护与进程重启持久化 |
| AC-7 | `python3 scripts/check_architecture.py && .venv/bin/python -m pytest -q && EVIDPLANE_RAW_BACKEND=local .venv/bin/python scripts/smoke_l0_quality.py && git diff --check` | 全部绿灯，无跨层违规，无私有内容进入 diff |
| AC-8 | 本机独立临时库配置 `EVIDPLANE_MD_ROOTS` 指向本地真实文档库验证 | 652 篇同步成功，二次同步 `unchanged` 达预期，典型中英技术查询命中准确；临时验证数据不入 Git |

## 实施计划

1. **契约与数据层（`lake/`）**：在 `lake/models.py`、`lake/db.py`、`lake/ingest.py` 增量支持 `collection` 字段、增量跳过/安全 tombstone 辅助函数与 `items_search_fts`（CJK bigram + ASCII 归一化与自动回填）。
2. **连接器层（`connectors/local_md/` + `scripts/ingest_local_md.py`）**：实现只读目录扫描、安全路径检查、标准库 frontmatter/H1/集合/日期解析、错误隔离与 CLI 入口。
3. **检索与编译层（`lake/query.py`）**：实现 BM25 相关性排序、`snippet` 生成、`collection` 筛选、Markdown 章节切分与主题感知 `pack`，保持旧参数与 MCP 兼容。
4. **Web 接入与界面（`console/`）**：扩展 `console/service.py` 与 `console/server.py` 接口；更新 `index.html`、`app.js`、`style.css` 实现本地 Markdown 同步、集合/排序筛选、摘录、长文大纲与主题工作台。
5. **测试、文档与现场验证**：补齐单测与浏览器验收，更新 `docs/ARCHITECTURE.md`、`docs/LOCAL_PLATFORM.md`、`docs/specs/README.md`，执行全套离线检查与本机真实目录现场验证。

## 未决问题

无阻塞性架构决策（目录环境配置、手动/CLI 触发同步、MCP 保持兼容三项边界已由负责人确认）。以下局部实现细节若无异议将在确认后自主定案：
- 单文件默认上限设为 `2 MiB`（参考样本最大单篇约 94 KB，留有充足余量）；
- `EVIDPLANE_MD_ROOTS` 在 Linux/macOS 下支持 `:` 或换行分隔（兼容常见单路径直写），可选 `alias=/path` 语法；
- 长文详情页在保持纯文本防 XSS 的前提下，按 Markdown 标题提取右侧/顶部章节跳转目录，点击滚动到对应章节块。

## 确认记录

2026-11-22，负责人在本会话确认“实施”，授权按本 spec 范围、契约、局部实现定案与验收标准推进实施。

## 交付与验证记录

2026-11-22 完成。全部 AC 均通过离线测试、浏览器验收及隔离的本机真实文档库现场验证；私有数据与路径未进入仓库或测试快照。

| AC | 实际验证结果 |
|---|---|
| AC-1 | `tests/test_local_md.py`：嵌套目录、frontmatter、`needs-review` 边界、外部 URL、忽略 `.git`/`node_modules`/隐藏文件全部通过 |
| AC-2 | `tests/test_local_md.py`：二次同步 `inserted=0, updated=0, unchanged=1` 不重写 raw；更新后保留 2 个独立 raw URI 且旧/新字节 SHA-256 均校验通过 |
| AC-3 | `tests/test_local_md.py`：删除文件安全 `tombstone=1` 且保留历史 raw、恢复复活、超限/坏 UTF-8/逃逸 symlink 隔离写入 `errors/`（`partial=True, failed=3`）、缺失目录报错且不误删 |
| AC-4 | `tests/test_search_and_pack.py`：2 字中文（“索引”）、多字中文（“元数据树”）、英文、中英混合查询 BM25 相关性排序、`sort=recent` 切换、`snippet` 摘录与 `collection` 前缀/精确过滤通过 |
| AC-5 | `tests/test_search_and_pack.py`：长 Markdown 剥离 frontmatter、跳过代码块内 `#`、按主题 `q` 命中目标章节并在 cite 标注 `section`，`token_estimate <= budget_tokens` 且全量 `get()` 回查通过 |
| AC-6 | `scripts/smoke_console_browser.py`（Playwright Chromium）：12 项端到端检查全部通过（空状态、本地 Markdown 同步、中英检索+集合筛选、详情章节目录+惰性 HTML 防 XSS、主题全时间 pack+cite 回跳、手写/JSON/演示导入、390px 移动四视图无溢出、零外部请求、零 JS 报错、重启持久化） |
| AC-7 | `check_architecture.py`（22 Python files OK）、变更文件 `ruff check`（0 errors）、`pytest -q`（52 passed）、`smoke_l0_quality.py`（9 组 OK）、`node --check console/static/app.js`、`git diff --check` 全部通过 |
| AC-8 | 本机独立临时库指向 652 篇真实个人 Markdown 目录实测：首次同步 652 篇（0 失败）耗时 10.935s；二次增量同步 `unchanged=652`（0 失败）耗时 0.688s；自动识别 31 个集合；2 字/多字/混合查询与主题 pack（`1228/1500` tokens，3/3 cite 含匹配章节）均正常；临时目录运行后已清理 |

限制：全仓既有历史 Ruff 债务未在本次顺带改动；本机已运行的后台服务若需启用 `EVIDPLANE_MD_ROOTS`，需配置环境变量后重启 `scripts/workspace.py stop && scripts/workspace.py start`。
