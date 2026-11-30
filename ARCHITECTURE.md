# Evidplane 架构与实现现状

> 本文记录本地证据湖和知识入口的实现。默认 Web 工作台与 MCP 契约见 [当前架构](docs/ARCHITECTURE.md)。新版对象存储沿用 OpenDAL，独立知识入口使用 `python -m application.mcp_server`。

初次源码快照：2026-10-30（Asia/Shanghai），`e79cfe3`；本地新增的 ChatGPT 流程见第 8 节。
本文解释当前实现；产品目标以 [SPEC](docs/SPEC.md) 为准，后续工作见 [路线图](docs/ROADMAP.md)。

最新数据基础层变更见文末“持续迭代：原文恢复与连接器”。第1–7节保留初次源码快照的问题描述，
不能据此推断新写入仍覆盖或新查询仍建表；当前验收状态以 [TODO](docs/TODO.md) 为准。

最新检索增量见[本地语义检索](docs/local-semantic-search.md)与[本轮记录](docs/iteration-20261031-semantic.md)：
原文分块、可选离线CPU向量、固定池双塔重排、保守去重、检索版本/影子事件已实现。
向量默认仅补词法空结果，重排/去重默认关闭；完整源库无自动建索引或模型下载。
应用层负责编码，Lake只处理数值向量与版本，CLI/MCP共用同一入口。
重排未测出真实收益；人工标签、真实平台/OSS/远端CI和长期观察仍是独立未验收项。

## 1. 定位与边界

Evidplane 把用户授权的数据保存为可回源的证据（Evidence），
让 Agent 检索、读取并获得带引用的工作上下文包（Pack）。
当前是 Python 单仓、SQLite 单机索引、MCP 标准输入/输出服务的首版原型。
没有网页应用、HTTP 服务入口、多租户或完整的导出恢复流程。

## 2. 数据流与依赖

```mermaid
flowchart LR
    Source[授权平台 / 本地样例 / ICS 日历文件] --> Connector[connectors：生成 PullRecord]
    Connector --> Script[scripts：编排导入]
    Script --> Ingest[lake.ingest]
    Ingest --> Raw[LocalRawStore / S3RawStore：原文与错误记录]
    Ingest --> DB[(SQLite：元数据 + 条目 + FTS5)]
    DB --> Query[lake.query：search / get / pack]
    Query --> Serve[serve：MCP stdio]
    Serve --> Agent[Agent / Cursor]
```

箭头表示数据流。代码依赖是 Serve → Lake、Lake → `connectors.base`，
scripts 组合两层；connector 不导入 Lake 或 Serve，Lake 不调用平台 API。
`lake.api` 是兼容导出，当前 Serve 直接使用 `lake.query`，并导入 `lake.db` / `lake.seed`。
旧查询工具可能初始化 schema；演示填充已改为显式开启。只读配置见第10节。

## 3. 模块地图

| 入口 | 当前职责 |
|---|---|
| `connectors/base.py` | `PullRecord` 数据类、`Connector` 协议 |
| `connectors/notion/adapter.py` | 本地 JSON 样例及 Notion REST；分页、页面/数据库查询、块文本转换 |
| `connectors/calendar/adapter.py` | 本地 JSON 样例、ICS 文件/URL；Google API 尚未实现 |
| `scripts/ingest_{notion,calendar}.py` | 配置、拉取、导入与可选打包检查 |
| `lake/raw_store.py` | 原文序列化、SHA-256 校验值、本地文件/S3 兼容写入 |
| `lake/ingest.py` | `PullRecord → raw → Evidence → SQLite upsert` |
| `lake/schema.sql` / `db.py` | 表、FTS5 同步触发器、连接与建表 |
| `lake/query.py` | 检索、条目读取、`pack(work)` 组装与预算截断 |
| `lake/seed.py` | 虚构样例；`force=True` 会清空表后重建 |
| `serve/mcp_server.py` | 注册 `search`、`get`、`pack`、静态 `list_connectors` |
| `scripts/smoke_*.py` / `eval_recall_baseline.py` | 本地检查、固定输入的检索评测 |

## 4. 数据契约与存储

connector 输出的 `PullRecord` 同时携带原始载荷、检索文本、稳定 `item_id`、
来源链接和时间。Lake 写原文后生成 `content_sha256` 与 `raw_uri`，再构造 Pydantic `Evidence`。

