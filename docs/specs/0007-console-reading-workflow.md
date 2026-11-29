# SPEC-0007 本机工作台的检索与阅读体验

- 状态：done
- 日期：2026-11-29
- 确认依据：负责人在本次会话直接要求重新设计前端展示和交互，并用本机文件端到端验证。沿用 SPEC-0005 已交付的四视图、主题 Pack、章节和可回查引用。本次范围是界面与隔离验收。
- 基线：`47f6d23`。概览首屏展示口号和流程说明；主题检索后需在 Pack 重新输入条件；引用打开条目后仍需自行找章节。

## 展示与交互

概览提供检索、资料数和来源数、最近证据及按集合浏览。证据库区分标题、摘录和元信息，允许用户把关键词、来源、集合和时间带入 Pack。生成后展示引用与可复制的完整正文。详情显示笔记位置和已有外链，章节名能对应到当前正文时定位到章节。重复或失效的定位应允许阅读完整正文。参考 Joplin 的直接查找笔记、Paperless-ngx 的文档列表与详情分工，仅借鉴交互思路。[Joplin](https://joplinapp.org/help/apps/search/) · [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx/blob/main/docs/usage.md#the-web-ui)

## 实现与兼容

复用 `console/static`、既有 hash 路由和同源 HTTP API。显示用户文本走 DOM 文本节点；外链需验证协议并由用户点击。资料持久化格式、raw、MCP 工具及 Pack 字符估算沿用已交付契约。回滚本次静态文件即可恢复原界面。历史版本读取及持久化行号仍在 SPEC-0004/0006 的设计范围。

## 验收

1. 用本机仓库的 Markdown，在独立 DB 和 raw 中从浏览器同步，检索已知正文、查看来源，从同一范围生成 Pack 并按引用回查。
2. 搜索、筛选、分页、空结果、复制与抽屉关闭可操作；桌面与 390px 手机可阅读四视图，没有横向溢出。核验关键词和范围传递、外链与笔记位置区分、当前章节定位。
3. 保留原浏览器 smoke 的导入、惰性 HTML、零外部请求及重启持久化断言。检查单元、架构、离线 L0 及 MCP；将基线问题与本次回归分别记录。

## 验证记录

2026-11-29，macOS arm64、Python 3.13.5、Playwright 1.58 / Chromium。使用独立 DB 和本地 raw。

| 验收 | 执行结果 |
|---|---|
| AC-1 本机资料 | 浏览器同步本仓 `docs/`，概览搜索 BM25，在证据库选择 specs 集合，一键带入 Pack。核对复制正文、引用章节、文件相对路径、raw 实际字节哈希，以及 raw 中的 Markdown 与磁盘原文件相同。重复同步返回未变。独立 stdio MCP 客户端连接同库，完成 search/get/pack/get，800 字符估算 token 预算内可回查。 |
| AC-2 界面 | 桌面 1440px、手机 390px 截图目视检查。浏览器 smoke 以 32 篇匹配样本翻页并返回；本机文件测试覆盖无结果、集合入口、手机详情。关闭引用恢复焦点，剪贴板与正文相等。 |
| AC-3 回归 | 52 项 pytest 通过。浏览器 smoke 输出 13 项通过，含重启、惰性 HTML、零外部请求、四视图无横向溢出。架构检查 22 个 Python 文件通过；JS 语法与 diff 检查通过。标准 L0 在修复 fixture 测试时钟后 9 组通过，见 [SPEC-0008](0008-l0-fixture-clock.md)。 |

复跑浏览器回归可执行 `EVIDPLANE_RAW_BACKEND=local .venv/bin/python scripts/smoke_console_browser.py`。本机文件路径用例将 `EVIDPLANE_MD_ROOTS` 配成 `evidplane=<仓库>/docs`，并指定临时 DB 和 raw。
