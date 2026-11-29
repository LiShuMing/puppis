"""Local Markdown directory connector: pull(since) -> PullRecord[]."""

from __future__ import annotations

import hashlib
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from connectors.base import PullRecord

CONNECTOR_ID = "local_md"
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
_IGNORED_DIRS = frozenset({"node_modules", "__pycache__", "build", "dist", "venv"})
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_FENCED_YAML_AFTER_H1_RE = re.compile(
    r"\A\s*#\s+[^\r\n]+\r?\n+\s*```ya?ml\r?\n(.*?)\r?\n```",
    re.DOTALL,
)
_H1_RE = re.compile(r"^#\s+(.+?)\s*#*\s*$", re.MULTILINE)
_YAML_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$")
_YAML_URL_RE = re.compile(r"^\s*-?\s*url\s*:\s*(.+)$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class LocalMarkdownConfigError(RuntimeError):
    """Raised when local Markdown root configuration is missing or invalid."""


def _safe_alias(raw: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_-]+", "_", raw.strip()).strip("_")
    return cleaned or "md"


def _source_id_for_root(alias: str, canonical_root: Path) -> str:
    digest = hashlib.sha256(str(canonical_root).encode("utf-8")).hexdigest()[:8]
    return f"src_local_md_{_safe_alias(alias).lower()}_{digest}"


def _item_id_for_file(source_id: str, rel_posix: str) -> str:
    digest = hashlib.sha256(f"{source_id}\0{rel_posix}".encode()).hexdigest()
    return f"md_{digest[:32]}"


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
        return value if value > 0 else default
    except ValueError:
        return default


def _roots_from_file(filename: str) -> list[tuple[str, Path]]:
    try:
        config_path = Path(filename).expanduser()
        if not config_path.is_file():
            raise OSError("expected a regular configuration file")
        lines = config_path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError, RuntimeError, ValueError) as exc:
        raise LocalMarkdownConfigError(
            "无法读取目录配置文件，请检查 EVIDPLANE_MD_ROOTS_FILE、读权限和 UTF-8 编码"
        ) from exc

    roots = []
    aliases = set()
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        alias, sep, directory = line.partition("=")
        alias = alias.strip()
        path = Path(directory.strip())
        if (
            not sep
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", alias)
            or not path.is_absolute()
            or "\0" in directory
        ):
            raise LocalMarkdownConfigError(
                f"目录配置文件第 {number} 行无效，应为 别名=绝对路径（别名用英文、数字、连字符或下划线）"
            )
        alias = _safe_alias(alias)
        if alias.lower() in aliases:
            raise LocalMarkdownConfigError(f"目录配置文件第 {number} 行的别名重复")
        aliases.add(alias.lower())
        roots.append((alias, path))
    if not roots:
        raise LocalMarkdownConfigError("目录配置文件没有登记目录，请加入一行 别名=绝对路径")
    return roots


def parse_md_roots(raw: str | None = None) -> list[tuple[str, Path]]:
    """Parse EVIDPLANE_MD_ROOTS into [(alias, Path), ...].

    Entries may be separated by ``os.pathsep`` (``:`` on POSIX) or newlines.
    Optional ``alias=/path/to/dir`` syntax names a root explicitly.
    """
    value = os.environ.get("EVIDPLANE_MD_ROOTS", "") if raw is None else raw
    if not value or not value.strip():
        filename = os.environ.get("EVIDPLANE_MD_ROOTS_FILE", "") if raw is None else ""
        return _roots_from_file(filename) if filename.strip() else []
    entries: list[str] = []
    for line in value.splitlines():
        for part in line.split(os.pathsep):
            item = part.strip()
            if item:
                entries.append(item)

    roots: list[tuple[str, Path]] = []
    used_aliases: set[str] = set()
    for entry in entries:
        alias: str | None = None
        path_str = entry
        if "=" in entry:
            left, right = entry.split("=", 1)
            if left.strip() and "/" not in left and "\\" not in left:
                alias = left.strip()
                path_str = right.strip()
        path = Path(path_str).expanduser()
        base_alias = _safe_alias(alias or path.name or "md")
        final_alias = base_alias
        suffix = 2
        while final_alias in used_aliases:
            final_alias = f"{base_alias}_{suffix}"
            suffix += 1
        used_aliases.add(final_alias)
        roots.append((final_alias, path))
    return roots


