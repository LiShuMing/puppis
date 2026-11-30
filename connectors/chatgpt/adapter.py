"""Stream exported conversations without extracting attachments or executing content."""

from __future__ import annotations

import json
import zipfile
from collections import Counter
from datetime import datetime, timezone
from io import TextIOWrapper
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

from connectors.base import PullRecord

CONNECTOR_ID = "chatgpt_export"


def _array_objects(binary, *, max_record_chars: int = 96 * 1024 * 1024):
    stream = TextIOWrapper(binary, encoding="utf-8")
    decoder = json.JSONDecoder()
    buf = ""
    started = False
    eof = False
    while True:
        if not eof and (not buf.strip() or not started):
            chunk = stream.read(1024 * 1024)
            eof = not chunk
            buf += chunk
        buf = buf.lstrip()
        if not started:
            if not buf.startswith("["):
                raise ValueError("conversation shard must be a JSON array")
            buf = buf[1:]
            started = True
        buf = buf.lstrip()
        if buf.startswith(","):
            buf = buf[1:].lstrip()
        if buf.startswith("]"):
            return
        try:
            obj, end = decoder.raw_decode(buf)
        except json.JSONDecodeError:
            if eof:
                raise ValueError("incomplete conversation shard") from None
            chunk = stream.read(1024 * 1024)
            eof = not chunk
            buf += chunk
            if len(buf) > max_record_chars:
                raise ValueError("conversation exceeds bounded parser limit")
            continue
        if not isinstance(obj, dict):
            raise TypeError("conversation must be an object")
        yield obj
        buf = buf[end:]


def _timestamp(value: Any, fallback: Any = None) -> str:
    for candidate in (value, fallback):
        if isinstance(candidate, (int, float)):
            return datetime.fromtimestamp(candidate, timezone.utc).isoformat()
    raise ValueError("missing message and conversation timestamp")


def current_branch(conv: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    mapping = conv.get("mapping") or {}
    current = conv.get("current_node")
    if not current or current not in mapping:
        raise ValueError("missing_current_branch")
    seen: set[str] = set()
    path = []
    while current:
        if current in seen or current not in mapping:
            raise ValueError("cyclic_or_incomplete_branch")
        seen.add(current)
        node = mapping[current]
        if isinstance(node.get("message"), dict):
            path.append((current, node["message"]))
        current = node.get("parent")
    return list(reversed(path))


class ChatGPTExportConnector:
    connector_id = CONNECTOR_ID

    def __init__(self, archive: str | Path, *, archive_sha256: str = ""):
        self.archive = Path(archive).expanduser().resolve()
        self.archive_sha256 = archive_sha256
        self.stats: Counter = Counter()
        self.issues: list[dict[str, str]] = []
        self.inventory: list[dict[str, Any]] = []

    def health(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "mode": "local_export",
            "ok": self.archive.is_file(),
        }

    def iter_records(self, since: datetime | None = None) -> Iterator[PullRecord]:
        self.stats.clear()
        self.issues.clear()
        self.inventory.clear()
        seen_conversations: set[str] = set()
        with zipfile.ZipFile(self.archive) as archive:
            names = set(archive.namelist())
            if "export_manifest.json" in names:
                if archive.getinfo("export_manifest.json").file_size > 8 * 1024 * 1024:
                    raise ValueError("export manifest exceeds size limit")
                manifest = json.loads(archive.read("export_manifest.json"))
                entry = manifest.get("logical_files", {}).get("conversations.json", {})
                shards = entry.get("files") or ["conversations.json"]
            else:
                shards = ["conversations.json"]
            if not shards or len(shards) > 1000 or len(set(shards)) != len(shards):
                raise ValueError("invalid conversation shard manifest")
            for shard in shards:
                if shard not in names or not shard.endswith(".json"):
                    raise ValueError("missing or invalid conversation shard")
                with archive.open(shard) as binary:
                    for conv in _array_objects(binary):
                        self.stats["conversations"] += 1
                        cid = str(conv.get("conversation_id") or conv.get("id") or "")
                        if not cid or cid in seen_conversations:
                            raise ValueError("missing or duplicate conversation ID")
                        seen_conversations.add(cid)
                        try:
                            branch = current_branch(conv)
                        except ValueError as exc:
                            self.issues.append(
                                {"conversation_id": cid, "reason": str(exc)}
                            )
                            self.stats["excluded_conversations"] += 1
                            continue
                        count = chars = 0
                        for sequence, (node_id, msg) in enumerate(branch):
                            role = (msg.get("author") or {}).get("role")
                            content = msg.get("content") or {}
                            meta = msg.get("metadata") or {}
                            channel = msg.get("channel") or meta.get("channel")
                            if (
                                role not in ("user", "assistant")
                                or content.get("content_type")
                                not in ("text", "multimodal_text")
                                or channel in ("analysis", "justify", "confidence")
                                or meta.get("is_visually_hidden_from_conversation")
                                or msg.get("recipient") not in (None, "all")
                            ):
                                self.stats["excluded_messages"] += 1
                                continue
                            text = "\n".join(
                                p
                                for p in content.get("parts", [])
                                if isinstance(p, str)
                            ).strip()
                            if not text:
                                self.stats["nontext_or_empty_messages"] += 1
                                continue
                            captured = _timestamp(
                                msg.get("create_time"), conv.get("create_time")
                            )
                            if since is not None and datetime.fromisoformat(
                                captured
                            ) < since.replace(tzinfo=since.tzinfo or timezone.utc):
                                continue
                            mid = str(msg.get("id") or node_id)
                            provenance = {
                                "source": "agent"
                                if role == "assistant"
                                else "platform",
                                "origin": CONNECTOR_ID,
                                "human_reviewed": False,
                                "author_role": role,
                                "conversation_id": cid,
                                "message_id": mid,
                                "sequence": sequence,
                                "archive_sha256": self.archive_sha256,
                                "selected_branch": True,
                            }
                            count += 1
                            chars += len(text)
                            self.stats[f"{role}_messages"] += 1
                            self.stats[f"{role}_chars"] += len(text)
                            yield PullRecord(
                                item_id=f"chatgpt_{cid}_{mid}",
                                connector_id=CONNECTOR_ID,
                                kind=f"{role}_message",
                                title=str(conv.get("title") or "Untitled conversation"),
                                url=f"https://chatgpt.com/c/{quote(cid, safe='')}",
                                captured_at=captured,
                                text=text,
                                raw={
                                    "schema_version": 1,
                                    "conversation_id": cid,
                                    "title": conv.get("title"),
                                    "conversation_create_time": conv.get("create_time"),
                                    "node_id": node_id,
                                    "message": msg,
                                    "provenance": provenance,
                                },
                                provenance=provenance,
                            )
                        self.inventory.append(
                            {
                                "conversation_id": cid,
                                "title": conv.get("title"),
                                "created_at": _timestamp(conv.get("create_time")),
                                "visible_messages": count,
                                "text_chars": chars,
                                "shard": shard,
                            }
                        )

    def pull(self, since: datetime | None = None) -> list[PullRecord]:
        return list(self.iter_records(since))
