# 变更 Spec 索引

[产品 SPEC](../SPEC.md) 定义长期边界；本目录记录每次变更的可实现契约。流程见 [DEVELOPMENT](../DEVELOPMENT.md)，新建使用 [TEMPLATE](TEMPLATE.md)。

| 编号 | 主题 | 状态（以正文为准） | 范围 |
|---|---|---|---|
| [0001](0001-agent-workflow.md) | Agent 规则与架构流程 | done | 规则、架构、评审、检查与 CI |
| [0002](0002-raw-versioning.md) | Raw 版本完整性 | done | 作为获准本机平台的前置修复 |
| [0003](0003-local-product-platform.md) | 本机产品平台 | done | 负责人确认后建设；本机已运行 |
| [0004](0004-evidence-intelligence-roadmap.md) | 证据智能平台技术路线 | draft | 已完成设计；新增架构与阶段实施待确认 |
| [0005](0005-local-markdown-web-mvp.md) | 本地 Markdown 接入与单机 Web 闭环 | done | 最快单机生产落地：本地 Markdown、中英 BM25 检索与主题 Pack、Web 闭环 |
| [0006](0006-segments-and-sync-observability.md) | 章节派生切片与同步可观测性 | draft | 吸收 Pixeltable 派生切片与行级错误实践：SQLite segments/行号定位、sync_runs/sync_errors |
| [0007](0007-console-reading-workflow.md) | 工作台检索与阅读体验 | done | 界面重设、本机文档端到端验证 |
| [0008](0008-l0-fixture-clock.md) | L0 离线样本查询时钟 | done | 固定历史 fixture 的最近 30 天查询验收 |
| [0009](0009-console-reading-layout.md) | 工作台版式与正文排版 | done | 四页导航、按需筛选及 Markdown 阅读 |
| [0010](0010-mobile-review-and-sources.md) | 手机阅读回查与资料目录配置 | done | 移动操作复核、配置文件及增量接入 |
| [0011](0011-adopt-norma-storage-primitives.md) | 试点接入 `norma` 公共存储与检索原语 | done | `lake/db.py`、`lake/search_index.py`、`lake/vector_index.py` 复用 `norma` |
| [0012](0012-adopt-norma-reranker-and-packer.md) | 复用 `norma` 护栏重排器与上下文打包预算原语 | done | `lake/reranking.py`、`lake/query.py` 复用 `GuardedReranker`、`ContextPacker`、`estimate_tokens` |

状态：`draft → approved → implementing → done`；`superseded` 必须链接替代 spec。`done` 只表示该次验收已完成，不能覆盖全项目遗留问题。

后续建议顺序（不是开工授权）：

按单机 Web 优先落地策略，[SPEC-0005](0005-local-markdown-web-mvp.md) 已交付，下一项实施候选为 [SPEC-0006](0006-segments-and-sync-observability.md)（章节派生切片与同步可观测性）；[SPEC-0004](0004-evidence-intelligence-roadmap.md)（[技术路线](../TECHNICAL_ROADMAP.md)）中的向量/LLM/Agent 阶段暂缓，待 Web 单机日用与 MCP 闭环验证后再按真实需求裁剪推进。下列历史评审遗留项继续保留：

1. R2：raw envelope + raw-only replay/export，先确认恢复契约；当前已有 DB+raw 备份恢复。
2. R4：增量 cursor、删除同步、Calendar 错误契约，以及真实 Notion/OSS 联调。
3. R8：离线 L0 历史样本时钟已在 SPEC-0008 固定；剩余检索集与全仓 lint 整理。
4. 中文检索规模化性能、pack 信任/信号排序，有代表性评测后再扩展。

问题编号见 [整体评审](../reviews/2026-10-28-project-review.md)。每项实施前建立对应 spec；不要因为进入此列表就视为已批准。
