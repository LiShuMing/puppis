# 统一检索、问答与反馈

本次增量把个人资料的消费入口统一为“问题 → 证据 → 回答 → 反馈”。
本地模式和模型模式使用同一 SQLite、同一检索函数和同一证据格式。
LLM API 是模型推理接口，本实现没有外网搜索，也没有让远端模型直接访问本地磁盘。

```mermaid
flowchart TD
    User[用户问题] --> App[application：统一任务入口]
    App --> Local[lake.query.retrieve：本地查证据]
    App --> Planner[analysis：可选 LLM 提取检索词]
    Planner --> Local
    Local --> Evidence[统一证据：ID、摘录、时间、角色、来源]
    Evidence --> Agent[Agent 使用自己的模型回答]
    Evidence --> Answer[analysis：配置的 LLM 回答]
    Answer --> Check[逐字引用与角色检查]
    Check --> Run[本地问答记录：JSON + Markdown]
    Run --> Review[用户反馈：认可、否定、需补充]
    Review --> Record[独立审核索引，绑定来源版本并支持撤销]
    Record --> Local
    Check --> Repair[失败最多修复一次]
    Repair --> Run
```

## 接口与职责

| 层 | 职责 |
|---|---|
| `lake.query.retrieve` | 只读检索，返回受字符预算约束的证据，不调用模型、不初始化或填充数据库 |
| `analysis.qa` | 读取配置后执行有上限的模型请求、缓存、计量；复用现有脱敏与引用检查 |
| `application.knowledge` | 编排检索、模型、引用检查、结果保存与反馈 |
| CLI / MCP | 调用统一任务入口；不实现模型传输、平台连接或密钥解析 |

`retrieve` 使用 FTS5 的 BM25 排序与中文词法召回，按各通道排名融合。
自然中文问题提取最多32个相邻双字，有中文索引时查询索引，否则有界扫描回退并告警；
2–4字完整短语要求原文中出现，结构化标识符采用完整边界匹配。
默认仍是词面检索：单个明确否定谓词和单个日/周/月窗口采用受限规则；复杂形式继续返回警告，
不等同于语义理解。相对日期按Asia/Shanghai解释为消息captured_at窗口，可在SearchConfig指定参考时刻/时区。
可选版本绑定分块索引增加第三路召回，返回matched_chunk及父消息准确偏移；同义语义召回仍待向量阶段。
显式提供短关键词仍走原子串通道；模型模式可提取关键词，再调用同一个检索函数。
显式关键词最多8个，候选每通道最多100条，
SQLite 查询设3秒进度截止时间；超时会标记候选不完整。
时间与来源过滤在查询中执行，不会因“最新50条”限制排除较早聊天。
中英混合词拆分，剔除“提问、助手建议”等回答要求；命中助手消息时补充同会话之前的用户消息，
并优先让不同会话得到覆盖。补充的用户上下文不代表用户接受了助手建议。
每条候选最多读取正文前20万字符，并从命中附近截取最多1600字符；超长正文尾部仍可能遗漏。
默认最多8条、证据数组序列化后最多14000字符。这不是模型 token 的硬上限，
也不包括问题和系统提示；模型客户端另限制每次任务总输入50000字符、最多3次请求（包含最多一次修复）。

中文索引由显式命令 `.venv/bin/python scripts/rebuild_chinese_index.py --db <选定库>` 创建，
会写入所选数据库；只读检索不会自动执行。先在合成库/授权副本评测，再决定是否对真实库重建。
查询时始终使用最新来源过滤和角色；正常导入同步索引，绕过导入的修改触发失效与缺项回退。

## 本地使用

从仓库根目录运行。下面的数据库是已经导入的私人资料，结果写入同一被 Git 忽略的目录。

```bash
# 只查本地，不读模型配置，不发网络请求
.venv/bin/python scripts/knowledge.py retrieve 'SQL 优化器' \
  --db data/chatgpt-lism/lake.db --term SQL --term 优化器

# 默认仅生成本地计划，不发请求
.venv/bin/python scripts/knowledge.py ask '我以前讨论过哪些 SQL 优化主题？' \
  --db data/chatgpt-lism/lake.db

# 显式执行：读取 ~/.env 的 LLM_ 配置，最多三次模型调用（含一次修复）
.venv/bin/python scripts/knowledge.py ask '我以前讨论过哪些 SQL 优化主题？' \
  --db data/chatgpt-lism/lake.db --execute

# 使用已知检索词，跳过模型提取关键词步骤，最多两次模型调用（回答及可选修复）
.venv/bin/python scripts/knowledge.py ask '总结我对 SQL 优化的提问' \
  --db data/chatgpt-lism/lake.db --term SQL --execute

# 用真实的 run_id 记录用户判断；需要用户本人明确给出判断
.venv/bin/python scripts/knowledge.py feedback RUN_ID needs_more \
  --output data/chatgpt-lism/knowledge --note '需要补充另一阶段的资料'
```

CLI 只输出状态、数量、计量和结果位置，不把私人正文打印到终端。
结果保存在 `<数据库目录>/knowledge/runs/<run_id>.json` 和同名 `.md`，
缓存放在 `knowledge/cache/`；反馈放在 `knowledge/feedback/<run_id>/`。
新建资料目录权限700，问答与反馈文件权限600；仍应选择私人目录，不公开或提交这些产物。
`--output` 可以覆盖输出位置，用户需保证该路径被忽略且访问范围合适。