| SQLite 表 | 含义与当前限制 |
|---|---|
| `sources` | 源配置、状态、游标；目前没有持久化推进增量游标的流程 |
| `raw_objects` | 原文 hash 与 URI；按源、条目、hash 去重，不等于保存了历史字节 |
| `items` | 每个 `item_id` 的当前正文与元数据；`tombstone` 表示逻辑删除，尚无完整源删除同步 |
| `item_details` | 新增的完整来源 JSON 与有效时间；旧条目没有详情时兼容回退 |
| `items_fts` | FTS5 全文索引，通过增删改触发器同步 |

当前原文路径为 `sources/<connector>/raw/<yyyy>/<mm>/<item_id>.json`；
S3 后端默认增加 `evidplane/` 前缀。错误记录放在同源的 `errors/<yyyy>/<mm>/`。
本地默认根目录为 `~/.evidplane`，数据库默认为仓内 `data/puppis.db`，
均可用 [环境变量](docs/connector-env.md) 覆盖。

**默认后端的原文不可变尚未成立。** 原有本地和 S3 写入遇到相同键、不同内容时都会覆盖。
SQLite 虽保留不同 hash 的记录，但旧 URI 可能指向新内容。
因此目前不能承诺历史回溯，也不能据此宣称已支持从原文完整恢复。

新增导入会将 `Evidence.valid_from/valid_to` 与完整 `provenance` 写入 `item_details`，
`get` 优先返回完整来源信息；历史条目仍回退到原有简化来源。
`source=agent` 的新导入可信度为 0.5，其他来源为 1.0；查询和打包仍按时间排序。
Notion 的 `captured_at` 使用页面编辑时间，日历优先使用更新时刻，
并非统一的实际采集时间；日历事件起止时间也尚未用于打包时间窗。

## 5. 查询与打包行为

- `search`：返回元数据；有关键词时用 FTS5，多词按 AND 匹配，
  按 `captured_at` 倒序，没有相关性打分排序。默认 20 条，上限 100。
- `get`：按 ID 返回索引中的正文、来源链接及简化来源信息；不读取原文对象。
- `pack(work)`：默认近 7 天、预算 3000；先取最新 50 个条目，再过滤时间窗，
  按新到旧组装，每条正文摘录至多约 600 字符；不是未决任务或语义信号排序。
- 预算用 `ceil(文本字符数 / 4)` 估计并截断，只约束 `text`；
  实际模型分词、中文 token 开销和 JSON 元数据不在此上限内。
- `list_connectors` 返回硬编码列表，不证明实时配置、鉴权或最近同步成功。

时间过滤在取候选后执行，数据库按时间字符串排序；混合时区格式可能影响顺序和候选完整性。
`pack(budget_tokens=0)` 还会走默认值，`pack_work` 则把非正数夹到 1；参数边界需要统一。

## 6. 一致性、错误和恢复

导入先写完本批原文，再提交 SQLite；两种存储之间没有统一事务。
原文写入失败时，Lake 尽力记录错误并抛 `IngestError`；错误存储也失败时 `error_uri` 可为空。
数据库出错可能留下未被索引的原文，当前没有扫描修复或重放命令。
Notion 脚本会记录部分拉取错误，但缺 token 的早退不落错误文件；
Calendar 拉取错误主要打印到标准错误，尚未统一记录。
Notion 子块请求的 `HTTPError` 被忽略，存在正文不完整却导入成功的路径。

重复导入通过 `item_id` 更新当前条目；同 hash 不增加对应原文元数据记录。
`inserted/updated/unchanged` 统计只按标题、正文、链接判断；
`unchanged` 导入仍会执行 SQL 更新，不能作为完全无写入的证明。

## 7. 运行与验证边界

Python 要求 ≥3.12，SQLite 必须有 FTS5。`pyproject.toml` 列出 MCP、boto3、httpx、Pydantic 下限，
未锁定完整依赖。Serve 使用 `mcp.server.mcpserver.MCPServer`，
依赖现已调整为 `mcp>=2.0.0,<3`，本地安装的是 2.3.0。
S3 客户端使用 OSS 所需的虚拟主机寻址和 checksum 配置，真实兼容性仍需远端读写证明。

2026-10-30 初次本地核验使用已安装的 Python 3.12.13 / SQLite 3.50.4，所有写入在临时目录：

