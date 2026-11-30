# 离线向量、重排与可追踪反馈迭代

日期：2026-10-31。对应[清单](TODO.md)T11–T14；先设计于
[专项设计§9–11](hybrid-search-design.md#9-e后半本地向量模型与索引t11先设计)。
操作见[本地语义检索](local-semantic-search.md)。未修改固定语料、标签和历史报告。

## 实现与默认行为

- 可选CPU模型放在独立环境，公开BGE中文small权重与分词器逐文件验SHA256，固定ModelScope提交。
  仅本地safetensors加载，禁止remote code和运行时下载；未向下载地址发送私人语料。
- `analysis.local_embeddings`在有真实截止的独立进程编码；Lake仅接收数值向量，
  独立SQLite索引绑定chunk_id/来源版本。当前块缺失/更新/删除排除旧向量，故障明确退回词法。
- 默认向量仅补词法空结果，标识符保持词法排序；直接融合保留为显式实验。
  可选固定池双塔重排不新增/删除候选，0.03内近似同分保留原次序；精确去重不跨角色、日期或会话。
  重排与去重默认关闭，没有证明真实相关性收益。
- 统一入口增加实现、分块配置、向量模型身份与来源版本；显式开启才写私有事件。
  默认稳定metadata不带随机时间/ID。影子词法结果不替换主结果，失败单列。
  反馈通过run_id及可选retrieval_event_id关联，仍需用户明确accepted。
- 滚动“最近N天”按N×24小时计算，修复跨夏令时时23/25小时偏差；日/周/月仍按当地日历。

## 保留的失败与修正

证据都在被忽略的`data/dev-loop/20261031/`，没有覆盖先前实验：

| 观察 | 证据与处理 |
|---|---|
| 0.65阈值仍漏检无共同双字同义题 | `semantic-eval/hybrid/`；正确材料余弦约0.569。后续显式0.55实验命中；该阈值来自微型探索，不是通用校准 |
| 直接RRF融合改变相关条目次序 | `semantic-eval/cjk-hybrid/`，nDCG约0.943，低于词法0.979；默认改为空结果补召回 |
| 用余弦阈值删已有候选导致标识符漏检 | `semantic-eval/cjk-rerank-fixed/`，Recall0.8125；修正为标识符词法排序、重排不丢固定池 |
| 空候选池缺少重排method字段 | `semantic-eval/cjk-rerank.log`；补齐空池契约与回归测试 |
| 每次随机事件ID破坏local/plan相同证据契约 | `pytest-semantic-initial.log`；默认只返回稳定metadata，写事件明确开启后才有事件ID |
| pip模块不在既有uv环境中 | `wheel-semantic.log`；改用已固定的PEP517构建后端，并用uv向隔离环境安装新wheel |

## 固定输入最终结果

下表向量实验显式使用0.55；源库、问题、标签、输出预算固定，均校验回源偏移、字符预算和库摘要未变。
“原8题”最终未启用重排；中文12题和semantic-gaps另启用可选重排/去重。

| 评测 | 词法对照 | 最终结果 |
|---|---|---|
| 原8题Recall/MRR/nDCG | 分块后1 / 1 / 0.974473 | 1 / 1 / 0.974473，片段2/2，空题1/1 |
| 中文12题Recall/MRR/nDCG | 1 / 1 / 0.979249 | 1 / 1 / 0.979249 |
| 中文12题返回相关比例 | 0.9 | 0.9，未获得进一步提升 |
| 中文12题空结果/禁止命中 | 4/4、0 | 4/4、0 |
| semantic-gaps的两道有标签题Recall/MRR | 0.5 / 0.5 | 1 / 1；无词面重叠题命中cache |
| semantic-gaps的相对日期空题 | 1/1 | 1/1；相反方案禁止命中0 |

最终结果目录：`semantic-original/final/`、`semantic-eval/cjk-final/`、`semantic-eval/gaps-final/`。
这只有8/12/3题的合成证据；不等于真实资料相关性、语义准确率或性能证明。
本地每次模型子进程有冷启动成本；记录的耗时包含并发测试干扰，不能用于生产性能结论。
中文12题平均每题会话数1.25→1.25，累计用户页15→15（本组没有助手页）；没有把覆盖稳定说成新增收益。
该实验逐题显式调用编码器，观察到中位数约5.75秒，相比词法约2.3毫秒；这不是受控性能基准，
但暴露了无必要冷启动。随后统一应用入口改为先查词法，已有结果/精确标识符路径不启动编码器，
仅补召回或显式重排才编码；新增测试直接禁止这些路径启动worker，而非依赖模糊耗时断言。
向量索引本组61440字节，原8题81920字节，模型载荷96378296字节，不含额外运行时体积。
逐题覆盖、耗时与总体模型用量保存于`summary-final.json`，未冒充真实规模性能数据。

## 工程与运行验收

- `check-final/result.json`：162项测试、Lake/Pack/MCP/L0四个smoke、full/readonly/agent三个SDKstdio通过。
  之后事件摘要补充自身/知识索引实现和审核知识摘要，34项相关测试再通过。
- 最后词法优先跳过worker的编排变更，72项相关测试通过；完整163项测试通过，见`pytest-final-routing.log`。
  最终三个SDK配置再检查见`stdio-routing-final/result.json`。
- `semantic-stdio-routing/result.json`（先前`semantic-stdio-final/`亦通过）：真实stdio协议执行本地模型→空词法补召回→get→validate_answer，
  影子词法为空，原库不变、自有服务退出、外部模型请求0。它不是pi/OpenCode。
- `installed-wheel-complete/result.json`：最终wheel安装在隔离site-packages，Python`-I`执行，
  未从checkout导入；NotionJSON、CalendarJSON、ICS各3条，6条证据导出恢复，数值向量检索通过。
  默认安装不导入torch；公开模型运行另有前述实际编码和MCP证据。
- 涉及Python文件Ruff及`git diff --check`通过；最新包资源检查包含向量/重排/事件模块，不含私人目录。
  没有push、部署或执行远端CI。

## 真实跨Agent回归

沿用已记录授权，仅SQL聚合限量摘录至指定阿里云qwen3.8-max，取消请求次数上限但保留
每次输入、累计输入、超时和一次修复边界。两个客户端使用默认词法配置；真实库没有创建向量索引。

| 客户端 | 实际调用 | 验收 |
|---|---|---|
| pi | retrieve2 / get3 / validate2 / submit1 | 首次一条引文被拒绝，修复后2条通过；空结果披露、待审核提交通过 |
| OpenCode | retrieve2 / get2 / validate1 / submit1 | 2条首次通过；空结果披露、待审核提交通过 |

证据为`agents/pi-real/result.json`、`agents/opencode-real/result.json`。
两者原库摘要未变、MCP子进程退出；新增的两个候选仅保存为unreviewed，没有调用feedback或自动认可。
本轮真实客户端共13次模型请求，返回用量151027tokens；未知用量0，不含本地CPU编码。
客户端使用各自实际模型；共享校验只核验逐字引用、角色和来源版本，不证明陈述含义或用户采纳。

剩余X01人工标签与明确审核、X02真实平台/OSS/远端CI、X03长期观测仍未验收，不能由合成测试代替。
