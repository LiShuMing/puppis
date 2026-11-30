"""Read-only Google Calendar transport using existing OAuth credentials.

No interactive consent, credential-file writes, or event mutation API is exposed.
A completed pagination sequence is required before returning a new sync token.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from connectors.pagination import IncompletePullError, RequestBudget, next_cursor

_API = "https://www.googleapis.com/calendar/v3"
_TOKEN_URL = "https://oauth2.googleapis.com/token"


class CalendarAPIConfigError(RuntimeError):
    """Existing OAuth token or authorized-user credentials are required."""


class SyncTokenExpiredError(RuntimeError):
    """An expired sync token requires an explicit full sync by the operator."""


@dataclass(frozen=True)
class CalendarPageSet:
    """Complete event batch and the cursor valid after that batch is committed."""

    events: list[dict[str, Any]]
    cursor: dict[str, str]


class GoogleCalendarClient:
    """Fetch events via GET; optionally refresh an existing authorized-user token."""

    def __init__(
        self,
        calendar_id: str,
        *,
        token: str | None = None,
        credentials_path: str | Path | None = None,
        timeout: float = 30,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.calendar_id = calendar_id
        self.token = token
        self.credentials_path = (
            Path(credentials_path).expanduser() if credentials_path else None
        )
        self.timeout = timeout
        self.transport = transport

    def _access_token(self, client: httpx.Client) -> str:
        if self.token:
            return self.token
        if self.credentials_path is None:
            raise CalendarAPIConfigError(
                "Google Calendar token or authorized_user JSON required"
            )
        with self.credentials_path.open("rb") as handle:
            data = handle.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise CalendarAPIConfigError("OAuth credential file is too large")
        credentials = json.loads(data)
        if not isinstance(credentials, dict):
            raise CalendarAPIConfigError("OAuth credentials must be an object")
        if credentials.get("type") not in (None, "authorized_user"):
            raise CalendarAPIConfigError(
                "only existing authorized_user OAuth credentials are supported"
            )
        token = credentials.get("token") or credentials.get("access_token")
        expiry = credentials.get("expiry")
        # Unknown token expiry is not assumed valid when a refresh is available.
        expiry_stamp = datetime.fromisoformat(expiry) if expiry else None
        if expiry_stamp is not None and expiry_stamp.tzinfo is None:
            expiry_stamp = expiry_stamp.replace(tzinfo=UTC)
        fresh = expiry_stamp is not None and expiry_stamp > datetime.now(
            UTC
        ) + timedelta(seconds=60)
        if token and (fresh or not credentials.get("refresh_token")):
            return str(token)
        fields = ("client_id", "client_secret", "refresh_token")
        if not all(
            isinstance(credentials.get(field), str) and credentials[field]
            for field in fields
        ):
            raise CalendarAPIConfigError(
                "authorized_user JSON requires refresh_token, client_id and client_secret"
            )
        response = client.post(
            _TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                **{field: credentials[field] for field in fields},
            },
        )
        response.raise_for_status()
        token = response.json().get("access_token")
        if not isinstance(token, str) or not token:
            raise CalendarAPIConfigError("OAuth refresh returned no access token")
        return token

    def pull(
        self, *, since: datetime | None = None, cursor: dict | None = None
    ) -> CalendarPageSet:
        """Return a complete bounded batch; 410 never silently resets the cursor."""
        if not self.calendar_id:
            raise CalendarAPIConfigError(
                "GOOGLE_CALENDAR_ID must be selected explicitly"
            )
        cursor = cursor or {}
        if cursor and cursor.get("calendar_id") != self.calendar_id:
            raise CalendarAPIConfigError("sync cursor belongs to another calendar")
        if cursor and since is not None:
            raise CalendarAPIConfigError("choose a sync cursor or since, not both")
        params: dict[str, Any] = {
            "maxResults": 2500,
            "showDeleted": "true",
            "singleEvents": "false",
        }
        if cursor:
            if (
                not isinstance(cursor.get("sync_token"), str)
                or not cursor["sync_token"]
            ):
                raise CalendarAPIConfigError("sync cursor has no token")
            params["syncToken"] = cursor["sync_token"]
        elif since is not None:
            stamp = since if since.tzinfo is not None else since.replace(tzinfo=UTC)
            params["updatedMin"] = stamp.astimezone(UTC).isoformat()
        with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
            token = self._access_token(client)
            return self._pages(client, token, params)

    def _pages(
        self, client: httpx.Client, token: str, params: dict[str, Any]
    ) -> CalendarPageSet:
        events: list[dict[str, Any]] = []
        budget = RequestBudget()
        seen: set[str] = set()
        while True:
            budget.consume()
            response = client.get(
                f"{_API}/calendars/{quote(self.calendar_id, safe='')}/events",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
            if response.status_code == 410:
                raise SyncTokenExpiredError(
                    "calendar sync cursor expired; explicitly perform a full sync"
                )
            response.raise_for_status()
            if len(response.content) > 8 * 1024 * 1024:
                raise IncompletePullError("calendar page size limit exceeded")
            data = response.json()
            rows = data.get("items", [])
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) for row in rows
            ):
                raise IncompletePullError("invalid calendar event page")
            events.extend(rows)
            if len(events) > 100_000:
                raise IncompletePullError("calendar event limit exceeded")
            if data.get("nextPageToken") is not None:
                params["pageToken"] = next_cursor(data["nextPageToken"], seen)
                continue
            sync = data.get("nextSyncToken")
            if not isinstance(sync, str) or not sync:
                raise IncompletePullError("calendar final page has no sync token")
            return CalendarPageSet(
                events=events,
                cursor={"calendar_id": self.calendar_id, "sync_token": sync},
            )
