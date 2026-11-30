"""Calendar adapter: pull(since) → PullRecord[] via fixture, ICS, or read-only Google API."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.request import urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from connectors.base import PullRecord
from connectors.calendar.google import GoogleCalendarClient

CONNECTOR_ID = "google_calendar"
_FIXTURE_PATH = Path(__file__).with_name("demo_pull.json")


class CalendarConfigError(RuntimeError):
    """Raised when required calendar config is missing or invalid."""


def _parse_since(since: datetime | None) -> datetime | None:
    if since is None:
        return None
    if since.tzinfo is None:
        return since.replace(tzinfo=UTC)
    return since.astimezone(UTC)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # All-day dates: YYYY-MM-DD
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        s = s + "T00:00:00+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _item_id_for(event_id: str) -> str:
    clean = re.sub(r"[^0-9a-zA-Z_-]", "_", str(event_id)).lower()
    return f"cal_evt_{clean}"


def _event_start_iso(event: dict[str, Any]) -> str | None:
    start = event.get("start")
    if isinstance(start, dict):
        return start.get("dateTime") or start.get("date")
    if isinstance(start, str):
        return start
    return event.get("dtstart") or event.get("DTSTART")


def _event_end_iso(event: dict[str, Any]) -> str | None:
    end = event.get("end")
    if isinstance(end, dict):
        return end.get("dateTime") or end.get("date")
    if isinstance(end, str):
        return end
    return event.get("dtend") or event.get("DTEND")


def _event_updated_iso(event: dict[str, Any]) -> str:
    for key in ("updated", "last_edited_time", "created", "created_time"):
        if event.get(key):
            return str(event[key])
    start = _event_start_iso(event)
    if start:
        return str(start)
    return datetime.now(UTC).isoformat()


def _event_to_record(event: dict[str, Any]) -> PullRecord:
    eid = str(event.get("id") or event.get("uid") or event.get("UID") or "unknown")
    if not eid or eid == "unknown":
        raise CalendarConfigError("calendar event is missing its stable ID")
    title = (
        event.get("summary")
        or event.get("SUMMARY")
        or event.get("title")
        or f"Event {eid[:12]}"
    )
    desc = event.get("description") or event.get("DESCRIPTION") or ""
    url = event.get("htmlLink") or event.get("url") or event.get("URL")
    start = _event_start_iso(event)
    end = _event_end_iso(event)
    text_parts = [str(title)]
    if start:
        text_parts.append(f"start: {start}")
    if end:
        text_parts.append(f"end: {end}")
    if desc:
        text_parts.append(str(desc).strip())
    text = "\n".join(text_parts)
    return PullRecord(
        item_id=(
            "cal_api_"
            + hashlib.sha256(
                json.dumps([event["_calendar_id"], eid]).encode()
            ).hexdigest()
            if event.get("_calendar_id")
            else _item_id_for(eid)
        ),
        connector_id=CONNECTOR_ID,
        kind="event",
        title=str(title),
        url=str(url) if url else None,
        captured_at=_event_updated_iso(event),
        text=text,
        raw=event,
        provenance={
            "source": "platform",
            "human_reviewed": False,
            **(
                {"calendar_id": event["_calendar_id"]}
                if event.get("_calendar_id")
                else {}
            ),
            **(
                {"ics_timezone": event["_ics_timezone"]}
                if event.get("_ics_timezone")
                else {}
            ),
        },
        deleted=str(event.get("status", "")).lower() in ("cancelled", "canceled"),
        valid_from=str(start) if start else None,
        valid_to=str(end) if end else None,
    )


def records_from_events(
    events: list[dict[str, Any]],
    *,
    since: datetime | None,
) -> list[PullRecord]:
    cutoff = _parse_since(since)
    out: list[PullRecord] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        rec = _event_to_record(event)
        if cutoff is not None:
            # Prefer updated; fall back to start
            stamp = _parse_iso(rec.captured_at) or _parse_iso(rec.valid_from)
            if stamp is not None and stamp < cutoff:
                continue
        out.append(rec)
    if len({rec.item_id for rec in out}) != len(out):
        raise CalendarConfigError("calendar input has duplicate or colliding event IDs")
    return out


# --- minimal ICS parser (VEVENT only) ---


def _unfold_ics(text: str) -> str:
    # RFC 5545 line folding: CRLF + space/tab continuation
    return re.sub(r"\r?\n[ \t]", "", text)


def _parse_ics_vevents(
    text: str, *, default_timezone: str = "UTC"
) -> list[dict[str, Any]]:
    text = _unfold_ics(text)
    events: list[dict[str, Any]] = []
    blocks = re.split(r"(?i)BEGIN:VEVENT", text)
    for block in blocks[1:]:
        end = re.search(r"(?i)END:VEVENT", block)
        body = block[: end.start()] if end else block
        fields: dict[str, str] = {}
        timezones: dict[str, str] = {}
        for line in body.splitlines():
            line = line.strip()
            if not line or ":" not in line:
                continue
            name, _, value = line.partition(":")
            parts = name.split(";")
            name = parts[0].upper()
            for param in parts[1:]:
                if param.upper().startswith("TZID="):
                    timezones[name] = param.split("=", 1)[1].strip('"')
            fields[name] = value.strip()
        if not fields:
            continue
        if fields.get("RRULE") or fields.get("RDATE") or fields.get("RECURRENCE-ID"):
            raise CalendarConfigError(
                "ICS recurrence expansion is not supported; export individual occurrences"
            )
        uid = fields.get("UID")
        if not uid:
            raise CalendarConfigError("ICS event requires UID")
        start_raw = fields.get("DTSTART")
        end_raw = fields.get("DTEND")
        event: dict[str, Any] = {
            "id": uid,
            "uid": uid,
            "summary": fields.get("SUMMARY"),
            "description": fields.get("DESCRIPTION", "").replace("\\n", "\n"),
            "url": fields.get("URL"),
            "status": (fields.get("STATUS") or "confirmed").lower(),
            "updated": (
                _ics_dt_to_google_shape(
                    fields.get("LAST-MODIFIED") or fields.get("DTSTAMP") or start_raw,
                    timezone_name=timezones.get(
                        "LAST-MODIFIED",
                        timezones.get(
                            "DTSTAMP", timezones.get("DTSTART", default_timezone)
                        ),
                    ),
                )
                or {}
            ).get("dateTime")
            or (_ics_dt_to_google_shape(start_raw) or {}).get("date"),
            "start": _ics_dt_to_google_shape(
                start_raw, timezone_name=timezones.get("DTSTART", default_timezone)
            ),
            "end": _ics_dt_to_google_shape(
                end_raw, timezone_name=timezones.get("DTEND", default_timezone)
            ),
            "_ics_timezone": timezones.get("DTSTART", default_timezone),
            "_source": "ics",
        }
        events.append(event)
    return events


def _ics_dt_to_google_shape(
    value: str | None, *, timezone_name: str = "UTC"
) -> dict[str, str] | None:
    """Preserve date-only values; resolve floating or TZID time explicitly."""
    if not value:
        return None
    value = value.strip()
    if re.fullmatch(r"\d{8}", value):
        return {"date": datetime.strptime(value, "%Y%m%d").date().isoformat()}
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=ZoneInfo(timezone_name))
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise CalendarConfigError(
            "invalid ICS timestamp or unsupported timezone"
        ) from exc
    return {"dateTime": stamp.isoformat()}


class CalendarConnector:
    """pull(since) from fixture JSON, ICS file/URL, or Google Calendar API."""

    connector_id = CONNECTOR_ID

    def __init__(
        self,
        *,
        fixture_path: str | Path | None = None,
        ics_path: str | Path | None = None,
        ics_url: str | None = None,
        timeout: float = 30.0,
        calendar_id: str | None = None,
        token: str | None = None,
        credentials_path: str | Path | None = None,
        cursor: dict | None = None,
        default_timezone: str | None = None,
    ) -> None:
        self._fixture_path = Path(fixture_path) if fixture_path else None
        env_ics = os.environ.get("CALENDAR_ICS_PATH") or os.environ.get(
            "GOOGLE_CALENDAR_ICS_PATH"
        )
        self._ics_path = (
            Path(ics_path) if ics_path else (Path(env_ics) if env_ics else None)
        )
        self._ics_url = ics_url or os.environ.get("CALENDAR_ICS_URL")
        self._timeout = timeout
        self._calendar_id = calendar_id or os.environ.get("GOOGLE_CALENDAR_ID")
        self._token = token or os.environ.get("GOOGLE_CALENDAR_TOKEN")
        self._credentials_path = credentials_path or os.environ.get(
            "GOOGLE_CALENDAR_CREDENTIALS"
        )
        self._cursor = cursor
        self.next_cursor: dict = {}
        self._default_timezone = default_timezone or os.environ.get(
            "CALENDAR_ICS_TIMEZONE", "UTC"
        )

    def health(self) -> dict[str, Any]:
        if self._fixture_path is not None:
            return {
                "connector_id": self.connector_id,
                "mode": "fixture",
                "ok": self._fixture_path.is_file(),
                "fixture": str(self._fixture_path),
            }
        if self._ics_path is not None or self._ics_url:
            ok = True
            if self._ics_path is not None:
                ok = self._ics_path.is_file()
            return {
                "connector_id": self.connector_id,
                "mode": "ics",
                "ok": ok,
                "has_ics_path": self._ics_path is not None,
                "has_ics_url": bool(self._ics_url),
            }
        return {
            "connector_id": self.connector_id,
            "mode": "api",
            "ok": bool(self._calendar_id and (self._token or self._credentials_path)),
            "has_credentials": bool(self._token or self._credentials_path),
            "has_calendar_id": bool(self._calendar_id),
            "readiness_only": True,
        }

    def pull(self, since: datetime | None = None) -> list[PullRecord]:
        if self._fixture_path is not None:
            return self._pull_fixture(since)
        if self._ics_path is not None or self._ics_url:
            return self._pull_ics(since)
        if not self._calendar_id or not (self._token or self._credentials_path):
            raise CalendarConfigError(
                "API requires GOOGLE_CALENDAR_ID and token / authorized_user credentials"
            )
        self.next_cursor = {}
        batch = GoogleCalendarClient(
            self._calendar_id,
            token=self._token,
            credentials_path=self._credentials_path,
            timeout=self._timeout,
        ).pull(since=since, cursor=self._cursor)
        records = records_from_events(
            [{**event, "_calendar_id": self._calendar_id} for event in batch.events],
            since=None,
        )
        self.next_cursor = batch.cursor
        return records

    def _pull_fixture(self, since: datetime | None) -> list[PullRecord]:
        path = self._fixture_path or _FIXTURE_PATH
        if not path.is_file():
            raise CalendarConfigError(f"Calendar fixture not found: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        events = data.get("events") if isinstance(data, dict) else data
        if not isinstance(events, list):
            raise CalendarConfigError("Fixture must be {events:[…]} or a list")
        return records_from_events(events, since=since)

    def _pull_ics(self, since: datetime | None) -> list[PullRecord]:
        if self._ics_path is not None:
            if not self._ics_path.is_file():
                raise CalendarConfigError(f"ICS file not found: {self._ics_path}")
            text = self._ics_path.read_text(encoding="utf-8", errors="replace")
        else:
            assert self._ics_url
            with urlopen(self._ics_url, timeout=self._timeout) as resp:
                data = resp.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024:
                    raise CalendarConfigError("ICS size limit exceeded")
                text = data.decode("utf-8")
        events = _parse_ics_vevents(text, default_timezone=self._default_timezone)
        return records_from_events(events, since=since)


def default_fixture_path() -> Path:
    return _FIXTURE_PATH


# Retain the original private spelling for existing offline callers.
_records_from_events = records_from_events
