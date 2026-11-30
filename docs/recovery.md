# 证据导出与恢复

新导入默认按内容保留多个原文版本。`VersionedLocalRawStore` 是相同实现的兼容名称。
新的原文路径是 `sources/<源安全名>/raw/yyyy/mm/<条目安全名>/<完整sha256>.json`。
错误记录单独保留每次失败；默认本地路径兼容 `sources/notion/errors/...`。
本地原文单个对象上限64MiB，读取只允许指定根目录。S3写入使用条件创建，
服务不支持时失败；测试替身通过不代表 OSS 真实兼容性已验收。

导出明确选择库和原文目录，输出必须不存在。清单包含完整历史对象、当前关联、正文、
来源/角色/有效期、删除状态和增量游标；不包含连接配置、模型密钥和人工审核结论。
这仍是私人备份，请放在受控目录。导出/恢复临时目录0700，原文和清单0600。
单清单64MiB、每表10万行、原文总大小2GiB，超限明确失败。

```bash
.venv/bin/python scripts/archive_lake.py export \
  --db /ABS/source/lake.db --raw-root /ABS/source/raw --output /ABS/new-archive
.venv/bin/python scripts/archive_lake.py restore \
  --archive /ABS/new-archive --output /ABS/new-restored
```

恢复生成 `new-restored/lake.db` 与 `new-restored/raw/`，原文摘要不变，URI改为新位置；
重建普通FTS。中文双字索引是派生数据，可按需显式运行：

```bash
.venv/bin/python scripts/rebuild_chinese_index.py --db /ABS/new-restored/lake.db
```

旧库没有 `item_raw_refs` / `item_versions` 时，必须先用原授权输入显式重新导入，
建立当前原文关联。程序不猜当前版本，也不能找回过去已覆盖的原文；历史hash对应对象
缺失或损坏时导出失败，不悄悄丢弃该版本。重新导入同内容可更新存储位置，证据身份
不因绝对路径变化而改变。重复输入不增加证据版本，来源/角色变化和显式删除属于新版本。

原文与SQLite没有跨存储事务。DB失败会尽力保存原文URI/摘要及阶段诊断，便于使用原输入
重试；错误存储也失败时明确没有持久化。未被DB引用的孤立原文不会被自动删除。
恢复来源状态标记 `restored`；重新连接平台前，需明确账号/目标并自行提供凭据。