def _strip_yaml_quotes(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1].strip()
    return s


def _valid_http_url(candidate: str | None) -> str | None:
    if not candidate:
        return None
    cleaned = _strip_yaml_quotes(candidate)
    parsed = urlparse(cleaned)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return cleaned
    return None


def _parse_yaml_block(block: str) -> dict[str, Any]:
    """Minimal safe stdlib parser for top-level scalar metadata and source URLs."""
    meta: dict[str, Any] = {}
    urls: list[str] = []
    for raw_line in block.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        url_match = _YAML_URL_RE.match(raw_line)
        if url_match:
            valid = _valid_http_url(url_match.group(1))
            if valid and valid not in urls:
                urls.append(valid)
        if raw_line[0].isspace():
            continue
        kv = _YAML_KV_RE.match(raw_line)
        if not kv:
            continue
        key = kv.group(1).strip()
        val = _strip_yaml_quotes(kv.group(2))
        if val == "" or val in {"|", ">", "|-", ">-"}:
            continue
        meta[key] = val
        if key == "url":
            valid = _valid_http_url(val)
            if valid and valid not in urls:
                urls.append(valid)
    if urls:
        meta["external_urls"] = urls
    return meta


def parse_markdown_metadata(content: str) -> tuple[dict[str, Any], str]:
    """Return (metadata_dict, clean_body_without_leading_frontmatter)."""
    fm_match = _FRONTMATTER_RE.match(content)
    if fm_match:
        meta = _parse_yaml_block(fm_match.group(1))
        body = content[fm_match.end() :].lstrip("\r\n")
        return meta, body
    yaml_after_h1 = _FENCED_YAML_AFTER_H1_RE.match(content)
    if yaml_after_h1:
        meta = _parse_yaml_block(yaml_after_h1.group(1))
        return meta, content
    return {}, content


def _extract_title(meta: dict[str, Any], body: str, file_path: Path) -> str:
    title = meta.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    h1 = _H1_RE.search(body)
    if h1 and h1.group(1).strip():
        return h1.group(1).strip()
    return file_path.stem


