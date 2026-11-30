# 真实 Agent 回答接入统一审核流程

日期：2026-10-31，接续[上一轮](iteration-20261031.md)。变更均在本地，未提交、未发布。

用户已直接授权将 SQL 聚合相关限量摘录发送到之前指定的模型端点，并要求不限制请求次数持续打磨。
本轮真实测试不设置请求次数上限；输入、输出、超时、逐字引用及一次修复规则继续保留。

## 这次补上的闭环

此前本地 ask 能保存问答并接收反馈；外部 Agent 虽能校验引用，其回答还留在客户端日志里。
新增 `submit_answer` 将校验票据对应的最终回答保存为相同的待审核记录：

```mermaid
flowchart LR
    A[pi / OpenCode] --> R[retrieve → get]
    R --> V[validate_answer，最多一次修复]
    V --> S[submit_answer，保存待审核候选]
    S --> Run[统一 knowledge/runs：JSON + Markdown]
    Ask[配置模型 ask] --> Run
    Run --> Human[用户按要点审核]
    Human --> Index[有效审核知识索引]
    Index --> R
```

`submit_answer(task_id, validation_id, question)` 不接收新 findings，防止校验后替换回答。
只允许已结束的票据，保存前再次核对来源版本；同进程中成功提交相同票据与问题，返回同一 run_id。
候选状态始终 unreviewed，不写 accepted。服务端模型调用为0，外部 Agent 的真实用量由评测代理另记，
不能把 server_model_calls=0 理解为 Agent 没有调用模型。
票据和提交去重仍是进程内状态，未实现跨重启恢复或写入中断后的全局去重。

## MCP 配置

| EVIDPLANE_MCP_PROFILE | 工具 | 写入范围 |
|---|---|---|
| readonly | retrieve / get / validate_answer | 不保存候选；显式私有审计可写 |
| agent | 上述工具 + submit_answer | 本地待审核记录；不改原始资料库 |
| full | 包括 ask / feedback / 原有兼容工具 | 模型仍需 execute=true；反馈须来自用户判断 |

新增 agent 配置避免给外部 Agent ask 或 feedback 权限。它不能代替用户认可自己的回答。
agent 和 readonly 即使带着演示开关，也不会自动填样例。

## 按要点审核

现在 `feedback` 支持 finding_numbers，编号与 Markdown 报告一致，从1开始。
不指定时兼容整次运行审核。只认可或撤销一条，不改变其余要点的审核资格。

```bash
# 只有用户明确认可第一条后才执行
.venv/bin/python scripts/knowledge.py feedback RUN_ID accepted \
  --output data/chatgpt-lism/knowledge --finding 1

# 只撤销第一条，保留其他已审核要点
.venv/bin/python scripts/knowledge.py feedback RUN_ID revoked \
  --output data/chatgpt-lism/knowledge --finding 1
```

真实候选本轮全部未审核；合成测试模拟认可与撤销，不能替代用户的真实判断。

## 实测发现与修正

1. 两个客户端均在真实资料上通过引用校验、角色与空结果检查，资料库校验值不变。
2. 新增提交后，两个客户端均实际调用 submit_answer；保存结果与最后校验的 findings 一致。
3. 复查发现旧提示词把合成样例的“必须写成验收日期”要求带进真实 SQL 问题。
   OpenCode 一版回答引用通过，但两条陈述同时含验收标签和消息日期，读取页没有验收信息。
   此记录保留为语义待复核风险，不因引用正确就认定陈述正确。
   提示词改为仅原文提及时保留该日期含义。最终两个客户端的四条陈述不再附加验收标签；
   仍不能将这次修正推广为完整语义准确率。
4. 修复同一原文两处相距很远的引用被按 item_id 去重的问题。审核知识现在保留所需的不同摘录；
   页面数量预算不足时不返回缺少支撑片段的知识。
5. 保存的引用上下文偏移与实际正文页一致；空白字符不能绕过引文或陈述长度限制。
6. 测试支持 `--max-calls 0` 表示不限制请求数量，移除 OpenCode 固定8步上限；
   `--expected-model-host` 在请求前核对授权目的地，配置漂移会直接失败。

## 验证范围

- 35项针对性测试通过，含原有用例与跨入口提交、重复提交、过期票据、单条审核及远距离引用。
- 原有 Lake / Pack / MCP / 完整 L0 检查通过，使用 `/tmp` 独立样例库。
- full / readonly / agent 三种真实 stdio 客户端检查通过，agent 还验证重复提交返回同一记录。
- 真实资料共6次独立客户端运行：基础校验、首次提交、最终修正，各含 pi/OpenCode。
  最终两次各调用 retrieve 2次、get 2次、validate_answer 1次、submit_answer 1次。
- 本轮真实模型调用31次，返回292675 tokens，未知用量0；没有请求次数上限。
- 原始资料库未改写；没有自动认可真实结论。临时代理和本轮拥有的 Agent/MCP 进程已退出。

以上客户端“通过”指程序引用与协议验收，不是人工语义认可。旧版本的日期风险已单独留档。
角色覆盖也不能代表相关性与完整召回。

私有结果在 `data/agent-eval/20261031-continued/`，包括授权范围、各次结果、汇总、日期风险诊断和待审核候选链接。
本轮不会修改上一轮失败记录，也不补写人工标签。后续重点是审核真实候选、补固定问题的语义标签，
以及派生知识索引的导出恢复。

## 复现最终链路

```bash
.venv/bin/python scripts/eval_agent_mcp.py --agent pi --persist-answer \
  --db data/chatgpt-lism/lake.db --output data/agent-eval/NEW_PI_RUN \
  --max-calls 0 --expected-model-host token-plan.cn-beijing.maas.aliyuncs.com

.venv/bin/python scripts/eval_agent_mcp.py --agent opencode --persist-answer \
  --db data/chatgpt-lism/lake.db --output data/agent-eval/NEW_OPENCODE_RUN \
  --max-calls 0 --expected-model-host token-plan.cn-beijing.maas.aliyuncs.com
```

每次使用新输出目录，保存失败与成功记录。输入和超时仍有上限；不发送 ZIP、隐藏思考或模型密钥。
