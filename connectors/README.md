# connectors

Each source is a plugin: `pull(since) → PullRecord[]`.

Contract: `connectors/base.py` (`PullRecord`, `Connector`).  
Connectors **must not** import `serve/` or `lake/`.

| Source | Status |
|---|---|
| `notion/` | L0 — REST + fixture (`demo_pull.json`) |
| `calendar/` | JSON + timezone-aware ICS; read-only Google events API with existing OAuth tokens and incremental cursors; live-account acceptance separate |
| `chatgpt/` | Local export ZIP + manifest shards; visible text from the selected conversation branch |
| agentsview / github / x | Phase 1.5+ |

Ingest: `scripts/ingest_notion.py` / `scripts/ingest_calendar.py` → `lake.raw_store` → `lake.ingest`.  
Env list: `docs/connector-env.md`.

ChatGPT import and derived model analysis: [workflow](../docs/chatgpt-analysis.md).