def _parse_iso_date(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if _DATE_ONLY_RE.fullmatch(s):
        return f"{s}T00:00:00+00:00"
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _parse_since(since: datetime | None) -> datetime | None:
    if since is None:
        return None
    if since.tzinfo is None:
        return since.replace(tzinfo=UTC)
    return since.astimezone(UTC)


def _is_human_reviewed(meta: dict[str, Any]) -> bool:
    explicit = meta.get("human_reviewed")
    if isinstance(explicit, str):
        return explicit.strip().lower() in {"true", "yes", "1"}
    if isinstance(explicit, bool):
        return explicit
    status = str(meta.get("status") or "").strip().lower()
    tech_ver = str(meta.get("technical_verification") or "").strip().lower()
    return status == "finished" and tech_ver not in {"not-performed", "unverified", "false"}


def _collection_for_rel_path(alias: str, rel_posix: str) -> str:
    parent = Path(rel_posix).parent.as_posix()
    if parent in {"", "."}:
        return alias
    parts = [p for p in parent.split("/") if p]
    # Keep up to 2 directory levels (e.g. books/Deep_Understanding_LLVM) for clear grouping.
    return "/".join(parts[:2])


class LocalMarkdownConnector:
    """Read-only connector scanning configured local Markdown directories."""

    connector_id = CONNECTOR_ID

    def __init__(
        self,
        *,
        roots: list[Path | str | tuple[str, Path | str]] | None = None,
        max_file_bytes: int | None = None,
    ) -> None:
        if roots is not None:
            parsed: list[tuple[str, Path]] = []
            used: set[str] = set()
            for entry in roots:
                if isinstance(entry, tuple):
                    alias_raw, path_raw = entry
                    path = Path(path_raw).expanduser()
                    base = _safe_alias(alias_raw)
                else:
                    path = Path(entry).expanduser()
                    base = _safe_alias(path.name or "md")
                alias = base
                idx = 2
                while alias in used:
                    alias = f"{base}_{idx}"
                    idx += 1
                used.add(alias)
                parsed.append((alias, path))
            self._roots = parsed
        else:
            self._roots = parse_md_roots()
        self._max_file_bytes = (
            max_file_bytes
            if max_file_bytes is not None
            else _env_int("EVIDPLANE_MD_MAX_FILE_BYTES", DEFAULT_MAX_FILE_BYTES)
        )
        self.last_errors: list[dict[str, Any]] = []
        self.last_root_results: list[dict[str, Any]] = []

    def health(self) -> dict[str, Any]:
        root_infos: list[dict[str, Any]] = []
        any_ok = False
        for alias, raw_path in self._roots:
            exists = raw_path.is_dir()
            readable = exists and os.access(raw_path, os.R_OK | os.X_OK)
            canonical = raw_path.resolve() if exists else raw_path
            source_id = _source_id_for_root(alias, canonical)
            if readable:
                any_ok = True
            root_infos.append(
                {
                    "alias": alias,
                    "source_id": source_id,
                    "exists": exists,
                    "readable": readable,
                }
            )
        return {
            "connector_id": self.connector_id,
            "mode": "local_dir",
            "ok": bool(root_infos) and all(r["readable"] for r in root_infos),
            "partial_ready": any_ok,
            "root_count": len(root_infos),
            "roots": root_infos,
            "max_file_bytes": self._max_file_bytes,
        }

    def pull(self, since: datetime | None = None) -> list[PullRecord]:
        self.last_errors = []
        self.last_root_results = []
        if not self._roots:
            raise LocalMarkdownConfigError(
                "未配置本地 Markdown 目录。请在启动服务的环境设置 EVIDPLANE_MD_ROOTS=/path/to/docs"
            )
        cutoff = _parse_since(since)
        all_records: list[PullRecord] = []
        for alias, raw_path in self._roots:
            root_result = self._scan_root(alias, raw_path, cutoff)
            self.last_root_results.append(root_result)
            all_records.extend(root_result["records"])
        return all_records

    def _scan_root(
        self,
        alias: str,
        raw_path: Path,
        cutoff: datetime | None,
    ) -> dict[str, Any]:
        root_errors: list[dict[str, Any]] = []
        records: list[PullRecord] = []
        active_ids: set[str] = set()
        if not raw_path.is_dir() or not os.access(raw_path, os.R_OK | os.X_OK):
            source_id = _source_id_for_root(alias, raw_path)
            err = {
                "stage": "scan_root",
                "root_alias": alias,
                "error": "RootNotAccessible",
                "message": "configured markdown directory does not exist or is not readable",
            }
            root_errors.append(err)
            self.last_errors.append(err)
            return {
                "alias": alias,
                "source_id": source_id,
                "complete": False,
                "records": records,
                "active_item_ids": active_ids,
                "errors": root_errors,
            }

        canonical_root = raw_path.resolve()
        source_id = _source_id_for_root(alias, canonical_root)
        walk_failed = False

        def _on_walk_error(exc: OSError) -> None:
            nonlocal walk_failed
            walk_failed = True
            err = {
                "stage": "walk_dir",
                "root_alias": alias,
                "error": type(exc).__name__,
                "message": "directory traversal error",
            }
            root_errors.append(err)
            self.last_errors.append(err)

        for dirpath, dirnames, filenames in os.walk(
            canonical_root, topdown=True, onerror=_on_walk_error, followlinks=False
        ):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not d.startswith(".")
                and d not in _IGNORED_DIRS
                and not (Path(dirpath) / d).is_symlink()
            )
            for filename in sorted(filenames):
                if filename.startswith(".") or not filename.lower().endswith(".md"):
                    continue
                file_path = Path(dirpath) / filename
                rel_posix = file_path.relative_to(canonical_root).as_posix()
                try:
                    resolved = file_path.resolve(strict=True)
                except OSError as exc:
                    err = {
                        "stage": "stat_file",
                        "root_alias": alias,
                        "rel_path": rel_posix,
                        "error": type(exc).__name__,
                        "message": "cannot resolve file path",
                    }
                    root_errors.append(err)
                    self.last_errors.append(err)
                    continue
                if not resolved.is_relative_to(canonical_root):
                    err = {
                        "stage": "validate_path",
                        "root_alias": alias,
                        "rel_path": rel_posix,
                        "error": "SymlinkEscape",
                        "message": "symlink points outside configured markdown root",
                    }
                    root_errors.append(err)
                    self.last_errors.append(err)
                    continue
                if not resolved.is_file():
                    continue
                try:
                    st = resolved.stat()
                except OSError as exc:
                    err = {
                        "stage": "stat_file",
                        "root_alias": alias,
                        "rel_path": rel_posix,
                        "error": type(exc).__name__,
                        "message": "failed to stat markdown file",
                    }
                    root_errors.append(err)
                    self.last_errors.append(err)
                    continue
                if st.st_size > self._max_file_bytes:
                    err = {
                        "stage": "read_file",
                        "root_alias": alias,
                        "rel_path": rel_posix,
                        "error": "FileTooLarge",
                        "message": f"file exceeds {self._max_file_bytes} byte limit",
                    }
                    root_errors.append(err)
                    self.last_errors.append(err)
                    continue
                try:
                    content = resolved.read_text(encoding="utf-8", errors="strict")
                except (OSError, UnicodeDecodeError) as exc:
                    err = {
                        "stage": "read_file",
                        "root_alias": alias,
                        "rel_path": rel_posix,
                        "error": type(exc).__name__,
                        "message": "failed to decode UTF-8 markdown file",
                    }
                    root_errors.append(err)
                    self.last_errors.append(err)
                    continue

                item_id = _item_id_for_file(source_id, rel_posix)
                active_ids.add(item_id)
                mtime_dt = datetime.fromtimestamp(st.st_mtime, tz=UTC)
                mtime_iso = mtime_dt.isoformat()
                meta, clean_body = parse_markdown_metadata(content)
                doc_date = (
                    _parse_iso_date(meta.get("curated_date"))
                    or _parse_iso_date(meta.get("updated"))
                    or _parse_iso_date(meta.get("date"))
                )
                captured_at = doc_date or mtime_iso
                if cutoff is not None:
                    cap_dt = datetime.fromisoformat(captured_at)
                    if cap_dt < cutoff and mtime_dt < cutoff:
                        continue

                title = _extract_title(meta, clean_body, resolved)
                collection = _collection_for_rel_path(alias, rel_posix)
                external_urls = list(meta.get("external_urls") or [])
                primary_url = external_urls[0] if external_urls else None
                provenance: dict[str, Any] = {
                    "source": "export",
                    "human_reviewed": _is_human_reviewed(meta),
                    "root_alias": alias,
                    "rel_path": rel_posix,
                    "collection": collection,
                    "file_mtime": mtime_iso,
                }
                if meta.get("status"):
                    provenance["doc_status"] = str(meta["status"])
                if meta.get("type"):
                    provenance["doc_type"] = str(meta["type"])
                if doc_date:
                    provenance["doc_date"] = doc_date
                if external_urls:
                    provenance["external_urls"] = external_urls
                if meta.get("source_repository"):
                    provenance["source_repository"] = str(meta["source_repository"])

                raw_payload: dict[str, Any] = {
                    "schema_version": 1,
                    "root_alias": alias,
                    "rel_path": rel_posix,
                    "collection": collection,
                    "frontmatter": meta,
                    "content": content,
                }
                records.append(
                    PullRecord(
                        item_id=item_id,
                        connector_id=CONNECTOR_ID,
                        kind="markdown",
                        title=title,
                        url=primary_url,
                        captured_at=captured_at,
                        text=clean_body or title,
                        raw=raw_payload,
                        provenance=provenance,
                        collection=collection,
                    )
                )

        # Only allow tombstone reconciliation on an unfiltered scan with no directory walk failure.
        complete = (cutoff is None) and (not walk_failed)
        return {
            "alias": alias,
            "source_id": source_id,
            "complete": complete,
            "records": records,
            "active_item_ids": active_ids,
            "errors": root_errors,
        }