| 检查 | 本次结果 |
|---|---|
| `smoke_lake.py` / `smoke_pack.py` | 通过：样例检索、读取、打包及估计预算断言 |
| Calendar JSON / ICS 解析 | 两种输入各得到 3 条记录，输入内 ID 无重复；不等于完整导入通过 |
| 原文版本保留探针 | 同条目同月更新后 URI 相同，旧 hash 无法对应原文，确认覆盖缺口 |
| `smoke_mcp.py` | 启动失败：当前解释器未安装 `mcp`，未验证 MCP 功能 |
| `smoke_l0_quality.py` | 导入时缺 `httpx`，未执行到质量断言 |
| 真实源 / OSS / Cursor / 导出恢复 | 本次未执行，不能据旧文档推断通过 |

系统默认 Python 3.11.7 / SQLite 3.7.17 不满足要求，且没有 FTS5。
固定评测历史报告只有 3 篇样例、15 条查询；其中完美命中不证明真实工作语料的检索质量。
初次核验没有重写该评测报告，也没有安装依赖或修改服务。后续安装与执行见下一节。

## 8. ChatGPT 导出与派生分析（本地新增）

使用方法与限制见 [聊天资料流程](docs/chatgpt-analysis.md)。
`scripts/ingest_chatgpt.py` 组合只读连接器与 Lake，不使用默认数据库，也不填入样例。
`VersionedLocalRawStore` 为本流程提供按内容保存的本地不可变对象；
这不代表旧本地后端、OSS 或完整恢复链路已经迁移完成。
`analysis/` 独立承担分块、模型调用、缓存、引用检查与报告生成，
Serve 和 connector 不持有模型调用逻辑。

用户授权的实际资料保存在 Git 忽略的 `data/chatgpt-lism/`，
覆盖 468 个源会话，其中 457 个含可见文本，共 9,525 条消息。
两次导入结果分别为新增 9,525 条，以及全部 9,525 条未变化。
真实库的检索和全文读取已执行，完整来源信息可返回。
模型试分析的完成状态与覆盖范围以该私有目录中的 `analysis/results.json` 为准，
不将样例或模拟模型检查当作真实模型结果。

本次实际完成 10 会话的有限抽样、12 个分块和跨会话汇总，详细发现 36 条，
汇总 5 条，候选拒绝 8 条。受限执行中 MCP 调用曾卡住，换用可用的执行方式后，
原有 Lake、Pack、MCP 与完整 L0 检查均通过；真实 stdio 客户端也完成握手、检索与消息回读。
新增 10 项针对性测试通过，构建产物已核对包含 schema 和新增模块、不含私有资料。
原文版本保留的验证包含合成更新场景及真实对象的 25 条 hash 抽样，
不代表已逐条核验全部对象或完成全部分析结论的语义审阅。

## 9. 统一检索、问答与反馈增量

新增 `application/knowledge.py` 作为产品编排层，CLI `scripts/knowledge.py`
和 MCP `retrieve/ask/feedback` 复用同一证据契约，详见 [使用说明](docs/unified-knowledge.md)。
`lake.query.retrieve` 导出只读检索实现：FTS5 相关性、中文子串匹配与排名融合；
查询前过滤时间和来源，摘录与元数据一起受字符预算约束。旧 `search/get/pack` 保留兼容。
Serve 新工具不自动填充样例；服务启动本身不填充。演示填充的显式开关见第10节。

依赖新增 Serve → application → Lake / analysis。Serve 只做参数转换；
`analysis/qa.py` 承担模型传输与缓存，复用独立的配置读取、基础脱敏和引用检查模块（见第13节）。
`ask` 默认只形成计划，显式执行时最多一次关键词提取、一次有引用的回答和一次按校验错误修复。
结果是独立 JSON、Markdown 与缓存，反馈追加保存，不修改资料库和原文。
审核派生知识与共用校验的后续实现见第11节；仍无向量检索或网页服务。

## 10. 跨 Agent 验收与检索覆盖修正

上一次真实问答虽有3条有效引用，但7条候选均为历史助手消息。
新增主题词清洗、英文/中文混合词拆分、不同会话覆盖和命中助手回复的前序用户上下文补充。
用原问题和原检索词复查，候选变为8条（用户3、助手5），覆盖5个会话；
这证明覆盖变化，不等于语义准确率或通用召回率提升。

