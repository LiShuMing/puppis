# 原文恢复、连接器与运行门禁迭代

日期：2026-10-31。对应 [TODO](TODO.md) T01–T08，本轮以新合成目录验证，未改真实资料库。
设计先写在 [recovery-design](recovery-design.md)、[connector-sync-design](connector-sync-design.md)。

- 默认Local/S3改为完整hash寻址，无覆盖发布；旧路径可读但不保证已覆盖历史可恢复。
- 导入新增当前raw关联和完整Evidence版本，DB失败尽力保存原文关联诊断；重导同版本不新增。
- 新增显式导出/恢复命令，检查全部历史对象、引用与当前版本，拒绝损坏/缺失和已有目标。
- search/get/pack不建表，按实际时刻在LIMIT前过滤；零预算空包、负预算拒绝。
- Notion子块错误不再吞掉，限制全批请求、层数和块数，循环游标明确失败；两脚本诊断不记录异常原文。
- Calendar新增只读Google事件分页/已有OAuth刷新，410明确失败；ICS保留TZID/有效期，循环事件不展开并拒绝。
- 来源列表反映已存储状态；显式取消/归档保留原文并逻辑删除，游标与数据同事务提交。
- 固定46项依赖，补齐wheel的schema/JSON/ICS资源，新增统一离线入口及GitHub工作流。

## 已执行证据

路径均在被忽略的 `data/dev-loop/20261031/`：

| 阶段 | 结果与路径 |
|---|---|
| 旧覆盖缺陷探针 | `raw-before.json`：旧URI相同、旧hash已不符 |
| T01–T05首次完整测试 | `pytest-t01-t05.log`，95项通过 |
| 新增同步检查 | `pytest-sync/`，32项针对性检查通过 |
| 完整门禁首次尝试 | `check-delivery-1/tests.log`，107通过、1失败；新增来源检查拦截旧隐式跨connector替换 |
| 兼容修复 | 保留旧隐式替换行为；显式source/connector同步仍拒绝冲突。原样例、标签、断言未放宽 |
| 最终完整门禁 | `check-delivery-2/result.json`，108项测试、四个L0脚本、full/readonly/agent三个真实SDKstdio全部通过 |
| 进程与只读 | `check-delivery-2/stdio/result.json`，三个自有服务退出、库摘要未变、模型请求0次 |
| 构建与资源 | `build-delivery.log`、`wheels-delivery/`，wheel必需资源检查通过 |
| 全新环境 | `fresh-install.log`，从公开镜像安装全部固定版本，uv pip check通过 |
| 安装包独立运行 | `fresh-wheel-proof/result.json`，Python -I从site-packages导入，两JSON及ICS样例可读，6条证据导出恢复通过 |

受限沙箱的初次MCP检查超时（`smoke-t01-t05.EtEExt/`），改到允许本地进程通信的环境后
`smoke-runtime.7r0n4c/`及最终统一门禁通过。PyPI构建依赖下载超时后使用公开阿里云镜像，版本不变。
没有把失败记录覆盖成成功，也没有清理其他任务数据。

本轮改动涉及的27个Python文件Ruff lint及格式检查通过；远端GitHubCI尚未执行，未push/部署。
S3仅使用内存替身检查条件写、权限拒绝及损坏对象；Calendar仅MockTransport检查，均无真实账号验收。
人工accepted、私人语义标签、真实pi/OpenCode重跑与长期质量观测保持独立TODO。
