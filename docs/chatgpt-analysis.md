# 本地聊天资料导入与模型试分析

## 范围

`connectors.chatgpt.ChatGPTExportConnector` 读取用户指定的 ChatGPT 导出 ZIP，
支持 `export_manifest.json` 中的分片和单个 `conversations.json`。
不解压附件，不读取聊天 HTML，不执行导出内容。
以 `current_node` 的祖先链还原当前分支，只索引可见的用户和助手文本；
思考字段、隐藏消息、工具消息和非当前分支不进入分析。分支缺失会记录为排除项。

原始 ZIP 保留不变。导入目录保存其 SHA-256、库存清单与排除原因。
本流程显式使用 `VersionedLocalRawStore`，以内容 hash 为对象名并原子发布；
相同内容复用对象，不同内容保存为独立版本，已有对象损坏时显式报错。
旧的 `LocalRawStore` / S3 路径语义尚未整体迁移。

Lake 新增 `item_details` 表保存完整来源 JSON 和有效时间，兼容旧 `items` 表。
`get` 返回完整来源；助手消息标记 `source=agent`、`author_role=assistant`，
入库可信度设为 0.5。此权重暂不代表已实现语义排序。

## 安装与导入

使用 Python 3.12+、SQLite FTS5，并安装 `pyproject.toml` 所列依赖。
本次执行验证的关键版本：Python 3.12.13、MCP 2.3.0、Pydantic 2.14.1、httpx 0.28.1。

```bash
.venv/bin/python scripts/ingest_chatgpt.py /absolute/path/export.zip \
  --output data/my-chatgpt-export
```

输出：

- `lake.db`：独立检索库，不调用样例填充。
- `raw/`：按内容版本保存的原文对象。
- `import.json`：源文件校验值、导入计数、会话库存和排除原因。

重复执行相同导出可续导、不会重复增加条目；同一输出目录拒绝另一份不同 hash 的导出。
跨导出比对需明确选择新目录或另行设计合并流程，不能把单份快照导入当作删除同步。

## 准备分析：默认不发请求

```bash
.venv/bin/python scripts/analyze_chatgpt.py \
  --db data/my-chatgpt-export/lake.db \
  --output data/my-chatgpt-export/analysis \
  --env-file ~/.env --sample 10
```

只读取 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`LLM_TIMEOUT`，
不把 `.env` 当 shell 执行，不打印或保存 API key。
环境变量优先于文件。接口必须为 HTTPS 的 OpenAI 兼容 Chat Completions API。
准备阶段写 `plan.json`，包含模型、接收端主机、抽样和覆盖范围，不含密钥。

## 执行小批试分析

下面命令将所选原文片段发送到配置的接收端；仅在用户授权的范围内执行。

```bash
.venv/bin/python scripts/analyze_chatgpt.py \
  --db data/my-chatgpt-export/lake.db \
  --output data/my-chatgpt-export/analysis \
  --env-file ~/.env --sample 10 \
  --max-calls 21 --max-input-chars 150000 --execute
```

默认按时间分层抽 10 个会话，并纳入最长会话；每会话最多选择两块，
超过两块时取首尾。每块约 6000 字符的消息 JSON，单条助手正文最多取前 800 字符，
长用户正文切成片段。报告逐会话注明实际涉及消息、正文字符和是否部分覆盖。
这是一种探索性抽样，不能据此评价整个人或全部项目。

基础脱敏会替换当前 API key、常见密钥样式和部分环境变量赋值；
不承诺识别所有敏感内容。历史消息视为不可信资料，模型没有工具执行权限。
阿里云兼容接口的新增请求使用 `enable_thinking=false`，减少抽取任务的额外生成开销。
相同输入已经通过校验的缓存结果仍复用，不因这项请求调优而重复分析。

模型输出按“用户明确表达 / 历史助手建议 / 模型推断”分类，要求逐字引用。
本地验证消息 ID、引用是否出现在实际提交片段中，以及用户事实是否引用了用户消息；
不通过的发现被拒绝，不自动修改原文。通过引用检查仍不等于语义已获人工认可。
分块完成后尝试跨会话合并，仍检查原文引用。

缓存键包含输入、系统提示词、提示词版本、模型和接收端，成功结果可在相同配置下复用。
无自动重试；实际 HTTP 尝试计入本次请求上限。连接失败、格式错误、输出截断、
预算耗尽会保存部分结果并返回非零状态。字符上限不是 token 或费用上限；
请求设置 `max_tokens=2500`，但这不是费用硬上限：本次配置的服务返回过更大的
`completion_tokens` 计数，可能包含额外计量，不能把请求参数当作计费证明。
实际 token 记录取自服务端返回，单价未知时不估算费用。

## 结果与使用

- `report.md`：逐块通过引用检查的详细发现。
- `synthesis.md`：跨会话汇总；仅在汇总成功且有有效发现时生成。
- `sources/`：选定的脱敏文本片段，报告可点击回看；部分执行时需结合完成块数判断。
- `results.json`：覆盖、发现、拒绝数量、本次请求与 token 用量。
- `cache/`：成功的结构化结果；`progress.json` 记录阶段进度。

续跑会在 `results.json` 保留各次执行摘要、累计请求尝试及已返回的 token 用量。
超时调用可能已被服务端处理但没有返回用量，单独记为未知，不计成零费用。

实际执行的数据位于 `data/chatgpt-lism/`；该目录被 Git 忽略，文件默认使用私有权限。
不要将真实资料、报告、配置或原始 ZIP 加入提交。原始来源必须保留，
这些派生文件还不能替代独立的导出/空库恢复能力。

检索已有资料可使用 `lake.query.search(q=..., source='chatgpt_export', db_path=...)`，
再通过 `get(item_id, db_path=...)` 获取全文与完整消息来源。
现有全文检索没有专门的中文分词或向量召回，检索质量仍需真实问题评测。

## 验证

```bash
.venv/bin/python -m pytest -q tests/test_chatgpt.py
```

测试使用合成 ZIP 和模拟模型响应，覆盖分支、排除、版本保留、角色、
引用拒绝、配置读取、覆盖记录、缓存与请求预算。模型真实可用性与用户资料分析结果
须另外查看本地执行记录，不能由模拟测试推断。
