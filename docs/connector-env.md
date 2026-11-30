# Connector 环境变量

密钥与 token **只进环境 / secret 管理，不上仓、不写日志、不进 health 返回值**。

## 本地 Markdown

| 变量 | 用途 |
|---|---|
| `EVIDPLANE_MD_ROOTS_FILE` | 本机 UTF-8 配置文件路径。每行填写一个 `别名=绝对目录路径`。刷新或同步时重读。 |
| `EVIDPLANE_MD_ROOTS` | 直接指定目录，非空时优先于文件。 |

示例和启动命令见[本机目录接入](LOCAL_PLATFORM.md#接入本地-markdown-目录单机推荐)。

## 共用（Lake raw）

| 变量 | 默认 | 说明 |
|---|---|---|
| `EVIDPLANE_RAW_BACKEND` | `local` | `local` 或 `s3`（S3 兼容：OSS / MinIO） |
| `EVIDPLANE_RAW_ROOT` | `~/.evidplane` | 仅 local |
| `EVIDPLANE_S3_*` / `AWS_*` | — | 见 `deploy-ecs-oss.md` |
| `EVIDPLANE_DB`（别名 `PUPPIS_DB`） | `data/puppis.db` | SQLite 路径；或 Lake API 的 `db_path` 参数 |

S3/OSS raw storage uses Apache OpenDAL Python (`S3RawStore`, alias `OpenDalRawStore`); the existing `EVIDPLANE_S3_*` / `AWS_*` environment variables remain unchanged.

## Notion（`connectors/notion`）

| 变量 | 必需 | 说明 |
|---|---|---|
| `NOTION_TOKEN` | API 模式 | Internal integration secret |
| `NOTION_DATABASE_ID` | API（与 PAGE_IDS 二选一） | 指定库 |
| `NOTION_PAGE_IDS` | API（可选） | 逗号分隔 page id（多页：逐页拉取，单页失败进 `last_errors` / raw `errors/`，不拖垮整批） |
| `NOTION_HTTP_MAX_RETRIES` | 否 | 429/5xx 在首次之后的重试次数（默认 `4`；总尝试 = 1+该值） |
| `NOTION_HTTP_RETRY_BASE_SECONDS` | 否 | 指数退避基数秒（默认 `0.5`） |
| `NOTION_HTTP_RETRY_MAX_SECONDS` | 否 | 退避上限秒（默认 `8`）；若响应带 `Retry-After` 则优先生效 |

离线：

```bash
python scripts/ingest_notion.py --fixture --smoke-pack
```

## Calendar（`connectors/calendar`，`connector_id=google_calendar`）

| 变量 | 必需 | 说明 |
|---|---|---|
| `CALENDAR_ICS_PATH` | ICS 模式 | 本地 `.ics` |
| `CALENDAR_ICS_URL` | ICS 模式 | 公开/授权 ICS URL |
| `GOOGLE_CALENDAR_ICS_PATH` | 同上别名 | — |
| `GOOGLE_CALENDAR_CREDENTIALS` | API（与TOKEN二选一） | 已有authorized_user JSON路径，含refresh_token/client_id/client_secret |
| `GOOGLE_CALENDAR_TOKEN` | API（与CREDENTIALS二选一） | 已有访问令牌，仅用于只读GET |
| `GOOGLE_CALENDAR_ID` | API | 必须明确选择日历id |
| `CALENDAR_ICS_TIMEZONE` | 否，默认UTC | ICS浮动时间的默认时区，TZID优先 |

离线 fixture：

```bash
python scripts/ingest_calendar.py --fixture --smoke-pack
```

API只调用events.list，不交互授权、不写凭据文件，也不支持服务账号签名。
health只检查本地配置就绪，不证明远端鉴权。建议使用calendar.events.readonly授权范围。
`--resume` 读取已提交syncToken，不能同时指定--since/fixture/ICS；410失败要求显式完整重拉。
只有显式取消事件被逻辑删除，缺席不等于删除；重复事件的展开尚不支持。
Notion的--resume使用已提交编辑时间，inclusive重拉边界，重复输入保持幂等。
两脚本都可用--source-id明确区分不同源，游标随本批数据同事务提交。

## 狗粮最短路径（无云凭证）

```bash
cd /workspace/puppis
.venv/bin/python scripts/smoke_lake.py
.venv/bin/python scripts/ingest_notion.py --fixture --smoke-pack
.venv/bin/python scripts/ingest_calendar.py --fixture --smoke-pack
.venv/bin/python scripts/smoke_l0_quality.py   # 幂等/错误路径/pack 预算/MCP 质量门（独立临时 DB，不碰 EVIDPLANE_DB）
```

## 本地语义检索的独立配置

`EVIDPLANE_SEMANTIC`、`EVIDPLANE_MODEL_DIR`、`EVIDPLANE_VECTOR_INDEX`、
`EVIDPLANE_EMBEDDING_PYTHON`控制可选离线编码与独立向量索引；它们不使用LLM密钥。
阈值、重排、影子与私有事件说明见[本地语义检索](local-semantic-search.md)。
