# SPEC-0008 固定离线 L0 的 Notion 样本查询时钟

- 状态：done
- 日期：2026-11-29
- 确认依据：本轮负责人要求端到端验证当前项目；开发流程已将过期 fixture 的测试时钟列为单独 spec。本项只修复验证脚本。
- 复现：在 2026-11-29 运行 `EVIDPLANE_RAW_BACKEND=local .venv/bin/python scripts/smoke_l0_quality.py`，第 5 组的 2026-10 Notion 样本已超出查询的最近 30 天，`s["count"] >= 1` 失败。
- 方案：只在该组进程内固定 Lake 查询时钟为 2026-10-28 UTC。保留原始 fixture、30 天查询条件、返回条数、Pack 预算、引用和 MCP 断言。其他组使用原时钟。
- 验收：在本机日期运行原 L0 命令，9 组通过。恢复测试函数原时钟后，维护者可重现基线。数据与 API 无迁移。
- 验证记录：2026-11-29 在 macOS arm64、Python 3.13.5 上执行原命令，9 组检查通过，输出 `SMOKE_L0_QUALITY OK`。
