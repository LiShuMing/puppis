"""Calendar HTTP contracts and atomic source cursors with synthetic accounts."""

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest

from connectors.base import PullRecord
from connectors.calendar.adapter import (
    CalendarConfigError,
    CalendarConnector,
    _parse_ics_vevents,
    _records_from_events,
)
from connectors.calendar.google import (
    CalendarAPIConfigError,
    GoogleCalendarClient,
    SyncTokenExpiredError,
)
from connectors.pagination import IncompletePullError
from lake.archive import export_archive, restore_archive
from lake.ingest import IngestError, ingest_pull_records
from lake.query import get, retrieve
from lake.raw_store import LocalRawStore
from lake.sources import list_sources, source_cursor


def test_google_get_pages_and_existing_oauth_refresh(tmp_path):
    credentials = tmp_path / "oauth.json"
    credentials.write_text(
        json.dumps(
            {
                "type": "authorized_user",
                "client_id": "id",
                "client_secret": "private",
                "refresh_token": "refresh",
            }
        )
    )
    original = credentials.read_bytes()
    calls = []

    def handler(request):
        calls.append((request.method, request.url.host, request.url.path))
        if request.method == "POST":
            assert request.url.host == "oauth2.googleapis.com"
            return httpx.Response(200, json={"access_token": "new-token"})
        assert (
            request.method == "GET"
            and request.headers["Authorization"] == "Bearer new-token"
        )
        assert request.url.params["showDeleted"] == "true"
        assert request.url.params["syncToken"] == "old"
        assert "updatedMin" not in request.url.params
        if request.url.params.get("pageToken") is None:
            return httpx.Response(
                200,
                json={
                    "items": [{"id": "a", "summary": "Event"}],
                    "nextPageToken": "next",
                },
            )
        assert request.url.params["pageToken"] == "next"
        return httpx.Response(
            200,
            json={
                "items": [{"id": "b", "status": "cancelled"}],
                "nextSyncToken": "new",
            },
        )

    result = GoogleCalendarClient(
        "my/calendar@example.test",
        credentials_path=credentials,
        transport=httpx.MockTransport(handler),
    ).pull(cursor={"calendar_id": "my/calendar@example.test", "sync_token": "old"})
    assert [e["id"] for e in result.events] == ["a", "b"]
    assert result.cursor["sync_token"] == "new"
    assert len(calls) == 3 and credentials.read_bytes() == original