MCP `get` 改为只读分页，默认6000字符、上限20000字符，`next_offset` 指示下一页。
默认关闭所有隐式样例填充，仅 full 模式 `EVIDPLANE_DEMO_SEED=1` 开启演示。
`EVIDPLANE_MCP_PROFILE=readonly` 注册 retrieve/get/validate_answer；第三方 Agent 使用自己的模型，
不嵌套 ask，不代替用户写反馈。旧 search/pack 仍有初始化 schema 的副作用。
可选 `EVIDPLANE_AUDIT_PATH` 将工具调用及结果写入私有文件，不写 stdout；
审计包含私人正文，必须使用隔离目录并限制访问。

`scripts/eval_agent_mcp.py` 启动真实 pi / OpenCode CLI，隔离配置、模型请求、MCP 与输出；
本机临时代理读取既有 LLM_ 配置，限定请求数、输入和时间，结束后关闭。
该代理仅用于验收，不是产品 HTTP API。具体结果与限制见 [验收说明](docs/agent-mcp-eval.md)。


## 11. 共用校验、固定问题与审核知识（2026-10-31）

`analysis.validation.check_answer` 是批量分析、配置模型问答和 Agent MCP 的共用契约。
它返回具体条目/引用下标及错误码，不静默截断超量发现，不判断陈述含义。
`application.validation` 保存进程内 task_id/validation_id，初次失败最多允许一次修复；
第三次提交关闭。只校验本客户端实际 get 的页，且来源版本仍须与当前 SQLite 一致。
跨重启、新 task_id 的全局配额与客户端最终展示拦截尚未实现；客户端应遵守校验结果。

`application.retrieval.retrieve_context` 合并原文检索与最多2条审核知识，供本地、ask 和 MCP 共用。
派生知识放在原文库之外的 `knowledge/index.sqlite3`；保存引用、版本、审核事件、调用方声明的审核人。
用户明确 accepted 后才参与检索；rejected/needs_more/revoked 都退出有效索引。
每次检索重新核对来源存在、版本与角色，并遵守来源/时间/字符预算；派生结论附带真实来源片段，
回答仍引用原始消息，不能引用新摘要为自己背书。真实资料没有被自动认可。

`lake.evidence` 的 version_sha256 是当前索引正文、标题、来源链接、消息时间、连接器和来源元数据的摘要；
它不是原始对象 content_sha256，也不替代旧 Local/S3 后端的原文版本修复。
旧问答没有版本绑定，不能直接 accepted；需重新生成并人工审核。
审核事件在派生 SQLite 中事务保存，JSON 留档另写，跨两者没有分布式事务；导出恢复仍待实现。

`eval/real_questions.json` 固定6个问题，离线脚本冻结候选、来源版本及待人工填写的标签。
角色覆盖和空结果单独统计；相关性、完整召回与陈述语义尚无人工标签，不能报告准确率。
详细检查与真实客户端结果见 [本轮记录](docs/iteration-20261031.md)。


## 12. 外部回答的统一保存与选择审核（2026-10-31 续）

新增 `submit_answer`，仅保存同一 MCP 进程已校验结束的票据对应结果，保存前再次核对来源版本。
复用 `application.knowledge` 的运行格式与保存路径；配置模型和外部 Agent 的结果共用反馈与知识索引。
成功重复提交返回同一 run_id，原始问答不因审核而改写；跨重启或写入中断的全局去重尚未实现。

新增 MCP agent 配置：retrieve/get/validate_answer/submit_answer；readonly 保持原来的三项工具。
两者都不允许演示填充，agent 只额外写待审核记录，不获得模型调用与审核权限。
feedback 可选择从1开始的 finding_numbers，整次审核仍兼容。未被选中的条目不改变状态。

本轮真实 pi/OpenCode 已走通校验与提交，但语义仍须人工审核；另修复了日期提示词混入真实问题、
同一来源远距离引用去重遗漏、保存上下文偏移和空白绕过长度限制。
授权范围、请求计量和最终检查见 [本轮记录](docs/iteration-20261031-continued.md)。

## 13. 按职责重构共用模块（2026-10-31）

