# SPEC-0012：复用 `norma` 护栏重排器与上下文打包预算原语

- 状态：done
- 日期：2026-12-19（Asia/Shanghai）
- 需求来源：用户在当前会话明确授权（`/goal 高质量完成上述p0-p3所有目标`）
- 关联：`docs/specs/0011-adopt-norma-storage-primitives.md`、`lake/reranking.py`、`lake/query.py`

## 问题与证据

1. `lake/reranking.py` 手写了固定候选池截断、分数排序、缺失向量尾部保留及 SHA-256 正文哈希，与 `norma.retrieval.GuardedReranker` 和 `norma.blobs.sha256_bytes` 存在功能重复。
2. `lake/query.py` 的 `_estimate_tokens` 按固定 4 字符/token 估算，未区分中文字符密度，且 `pack_work` 的预算裁剪与条目装箱逻辑与 `norma.context.estimate_tokens` / `ContextPacker` 重复。

## 目标与非目标

- **目标**：
  - 在 `lake/reranking.py` 中通过 `norma.retrieval.GuardedReranker` 执行固定候选池边界、未知/重复 ID 校验、有限数值校验与缺失向量尾部保序，并保留既有 `tie_margin = 0.03` 近分保序规则与返回结构；`deduplicate()` 复用 `norma.blobs.sha256_bytes`。
  - 在 `lake/query.py` 中把 `_estimate_tokens` 委托至 `norma.context.estimate_tokens`，在 `pack_work()` 中基于 `norma.context.ContextPacker` 完成硬预算约束下的条目选择，严格维持 `token_estimate <= budget_tokens` 契约。
- **非目标**：
  - 不更改 `chunk-cosine-f32-v1` 不可变向量快照格式与只读检索零写入不变量。
  - 不引入任何网络依赖到 `lake/`（保持 `scripts/check_architecture.py` 通过）。

## 方案与架构

- 依赖方向：`lake/` → `norma.retrieval` / `norma.context` / `norma.blobs`（纯本地无网络模块）。
- `lake/reranking.py`：
  - 将 SQL 查询得到的 `scores` 包装为 `Reranker` 适配器交由 `GuardedReranker(..., max_pool_size=len(pool), preserve_pool=True, fallback_on_error=False)` 校验与排序，再按既有 `0.03` 阈值做近分 RRF 保序分组。
- `lake/query.py`：
  - `_estimate_tokens(text)` 直接委托 `norma.context.estimate_tokens(text)`；`_trim_to_budget` 采用二分查找保证中英混排下 `estimate_tokens(trimmed) <= budget`。
  - `pack_work()` 将候选 Markdown 块封装为 `ContextItem`，通过 `ContextPacker(budget_tokens=..., allow_item_truncation=True)` 执行硬预算装箱并保持引用 `cites` 与正文一致。

## 验收标准

- AC-1：`.venv/bin/python scripts/check_architecture.py` 通过，无违规依赖。
- AC-2：`lake/reranking.py` 通过 `GuardedReranker` 完成重排护栏校验且 `tests/test_reranking_events.py` 全部通过。
- AC-3：`lake/query.py` 复用 `norma.context` 完成中英混排 token 估算与 `pack_work` 装箱，且 `tests/test_search_and_pack.py` 与 `tests/test_norma_integration.py` 及全量离线回归全部通过。

## 确认记录

- 负责人：用户在当前会话（2026-12-19）通过 `/goal` 明确授权推进 P0–P3 全部去重与验收目标。

## 交付与验证记录

- **实际改动**：`lake/reranking.py`（通过 `norma.retrieval.GuardedReranker` 执行候选池边界、未知/重复 ID 与有限分数校验，并保持既有 `tie_margin = 0.03` 近分保序规则；`deduplicate()` 委托 `norma.blobs.sha256_bytes`）、`lake/query.py`（`_estimate_tokens` 委托 `norma.context.estimate_tokens`，`_trim_to_budget` 二分裁剪，`pack_work()` 接入 `norma.context.ContextItem` / `ContextPacker`）、`tests/test_norma_integration.py`。
- **验证环境**：Python 3.12.13（`.venv`）、SQLite 3.50.4、`norma` editable。
- **验证结果**：
  - AC-1：`.venv/bin/python scripts/check_architecture.py` → `Architecture OK (46 Python files)`。
  - AC-2 & AC-3：`ruff check lake/reranking.py lake/query.py tests/test_norma_integration.py` → `All checks passed!`；`.venv/bin/python -m pytest -q tests/test_norma_integration.py tests/test_architecture.py tests/test_vector_index.py tests/test_chinese_search.py tests/test_search_and_pack.py tests/test_reranking_events.py tests/test_console.py` → **76 passed in 7.20s**。
- **未运行范围**：浏览器 Playwright E2E 与真实外部连接器拉取。
- **P4 增量补充（2026-12-19）**：`lake/raw_objects.py` 与 `lake/raw_store.py` 内的 SHA-256 哈希统一委托至 `norma.blobs.sha256_bytes` / `sha256_text`，保持不可变路径与校验契约字节级不变。
- **A/B 清理补充（2026-12-19）**：彻底移除薄兼容壳文件 `lake/ranking.py` 与 `analysis/redaction.py`，所有调用方与测试直接调用 `norma.retrieval.fuse_channels` 与 `norma.security.Redactor`。
