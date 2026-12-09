"""Google Calendar service tests (CONTRACT §5, ``app/services/google_calendar.py``).

The blocking ``googleapiclient`` client is replaced by an in-process fake at the
module's documented seam (``_service`` / ``_build_service``), so these tests assert
the request shape (notably ``sendUpdates="all"``) and the error mapping without any
network access or real credentials.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from googleapiclient.errors import HttpError

from app.models import Session as SessionORM
from app.services import google_calendar
from app.services.google_calendar import (
    CalendarSyncError,
    IntegrationNotConfigured,
    build_event_body,
    create_event,
    delete_event,
    sync_health,
    update_event,
)

MANILA = timezone(timedelta(hours=8))
START = datetime(2024, 11, 12, 19, 0, tzinfo=MANILA)
END = datetime(2024, 11, 12, 21, 0, tzinfo=MANILA)


def make_session(**overrides) -> SessionORM:
    values = {
        "id": uuid.uuid4(),
        "title": "Tuesday Night Pickleball",
        "venue": "Paseo Verde Courts",
        "court_label": "Court 3",
        "start_at": START.astimezone(timezone.utc),
        "end_at": END.astimezone(timezone.utc),
        "attendee_emails": ["lina@example.com", "mark@example.com"],
        "status": "confirmed",
        "google_event_id": "google-event-123",
    }
    values.update(overrides)
    return SessionORM(**values)


class FakeRequest:
    def __init__(self, recorder: "FakeEvents", action: str, kwargs: dict, result=None, error=None) -> None:
        self._recorder = recorder
        self._action = action
        self._kwargs = kwargs
        self._result = result
        self._error = error

    def execute(self):
        self._recorder.calls.append({"action": self._action, **self._kwargs})
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return self._result
        return {}


class FakeEvents:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.insert_result = {"id": "google-event-123"}
        self.error: Exception | None = None

    def insert(self, **kwargs) -> FakeRequest:
        return FakeRequest(self, "insert", kwargs, result=self.insert_result, error=self.error)

    def patch(self, **kwargs) -> FakeRequest:
        return FakeRequest(self, "patch", kwargs, error=self.error)

    def delete(self, **kwargs) -> FakeRequest:
        return FakeRequest(self, "delete", kwargs, error=self.error)


class FakeService:
    def __init__(self) -> None:
        self.events_api = FakeEvents()

    def events(self) -> FakeEvents:
        return self.events_api


@pytest.fixture
def fake_service(monkeypatch: pytest.MonkeyPatch) -> FakeService:
    service = FakeService()

    async def _service():
        return service

    monkeypatch.setattr(google_calendar, "_service", _service)
    return service


@pytest.fixture
def calendar_configured(settings):
    return settings(
        GOOGLE_OAUTH_CLIENT_ID="client-id",
        GOOGLE_OAUTH_CLIENT_SECRET="client-secret",
        GOOGLE_CALENDAR_REFRESH_TOKEN="refresh-token",
        GOOGLE_CALENDAR_ID="primary",
    )


# ---------------------------------------------------------------------------
# build_event_body
# ---------------------------------------------------------------------------


def test_event_body_maps_session_fields() -> None:
    body = build_event_body(make_session())

    assert body["summary"] == "Tuesday Night Pickleball"
    assert body["location"] == "Paseo Verde Courts — Court 3"
    assert body["start"]["timeZone"] == "Asia/Manila"
    assert body["end"]["timeZone"] == "Asia/Manila"
    # 11:00Z is 19:00 in Asia/Manila
    assert body["start"]["dateTime"].startswith("2024-11-12T19:00:00")
    assert body["end"]["dateTime"].startswith("2024-11-12T21:00:00")
    assert body["attendees"] == [{"email": "lina@example.com"}, {"email": "mark@example.com"}]
    assert "Pickleball Sync" in body["description"]


def test_event_body_uses_court_only_when_no_venue() -> None:
    body = build_event_body(make_session(venue="", court_label="Court 3"))

    assert body["location"] == "Court 3"


def test_event_body_omits_empty_location_and_attendees() -> None:
    body = build_event_body(make_session(venue="", court_label="", attendee_emails=[]))

    assert "location" not in body
    assert "attendees" not in body


def test_event_body_dedupes_attendee_emails_case_insensitively() -> None:
    body = build_event_body(
        make_session(attendee_emails=["Lina@example.com", "lina@example.com", " ", "mark@example.com"])
    )

    assert [item["email"] for item in body["attendees"]] == ["Lina@example.com", "mark@example.com"]


def test_event_body_treats_naive_times_as_app_timezone() -> None:
    body = build_event_body(make_session(start_at=datetime(2024, 11, 12, 19, 0), end_at=datetime(2024, 11, 12, 21, 0)))

    assert body["start"]["dateTime"] == "2024-11-12T19:00:00+08:00"


# ---------------------------------------------------------------------------
# create_event
# ---------------------------------------------------------------------------


async def test_create_event_returns_id_and_sends_updates_to_all(
    fake_service: FakeService, calendar_configured
) -> None:
    event_id = await create_event(make_session())

    assert event_id == "google-event-123"
    assert len(fake_service.events_api.calls) == 1
    call = fake_service.events_api.calls[0]
    assert call["action"] == "insert"
    assert call["sendUpdates"] == "all"
    assert call["calendarId"] == "primary"
    assert call["body"]["summary"] == "Tuesday Night Pickleball"


async def test_create_event_uses_configured_calendar_id(
    fake_service: FakeService, settings
) -> None:
    settings(
        GOOGLE_OAUTH_CLIENT_ID="id",
        GOOGLE_OAUTH_CLIENT_SECRET="secret",
        GOOGLE_CALENDAR_REFRESH_TOKEN="token",
        GOOGLE_CALENDAR_ID="team@group.calendar.google.com",
    )

    await create_event(make_session())

    assert fake_service.events_api.calls[0]["calendarId"] == "team@group.calendar.google.com"


async def test_create_event_without_credentials_raises_integration_not_configured() -> None:
    with pytest.raises(IntegrationNotConfigured) as excinfo:
        await create_event(make_session())

    assert "GOOGLE_CALENDAR_REFRESH_TOKEN" in str(excinfo.value)


async def test_create_event_without_event_id_in_response_is_a_sync_error(
    fake_service: FakeService, calendar_configured
) -> None:
    fake_service.events_api.insert_result = {}

    with pytest.raises(CalendarSyncError):
        await create_event(make_session())


async def test_create_event_wraps_google_errors(fake_service: FakeService, calendar_configured) -> None:
    fake_service.events_api.error = HttpError(
        SimpleNamespace(status=500, reason="Server Error"), b'{"error":{"message":"boom"}}'
    )

    with pytest.raises(CalendarSyncError) as excinfo:
        await create_event(make_session())

    assert excinfo.value.status_code == 500
    assert "boom" in str(excinfo.value)


# ---------------------------------------------------------------------------
# update_event
# ---------------------------------------------------------------------------


async def test_update_event_patches_by_event_id_with_send_updates_all(
    fake_service: FakeService, calendar_configured
) -> None:
    await update_event(make_session())

    call = fake_service.events_api.calls[0]
    assert call["action"] == "patch"
    assert call["eventId"] == "google-event-123"
    assert call["sendUpdates"] == "all"
    assert call["body"]["summary"] == "Tuesday Night Pickleball"


async def test_update_event_without_event_id_raises(
    fake_service: FakeService, calendar_configured
) -> None:
    with pytest.raises(CalendarSyncError):
        await update_event(make_session(google_event_id=None))

    assert fake_service.events_api.calls == []


async def test_update_event_wraps_google_error(fake_service: FakeService, calendar_configured) -> None:
    fake_service.events_api.error = HttpError(
        SimpleNamespace(status=403, reason="Forbidden"), b'{"error":{"message":"denied"}}'
    )

    with pytest.raises(CalendarSyncError):
        await update_event(make_session())


# ---------------------------------------------------------------------------
# delete_event
# ---------------------------------------------------------------------------


async def test_delete_event_sends_updates_to_all(fake_service: FakeService, calendar_configured) -> None:
    await delete_event(make_session())

    call = fake_service.events_api.calls[0]
    assert call["action"] == "delete"
    assert call["eventId"] == "google-event-123"
    assert call["sendUpdates"] == "all"


async def test_delete_event_without_event_id_is_a_noop(
    fake_service: FakeService, calendar_configured
) -> None:
    await delete_event(make_session(google_event_id=None))

    assert fake_service.events_api.calls == []


@pytest.mark.parametrize("status", [404, 410])
async def test_delete_event_tolerates_already_gone_events(
    fake_service: FakeService, calendar_configured, status: int
) -> None:
    fake_service.events_api.error = HttpError(
        SimpleNamespace(status=status, reason="Gone"), b'{"error":{"message":"gone"}}'
    )

    await delete_event(make_session())  # must not raise


@pytest.mark.parametrize("status", [500, 403])
async def test_delete_event_wraps_other_errors(
    fake_service: FakeService, calendar_configured, status: int
) -> None:
    fake_service.events_api.error = HttpError(
        SimpleNamespace(status=status, reason="Nope"), b'{"error":{"message":"nope"}}'
    )

    with pytest.raises(CalendarSyncError):
        await delete_event(make_session())


# ---------------------------------------------------------------------------
# sync_health
# ---------------------------------------------------------------------------


async def test_sync_health_reports_unconfigured_without_network() -> None:
    health = await sync_health()

    assert health["configured"] is False
    assert "GOOGLE_OAUTH_CLIENT_ID" in health["detail"]
    assert "GOOGLE_CALENDAR_REFRESH_TOKEN" in health["detail"]


async def test_sync_health_reports_configured(calendar_configured) -> None:
    health = await sync_health()

    assert health["configured"] is True
    assert "primary" in health["detail"]
    assert "Asia/Manila" in health["detail"]


def test_event_timezone_constant_is_the_default_timezone() -> None:
    assert google_calendar.EVENT_TIMEZONE == "Asia/Manila"