## MCP 使用

已有 MCP 配置的 `EVIDPLANE_DB` 指向目标资料库后，重启该 MCP 子进程加载新工具。

- `retrieve(question, terms?, source?, since_days?, limit?, max_chars?)`：返回证据，供 Agent 自己回答。
- `get(item_id, offset=0, max_chars=6000)`：只读回查正文页；长文可按摘录的 `excerpt_start` 定位。
- `validate_answer(task_id, answer, validation_id="")`：仅检查实际 get 页；失败返回 issues 和修复票据，同一任务只允许修复一次。
- `submit_answer(task_id, validation_id, question)`：在 agent/full 配置保存已结束校验的候选，返回统一 run_id，不接受替换 findings，不自动认可。
- `ask(question, execute=false, ...)`：与 CLI 共用任务；默认计划，`execute=true` 才请求模型。
- `feedback(run_id, verdict, note?, finding_numbers?)`：保存用户真实判断；可按从1开始的要点编号选择，不由 Agent 擅自代替用户认可。

MCP 入口不接收任意环境文件和输出路径；模型配置固定从服务用户的 `~/.env` 读取，
结果保存到选定数据库旁的 `knowledge/`。演示样例填充默认关闭，仅 full 模式显式
`EVIDPLANE_DEMO_SEED=1` 开启。跨 Agent 可用 `EVIDPLANE_MCP_PROFILE=readonly`，
只开放 retrieve/get/validate_answer；由 Agent 使用自己的模型，避免再调用 ask 嵌套推理。
需要保存外部 Agent 回答时设 `EVIDPLANE_MCP_PROFILE=agent`，额外开放 submit_answer；
仍无 ask/feedback 权限，不自动填样例。成功重复提交在同一进程中返回同一记录。
跨 Agent 最新实测见 [续轮记录](iteration-20261031-continued.md)。

## 引用、失败与闭环边界

模型回答只展示通过程序校验的要点：必须引用本次发送的摘录、消息 ID 必须存在、
引文必须逐字出现；用户原话与历史助手建议分别核验角色。
不接纳自由生成的无引用正文。引用正确不等于结论语义正确，仍需人工判断。
基础脱敏不能保证识别所有个人信息；远端模型只接收整理后的问题与限量证据片段。

找不到资料时返回 `insufficient_evidence`，不发回答请求；部分候选引用不合格时返回
`partial`；网络、配置或模型格式失败返回 `model_error` 并保存已经取得的证据。修复失败会保留初次通过的要点和单独的 repair_error。
引用校验失败最多再请求模型修复一次；网络错误不自动重试。缓存命中不记作新用量，未取得完整用量的请求单列 `unknown_usage_calls`。

用户明确 accepted 后，当前运行中通过程序校验的要点才进入独立 `knowledge/index.sqlite3`。
本地检索、配置模型与第三方 Agent 都会收到最多2条匹配的有效审核知识，以及支撑它们的原始消息摘录。
引用仍必须指向原始消息，摘要不能成为新的事实证据；返回的 reviewed_knowledge 单独标识用户审核状态。
rejected/needs_more/revoked 均移除有效资格，保留审核事件历史。原文正文或来源元数据变化、角色变化、
删除会使旧知识退出检索；不自动迁移到新版本。

```bash
# 仅在用户本人明确认可该运行的要点后执行
.venv/bin/python scripts/knowledge.py feedback RUN_ID accepted \
  --output data/chatgpt-lism/knowledge --reviewer local_user --finding 1

# 撤销第一条审核知识，其余条目状态不变，保留原问答与事件历史
.venv/bin/python scripts/knowledge.py feedback RUN_ID revoked \
  --output data/chatgpt-lism/knowledge --finding 1 --note '撤销第一条判断'
```

旧运行没有 version_sha256，不能直接认可入索引，需要重新生成并审核。
版本摘要来自当前 SQLite 的文本与来源元数据，不是原始对象 hash。审核人只是调用方声明的名称，
没有账号认证；本产品仍限定本地自用。任务票据仅在 MCP 进程内生效，重启或新 task_id 不提供全局限额。
完整协议、固定问题集与本轮证据见 [迭代记录](iteration-20261031.md)。
网页入口、HTTP API、向量检索和联网搜索不在本次实现中。

## 本次验证（2026-10-30）

- 16项针对性测试通过，涵盖既有导入/分析与新增检索、引用拒绝、缓存、超时和反馈。
- 原有 Lake、Pack、MCP、完整 L0 检查通过；默认受限执行环境的 MCP 检查超时，
  在可正常运行 MCP 的执行环境中完成验证。
- 真实 stdio 客户端完成新工具检索、问答计划、合成反馈调用，没有模型请求。
- 真实资料 CLI 问答完成：7条候选证据、3条通过引用校验的回答，2次模型请求，
  已返回用量7870 tokens；逐条回查引文，资料库校验值未改变。
- 相同问题复查命中两块缓存，无新增请求。离线 wheel 已构建，包含新增模块，不含私人资料。

这些是单次功能验证，不能代表所有真实问题的召回质量，也不代表用户已认可模型结论。
