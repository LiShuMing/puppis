# 可选本地语义检索

本功能在本机CPU运行公开BGE中文嵌入模型，把问题和原文块转换为数值向量。
默认仍为词法检索；开启后不调用外部LLM，也不在查询时下载模型。
下载公开软件与模型需要网络；原文编码和检索均在本机执行。

## 显式准备

使用Python3.12/Linux x86_64建立独立环境，保留默认`.venv`：

```bash
python3.12 -m venv .venv-embeddings
.venv-embeddings/bin/python -m pip install -r requirements-embeddings-lock.txt
.venv-embeddings/bin/python -m pip install --no-deps --no-build-isolation -e .
.venv/bin/python scripts/prepare_local_model.py --output /ABS/new-model-directory
```

额外环境约含CPU版torch2.5.1、transformers4.48.3及sentence-transformers3.4.1。
实际编码使用transformers的BGE CLS池化，不加载任意SentenceTransformer模块或remote code。
公开模型清单在`config/models/bge-small-zh-v1.5.json`：ModelScope固定提交、10个文件的大小与SHA256；
权重使用约96MB的safetensors，不使用pickle格式。模型目录中的manifest及所有声明文件在启动编码前复核。
离线worker只允许本地加载；每次查询独立子进程，60秒硬截止。它有模型冷启动开销，尚不是长期常驻推理服务。

随后在**明确选择的库**创建派生分块；这是显式写操作，先在隔离数据验证，不自动迁移私人库：

```bash
.venv/bin/python scripts/rebuild_chunk_index.py --db /ABS/selected-lake.db --size 400 --overlap 60
.venv/bin/python scripts/rebuild_vector_index.py --db /ABS/selected-lake.db \
  --output /ABS/new-vectors.db --model-dir /ABS/model-directory \
  --encoder-python /ABS/.venv-embeddings/bin/python
```

语义分块最多400个Unicode字符；分词后超过512tokens仍拒绝，不静默截断。
最多20000块、1024维；当前模型512维。向量是独立SQLite文件，绑定chunk_id及来源版本，
更新/删除后旧向量不能加入候选；新块未编码时警告并保留词法通道。重建输出必须为新路径。
它是有界精确余弦扫描，不是面向大规模的近似最近邻索引。

## 统一入口

CLI和MCP共用应用层配置，仅对当前子shell生效：

```bash
(
  export EVIDPLANE_SEMANTIC=1
  export EVIDPLANE_MODEL_DIR=/ABS/model-directory
  export EVIDPLANE_VECTOR_INDEX=/ABS/vectors.db
  export EVIDPLANE_EMBEDDING_PYTHON=/ABS/.venv-embeddings/bin/python
  .venv/bin/python scripts/knowledge.py retrieve '问题' --db /ABS/selected-lake.db
)
```

相似度下限默认0.65，可通过`EVIDPLANE_MIN_VECTOR_SCORE`显式设置；它不是相关性概率。
默认策略为词法候选为空时才补入向量；标识符沿用词法匹配与排序。
应用层先查询词法，已有结果且未要求重排时直接跳过编码器；精确标识符也跳过模型。
无需加载模型即可处理这些路径；空结果补召回和显式重排才承担冷启动成本。
Lake的`SearchConfig.semantic_mode=fuse`仅供复现直接融合实验，最终默认不采用该实验排序。
固定微型同义题在0.65时漏检，在显式0.55的探索实验中命中。0.55来自微型语料观察，
不是通用阈值或真实资料校准；未知领域必须另做固定标签验收，不能盲目降低。
模型缺失/变更、编码失败、索引缺失/不兼容/超时均附警告并回退词法；Lake本身不调用模型。
时间、来源、标识符和受限否定约束仍应用在各路候选预算之前。

`--rerank --deduplicate`为CLI显式开关；MCP通过`EVIDPLANE_RERANK=1`及
`EVIDPLANE_DEDUPLICATE=1`选择。重排复用BGE双塔相似度，固定RRF前N个候选，
不等于交叉编码器，也不提供蕴含判断；无向量则保留原排序并警告。两项默认关闭。
重排保留固定池，不因相似度低而丢弃已有候选；0.03内近似同分保留RRF顺序。
去重只折叠同来源、会话、角色、日期且完整标题/正文相同的条目。

## 影子对照与反馈

`EVIDPLANE_SHADOW=lexical`会额外执行词法检索，只记录对照，不替换主结果。
`EVIDPLANE_RETRIEVAL_EVENTS=/ABS/private/events.jsonl`才追加0600的事件文件；
默认只返回稳定`retrieval_metadata`，不因每次随机事件ID破坏相同证据结果的一致性。
事件保存问题摘要、配置/实现摘要、来源版本、索引/模型身份、降级警告、耗时与影子结果，
不保存问题或正文。摘要仍属私人派生数据，日志应留在私有目录。
影子是两个读快照，文件状态不变不能证明严格相同快照；长期评测应使用冻结数据。
明确反馈通过run_id及可选retrieval_event_id关联，accepted仍只能来自用户判断。

复现完整本地向量MCP协议链可运行`scripts/check_semantic_stdio.py --help`；
该脚本要求固定合成评测库，不是pi/OpenCode或真实资料语义验收。
最新结果与保留的失败见[本轮记录](iteration-20261031-semantic.md)。