@pytest.mark.parametrize("mode", ["expired", "repeated", "missing_final", "http_error"])
def test_google_incomplete_or_expired_does_not_return_cursor(mode):
    def handler(request):
        if mode == "expired":
            return httpx.Response(410)
        if mode == "http_error":
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "items": [],
                **({"nextPageToken": "loop"} if mode == "repeated" else {}),
            },
        )

    error = (
        SyncTokenExpiredError
        if mode == "expired"
        else httpx.HTTPStatusError
        if mode == "http_error"
        else IncompletePullError
    )
    client = GoogleCalendarClient(
        "selected", token="synthetic", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(error):
        client.pull()


def test_google_cursor_scope_and_since_are_exclusive():
    client = GoogleCalendarClient("selected", token="synthetic")
    with pytest.raises(CalendarAPIConfigError, match="another"):
        client.pull(cursor={"calendar_id": "other", "sync_token": "token"})
    with pytest.raises(CalendarAPIConfigError, match="not both"):
        client.pull(
            cursor={"calendar_id": "selected", "sync_token": "token"},
            since=datetime.now(UTC),
        )


def test_ics_timezone_floating_all_day_and_cancelled(tmp_path):
    text = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:one
DTSTART;TZID=Asia/Shanghai:20261031T100000
DTEND;TZID=Asia/Shanghai:20261031T110000
DTSTAMP:20261030T030000Z
SUMMARY:时区测试
END:VEVENT
BEGIN:VEVENT
UID:two
DTSTART:20261031T100000
DTEND:20261031T120000
STATUS:CANCELLED
END:VEVENT
BEGIN:VEVENT
UID:three
DTSTART;VALUE=DATE:20261031
DTEND;VALUE=DATE:20261101
END:VEVENT
END:VCALENDAR
"""
    path = tmp_path / "calendar.ics"
    path.write_text(text)
    rows = CalendarConnector(ics_path=path, default_timezone="Asia/Tokyo").pull()
    assert rows[0].valid_from == "2026-10-31T10:00:00+08:00"
    assert rows[0].captured_at == "2026-10-30T03:00:00+00:00"
    assert rows[1].valid_from == "2026-10-31T10:00:00+09:00" and rows[1].deleted
    assert rows[2].valid_from == "2026-10-31" and rows[2].valid_to == "2026-11-01"
    with pytest.raises(CalendarConfigError, match="recurrence"):
        _parse_ics_vevents(text.replace("UID:one", "UID:one\nRRULE:FREQ=DAILY"))


def test_calendar_api_ids_isolate_calendar_and_preserve_case():
    event = {
        "id": "CaseSensitive",
        "summary": "Event",
        "updated": "2026-10-30T00:00:00Z",
    }
    rows = _records_from_events(
        [
            {**event, "_calendar_id": "one"},
            {**event, "_calendar_id": "two"},
            {**event, "id": "casesensitive", "_calendar_id": "one"},
        ],
        since=None,
    )
    assert len({row.item_id for row in rows}) == 3


def test_cursor_and_explicit_delete_commit_atomically_and_restore(tmp_path):
    db = tmp_path / "lake.db"
    store = LocalRawStore(tmp_path / "raw")
    rec = PullRecord(
        item_id="evt",
        connector_id="google_calendar",
        kind="event",
        title="Event",
        url=None,
        captured_at="2026-10-30T00:00:00Z",
        text="event evidence",
        raw={"v": 1},
    )
    kwargs = {
        "source_id": "calendar-one",
        "connector_id": "google_calendar",
        "db_path": db,
        "raw_store": store,
    }
    ingest_pull_records([rec], cursor={"sync_token": "one"}, **kwargs)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER fail_delete BEFORE UPDATE ON items WHEN new.tombstone=1 BEGIN SELECT RAISE(ABORT, 'synthetic'); END"
        )
    with pytest.raises(IngestError):
        ingest_pull_records(
            [replace(rec, deleted=True, raw={"status": "cancelled"})],
            cursor={"sync_token": "two"},
            **kwargs,
        )
    assert source_cursor(db, "calendar-one", "google_calendar") == {"sync_token": "one"}
    assert get("evt", db_path=db)["text"]
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TRIGGER fail_delete")
    ingest_pull_records(
        [replace(rec, deleted=True, raw={"status": "cancelled"})],
        cursor={"sync_token": "two"},
        **kwargs,
    )
    assert get("evt", db_path=db)["error"] == "tombstoned"
    assert not retrieve("event", db_path=db)["items"]
    state = list_sources(db)
    assert state["connectors"][0]["deleted_items"] == 1
    assert "sync_token" not in json.dumps(state)
    ingest_pull_records([], cursor={"sync_token": "three"}, **kwargs)
    assert source_cursor(db, "calendar-one", "google_calendar") == {
        "sync_token": "three"
    }
    export_archive(db, store, tmp_path / "archive")
    result = restore_archive(tmp_path / "archive", tmp_path / "restored")
    assert get("evt", db_path=result["db"])["error"] == "tombstoned"


def test_item_source_collision_is_rejected(tmp_path):
    rec = PullRecord(
        item_id="same",
        connector_id="google_calendar",
        kind="event",
        title="Event",
        url=None,
        captured_at="2026-10-30T00:00:00Z",
        text="event",
        raw={},
    )
    kwargs = {
        "db_path": tmp_path / "lake.db",
        "raw_store": LocalRawStore(tmp_path / "raw"),
    }
    ingest_pull_records([rec], source_id="one", **kwargs)
    with pytest.raises(IngestError):
        ingest_pull_records([rec], source_id="two", **kwargs)
    assert len(list_sources(kwargs["db_path"])["connectors"]) == 1