本轮按 [开发规范](AGENTS.md#代码质量与重构规范) 适配 Google Python 风格及代码评审要求，
聚焦现有分析、问答和校验链路的职责拆分，未进行全仓格式化或存储迁移。

| 模块 | 职责 |
|---|---|
| `analysis.config` | `LLMConfig` 与白名单配置读取；不执行 shell |
| `analysis.redaction` | 已知密钥模式脱敏；不保证识别任意私人信息 |
| `analysis.artifacts` | 私有 JSON / UTF-8 文件的临时写入与原子替换 |
| `analysis.chatgpt` / `analysis.qa` | 分别承担批量分析和问答模型传输；依赖共用模块 |
| `application.knowledge` | 统一问答编排、至多一次修复与候选保存 |
| `application.reports` / `application.reviews` | 分别渲染报告、处理明确审核及索引事件 |
| `application.validation` | 用 dataclass 保存进程内票据状态，独立提取引用上下文 |

QA 不再依赖批量 ChatGPT 分析入口。评测脚本调用公开的 `analysis.artifacts.write_json`，
不再导入问答模块私有保存函数。`analysis.chatgpt` 的配置、脱敏、JSON 写入导出及
`application.knowledge.feedback` 保留兼容；新代码直接使用职责所属模块。

文件格式与结果路径保持原样；QA 缓存及批量分析的 JSON 写入现在也使用随机临时名和0600权限，
替代此前共享 `.tmp` 名和依赖默认 umask 的写法。单文件替换是原子的；JSON/Markdown 或
审核索引/留档之间仍不是事务，也未增加断电持久化保证。已有目录权限不由共用写入函数修改，
调用方仍需保护输出根目录。请求预算、一次修复、来源版本与人工审核边界保持原样。

接口注释进一步说明了缓存命中与未知用量的计数、空发现的校验语义，以及索引已提交但
JSON 留档失败的边界。`application.retrieval.retrieve_context` 使用明确的类型化关键字参数，
模型客户端和执行计划共用 `analysis.qa` 的请求/输入预算常量，数值仍为3次/50000字符。
校验会话复制读页的嵌套来源信息，并返回提交回执的副本，防止调用方修改已保存的内部状态；
成功重复提交仍返回原回执，不重新检查之后的来源变更，也不表示结论已通过人工审核。

## 14. 混合检索首批优化（2026-10-31）

完整取舍、后续阶段和验收见 [混合检索设计](docs/hybrid-search-design.md)。
当前是 BM25 与中文词法召回；自然中文可用双字 FTS5 索引，缺索引时扫描回退。
显式 terms 仍用原子串通道；尚无向量索引或语义重排。

`lake.search_config.SearchConfig` 把每路候选上限（默认40、范围1–100）与最终证据页数解耦。
`lake.ranking.fuse_rankings` 按通道名次做等权 RRF，同一通道同一ID只贡献一次，
`rank_constant` 默认仍为60。不同原始分数不直接相加，融合分数不代表答案可信概率。

`lake.passages.select_excerpt` 在有界候选正文中优先选择覆盖多个主题词的原文窗口，
使用原始 Unicode 坐标保留偏移。仍只预览前200000字以内内容、每页最多1600字；
字符预算裁剪可能继续缩短预览，因此最终引用仍须 get/validate_answer 校验。

显式启用诊断时，Lake 返回通道名次、原始分数、RRF贡献、候选/入选ID、裁剪与耗时；
application 另记录审核知识组装后的实际ID。诊断没有新增原文，但仍包含私人ID，且不属于
evidence 字符预算。默认不返回诊断。原SQLite查询截止时间和过滤条件继续生效，
超时返回部分候选时标明未完成，不把降级结果视为完整召回。

CLI `scripts/knowledge.py` 的 `--search-profile legacy` 使用旧解析、前缀匹配、候选数量及选段方式，
`--diagnostics` 将诊断保存在私有问答记录中，终端仍只打印运行摘要。
CLI/ask/MCP 默认走同一新检索实现；本轮未向 MCP 增加专家调参工具或外部模型权限。

`scripts/eval_hybrid.py` 使用新增 `eval/hybrid/` 固定合成语料，比较排序相关性与片段覆盖，
核验预算、回源偏移、源库未变和相同输入摘要；输出目录不可覆盖。
真实问题标签、旧固定基线与私人资料不因本实验改变。

### 中文索引首批实现

`lake.query_analysis` 分离原问题、最多32个中文相邻双字和最多8个结构化 ASCII 标识符。
自然问题去掉部分提问套话后做词法召回；2–4字完整中文查询额外要求原短语出现。
标识符带边界检查，Case17 不匹配 Case170 或 Case17_backup；普通英文词仍可前缀匹配。
否定、同义词与相对日期没有语义解析；涉及否定/相对日期时返回限制警告。

`lake.lexical_channels` 共用来源、时间和删除过滤，构造各路候选；所有读取在同一只读快照中。
`lake.chinese_index` 用 FTS5 索引标题前300字、正文前200000字的去重双字。
显式重建建立 `items_cjk_v1`、格式元数据及 insert/update/delete 失效触发器，失败回滚。
正常 `upsert_evidence` 在同事务写入新索引文档；直接 SQL 更新/替换使旧文档失效，
查询检测缺项后仅扫描未索引行并告警。来源、角色、时间和 tombstone 始终从当前源表读取。
重建前后源行摘要应相同，但数据库文件摘要会因派生索引变化；评测分别记录两种摘要。

新固定输入 `eval/hybrid-cjk/` 不提供手写 terms，另有不共享双字的同义问题与否定/时间缺口集。
审核知识检索在候选窗口截断前共用标识符/短语约束，避免相近名字从知识索引重新进入上下文。
本轮67项测试、四项 smoke、三种真实 SDK stdio 配置验证通过；没有重新运行 pi/OpenCode。
只验证本地合成库，未为私人数据库创建索引、未执行模型调用。
具体对照、未解决负例和后续门槛见 [设计第6节](docs/hybrid-search-design.md#6-中文专项首批验收)。

## 持续迭代：原文恢复与连接器（2026-10-31）

默认Local原文现与原ChatGPT版本化路径相同，完整hash寻址、0600临时写入/fsync与无覆盖发布。
`VersionedLocalRawStore` 是兼容名称。S3使用相同内容寻址及IfNoneMatch条件创建；权限错误不作缺失处理。
两种后端均可在指定root/bucket/prefix内读取旧URI并校验。只完成本地和S3替身，不代表真实OSS验收。

新增 `item_raw_refs` 绑定当前条目，`item_versions` 保存完整Evidence与原文关联；
版本指纹含source/角色/删除状态，不含可迁移的绝对URI。与 `lake.evidence.version_digest` 的
检索引用指纹用途不同，不互相替代。默认导入、来源游标、逻辑删除与派生索引同步在同一SQLite事务；
原文存储仍在事务之外。DB失败尽力保存孤立原文关联，不自动删除对象。

`lake.archive` 显式导出只读快照、全部原文历史和版本清单，从校验后的清单恢复空目录并重建FTS，
不需要旧SQLite或平台访问；连接配置和审核知识不迁移。旧库缺当前绑定必须显式重新导入。
64MiB清单/单对象、每表10万行、2GiB原文上限，损坏/缺失/错误引用失败不发布目标。
详细操作见 [recovery](docs/recovery.md)。

旧search/get/pack改用只读连接，时间在LIMIT前以julianday过滤、排序；零预算空包、负预算拒绝。
Notion的子块、分页和递归失败整批报错，404不等于删除。Calendar新增只读Google events.list和已有OAuth
刷新，最终分页完成后返回syncToken；410明确失败。ICS保留TZID和有效期，循环事件明确报告不支持。
`PullRecord.deleted`/`Evidence.deleted`仅承认明确取消/归档信号；归档仍保存原文与历史。
来源列表读取真实sources行，不加载密钥或访问网络，也不返回配置/游标正文。

`scripts/check_local.py` 统一运行测试、四个L0检查与三个SDKstdio配置，独立目录保留证据；
`requirements-lock.txt` 固定实测Linux/Python3.12环境。包数据补齐Notion/Calendar样例。
已核对GitHub远端并新增workflow；远端CI未执行。SDK检查不是实际pi/OpenCode验收。

## 持续迭代：约束与版本绑定分块（2026-10-31）

默认新增单否定谓词字面约束及单相对日期半开窗口，默认Asia/Shanghai，可固定reference_time。
每路候选、上下文和审核知识遵守约束；复杂句仍保留限制警告，不解释采纳/事实成立。
可选分块索引显式重建，绑定源版本及Unicode偏移。第三路按块召回并按父消息去重，
返回父消息预览和matched_chunk；正常导入同步、其他写入失效，查询不建索引。
只读、回源、固定标签和预算契约保持。131测试、四个L0和三个SDKstdio通过，
详细对照与保留的片段失败见 [本轮记录](docs/iteration-20261031-search-rules-chunks.md)。
无词面重叠问题仍待本地语义模型，人工语义标签和真实客户端验收单列。
