"""Session CRUD + Google Calendar sync tests (CONTRACT §4.2 / §4.3).

The calendar service is always stubbed at the router's delegation points
(``app.routers.sessions.create_event`` / ``…update_event`` / ``…delete_event``), so
these tests assert *when* sync happens and how failures map to ``502``/``503``
without any network access.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app.models import Session as SessionORM
from app.services.google_calendar import CalendarSyncError, IntegrationNotConfigured

MANILA = timezone(timedelta(hours=8))
START = datetime(2024, 11, 12, 19, 0, tzinfo=MANILA)
END = datetime(2024, 11, 12, 21, 0, tzinfo=MANILA)


def create_body(**overrides) -> dict:
    body = {
        "title": "Tuesday Night Pickleball",
        "venue": "Paseo Verde Courts",
        "court_label": "Court 3",
        "start_at": START.isoformat(),
        "end_at": END.isoformat(),
        "attendee_emails": ["lina@example.com"],
    }
    body.update(overrides)
    return body


class CalendarSpy:
    """Records calendar calls and lets a test inject failures."""

    def __init__(self) -> None:
        self.created: list[dict] = []
        self.updated: list[dict] = []
        self.deleted: list[dict] = []
        self.create_error: Exception | None = None
        self.update_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.event_id = "google-event-123"

    @staticmethod
    def _snapshot(row) -> dict:
        # ``getattr`` defaults keep this spy usable with the sparse
        # ``google_event_id``-only snapshot the orphan cleanup passes in.
        return {
            "id": getattr(row, "id", None),
            "title": getattr(row, "title", None),
            "venue": getattr(row, "venue", None),
            "court_label": getattr(row, "court_label", None),
            "start_at": getattr(row, "start_at", None),
            "end_at": getattr(row, "end_at", None),
            "attendee_emails": list(getattr(row, "attendee_emails", None) or ()),
            "google_event_id": getattr(row, "google_event_id", None),
            "status": getattr(row, "status", None),
        }

    async def create_event(self, row) -> str:
        self.created.append(self._snapshot(row))
        if self.create_error is not None:
            raise self.create_error
        return self.event_id

    async def update_event(self, row) -> None:
        self.updated.append(self._snapshot(row))
        if self.update_error is not None:
            raise self.update_error

    async def delete_event(self, row) -> None:
        self.deleted.append(self._snapshot(row))
        if self.delete_error is not None:
            raise self.delete_error


@pytest.fixture
def calendar(monkeypatch: pytest.MonkeyPatch) -> CalendarSpy:
    spy = CalendarSpy()
    monkeypatch.setattr("app.routers.sessions.create_event", spy.create_event)
    monkeypatch.setattr("app.routers.sessions.update_event", spy.update_event)
    monkeypatch.setattr("app.routers.sessions.delete_event", spy.delete_event)
    return spy


async def _rows(session_factory) -> list[SessionORM]:
    async with session_factory() as session:
        return list(await session.scalars(select(SessionORM)))


# ---------------------------------------------------------------------------
# POST /api/sessions
# ---------------------------------------------------------------------------


async def test_create_session_persists_and_syncs(
    auth_client: httpx.AsyncClient, player_factory, calendar: CalendarSpy
) -> None:
    await player_factory(display_name="Lina Reyes", email="lina@example.com")

    response = await auth_client.post("/api/sessions", json=create_body())

    assert response.status_code == 201
    payload = response.json()
    assert payload["title"] == "Tuesday Night Pickleball"
    assert payload["venue"] == "Paseo Verde Courts"
    assert payload["court_label"] == "Court 3"
    assert payload["status"] == "confirmed"
    assert payload["google_event_id"] == "google-event-123"
    assert payload["attendee_emails"] == ["lina@example.com"]
    # tz-aware ISO 8601, rendered in the configured timezone
    assert payload["start_at"].endswith("+08:00")
    assert payload["start_at"].startswith("2024-11-12T19:00:00")
    # attendees resolved from the roster by email
    assert [player["display_name"] for player in payload["attendees"]] == ["Lina Reyes"]

    # the calendar service saw the row with its stored UTC instants
    assert len(calendar.created) == 1
    created = calendar.created[0]
    assert created["start_at"] == START
    assert created["attendee_emails"] == ["lina@example.com"]


async def test_create_session_with_unknown_attendee_email_returns_empty_attendees(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    response = await auth_client.post(
        "/api/sessions", json=create_body(attendee_emails=["stranger@example.com"])
    )

    assert response.status_code == 201
    assert response.json()["attendees"] == []
    assert response.json()["attendee_emails"] == ["stranger@example.com"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"start_at": datetime(2024, 11, 12, 19, 0).isoformat()},  # naive start
        {"end_at": datetime(2024, 11, 12, 21, 0).isoformat()},  # naive end
        {"end_at": START.isoformat()},  # end == start
        {"end_at": datetime(2024, 11, 12, 18, 0, tzinfo=MANILA).isoformat()},  # inverted
        {"title": ""},  # empty title
        {"attendee_emails": ["not-an-email"]},
    ],
)
async def test_create_session_rejects_invalid_payloads(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy, overrides: dict
) -> None:
    response = await auth_client.post("/api/sessions", json=create_body(**overrides))

    assert response.status_code == 422
    assert calendar.created == []


async def test_create_session_calendar_not_configured_is_503_and_rolls_back(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy, session_factory
) -> None:
    calendar.create_error = IntegrationNotConfigured("missing credentials")

    response = await auth_client.post("/api/sessions", json=create_body())

    assert response.status_code == 503
    assert "GOOGLE_CALENDAR_REFRESH_TOKEN" in response.json()["detail"]
    assert await _rows(session_factory) == []


async def test_create_session_calendar_failure_is_502_and_rolls_back(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy, session_factory
) -> None:
    calendar.create_error = CalendarSyncError("Google said no")

    response = await auth_client.post("/api/sessions", json=create_body())

    assert response.status_code == 502
    assert "Google said no" in response.json()["detail"]
    assert await _rows(session_factory) == []


async def test_create_session_requires_auth(client: httpx.AsyncClient, calendar: CalendarSpy) -> None:
    response = await client.post("/api/sessions", json=create_body())

    assert response.status_code == 401
    assert calendar.created == []


# ---------------------------------------------------------------------------
# GET /api/sessions
# ---------------------------------------------------------------------------


async def test_list_sessions_is_newest_start_first(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    await auth_client.post("/api/sessions", json=create_body(start_at=START.isoformat(), end_at=END.isoformat()))
    later = START + timedelta(days=2)
    await auth_client.post(
        "/api/sessions",
        json=create_body(
            title="Later session",
            start_at=later.isoformat(),
            end_at=(later + timedelta(hours=2)).isoformat(),
        ),
    )

    response = await auth_client.get("/api/sessions")

    assert response.status_code == 200
    sessions = response.json()["sessions"]
    assert [row["title"] for row in sessions] == ["Later session", "Tuesday Night Pickleball"]
    assert all(row["start_at"].endswith("+08:00") for row in sessions)


# ---------------------------------------------------------------------------
# PATCH /api/sessions/{id}
# ---------------------------------------------------------------------------


async def _create_session(auth_client: httpx.AsyncClient, **overrides) -> dict:
    response = await auth_client.post("/api/sessions", json=create_body(**overrides))
    assert response.status_code == 201, response.text
    return response.json()


async def test_patch_session_updates_fields_and_patches_event(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    created = await _create_session(auth_client)

    response = await auth_client.patch(
        f"/api/sessions/{created['id']}",
        json={"title": "Renamed", "venue": "New Venue", "attendee_emails": ["mark@example.com"]},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["title"] == "Renamed"
    assert payload["venue"] == "New Venue"
    assert payload["attendee_emails"] == ["mark@example.com"]
    assert payload["google_event_id"] == "google-event-123"
    assert len(calendar.updated) == 1
    assert calendar.updated[0]["title"] == "Renamed"


async def test_patch_session_times_are_patched_to_calendar(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    created = await _create_session(auth_client)
    new_start = START + timedelta(hours=3)

    response = await auth_client.patch(
        f"/api/sessions/{created['id']}",
        json={"start_at": new_start.isoformat(), "end_at": (new_start + timedelta(hours=2)).isoformat()},
    )

    assert response.status_code == 200
    assert calendar.updated[0]["start_at"] == new_start


async def test_patch_session_inverted_range_against_stored_row_is_422(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    created = await _create_session(auth_client)

    # only one end supplied: the router compares it with the stored counterpart
    response = await auth_client.patch(
        f"/api/sessions/{created['id']}",
        json={"end_at": (START - timedelta(hours=1)).isoformat()},
    )

    assert response.status_code == 422
    assert calendar.updated == []


async def test_patch_session_to_cancelled_deletes_event(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    created = await _create_session(auth_client)

    response = await auth_client.patch(f"/api/sessions/{created['id']}", json={"status": "cancelled"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "cancelled"
    assert payload["google_event_id"] is None
    assert len(calendar.deleted) == 1
    assert calendar.deleted[0]["google_event_id"] == "google-event-123"
    assert calendar.updated == []


async def test_patch_cancelled_calendar_failure_is_502(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    created = await _create_session(auth_client)
    calendar.delete_error = CalendarSyncError("cannot delete")

    response = await auth_client.patch(f"/api/sessions/{created['id']}", json={"status": "cancelled"})

    assert response.status_code == 502


async def test_patch_unsynced_session_does_not_call_calendar(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy, session_factory
) -> None:
    # Insert a row directly: no google_event_id, as if sync was never attempted.
    async with session_factory() as session:
        row = SessionORM(
            title="Offline session",
            venue="",
            court_label="",
            start_at=START.astimezone(timezone.utc),
            end_at=END.astimezone(timezone.utc),
            attendee_emails=[],
            status="confirmed",
        )
        session.add(row)
        await session.commit()
        session_id = row.id

    response = await auth_client.patch(f"/api/sessions/{session_id}", json={"title": "Renamed"})

    assert response.status_code == 200
    assert calendar.updated == []


async def test_patch_unknown_session_404(auth_client: httpx.AsyncClient, calendar: CalendarSpy) -> None:
    response = await auth_client.patch(f"/api/sessions/{uuid.uuid4()}", json={"title": "x"})

    assert response.status_code == 404


async def test_patch_malformed_id_404(auth_client: httpx.AsyncClient, calendar: CalendarSpy) -> None:
    response = await auth_client.patch("/api/sessions/not-a-uuid", json={"title": "x"})

    assert response.status_code == 404


async def test_patch_unknown_status_422(auth_client: httpx.AsyncClient, calendar: CalendarSpy) -> None:
    created = await _create_session(auth_client)

    response = await auth_client.patch(f"/api/sessions/{created['id']}", json={"status": "deleted"})

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# DELETE /api/sessions/{id}
# ---------------------------------------------------------------------------


async def test_delete_session_marks_cancelled_and_deletes_event(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy, session_factory
) -> None:
    created = await _create_session(auth_client)

    response = await auth_client.delete(f"/api/sessions/{created['id']}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "cancelled"
    assert payload["google_event_id"] is None
    assert len(calendar.deleted) == 1

    rows = await _rows(session_factory)
    assert len(rows) == 1  # soft-cancel: the row is kept for history
    assert rows[0].status == "cancelled"


async def test_delete_session_twice_is_idempotent(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    created = await _create_session(auth_client)
    await auth_client.delete(f"/api/sessions/{created['id']}")

    second = await auth_client.delete(f"/api/sessions/{created['id']}")

    assert second.status_code == 200
    assert second.json()["status"] == "cancelled"
    # already-cancelled rows have no event id left, so no second Calendar call
    assert len(calendar.deleted) == 1


async def test_delete_session_calendar_failure_is_502(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy, session_factory
) -> None:
    created = await _create_session(auth_client)
    calendar.delete_error = CalendarSyncError("google down")

    response = await auth_client.delete(f"/api/sessions/{created['id']}")

    assert response.status_code == 502
    rows = await _rows(session_factory)
    assert rows and rows[0].status == "confirmed"  # transaction rolled back


async def test_delete_unknown_session_404(auth_client: httpx.AsyncClient, calendar: CalendarSpy) -> None:
    response = await auth_client.delete(f"/api/sessions/{uuid.uuid4()}")

    assert response.status_code == 404


async def test_list_sessions_shows_cancelled_status(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    created = await _create_session(auth_client)
    await auth_client.delete(f"/api/sessions/{created['id']}")

    response = await auth_client.get("/api/sessions")

    sessions = response.json()["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["status"] == "cancelled"


async def test_list_sessions_requires_auth(client: httpx.AsyncClient, calendar: CalendarSpy) -> None:
    assert (await client.get("/api/sessions")).status_code == 401


# ---------------------------------------------------------------------------
# CONTRACT §5: no orphaned Google event when the DB write fails after an insert
# ---------------------------------------------------------------------------


def _failing_commit_app(app, session_factory) -> None:
    """Override ``get_session`` with a session whose ``commit()`` always fails.

    The handler's own commit is the first thing to fail, which is exactly the
    "DB write failed after a successful Calendar insert" case from CONTRACT §5.
    """

    from app.db import get_session

    async def _override():
        session = session_factory()

        async def failing_commit():
            raise RuntimeError("database write failed")

        session.commit = failing_commit  # type: ignore[method-assign]
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    app.dependency_overrides[get_session] = _override


async def test_failed_commit_deletes_the_orphaned_calendar_event(
    app, client, session_factory, calendar: CalendarSpy
) -> None:
    from tests.conftest import set_session_cookie

    set_session_cookie(client)
    _failing_commit_app(app, session_factory)

    response = await client.post("/api/sessions", json=create_body())

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "could not be saved" in detail
    assert "event was removed" in detail
    # the event was created, then deleted with the id we got back
    assert len(calendar.created) == 1
    assert len(calendar.deleted) == 1
    assert calendar.deleted[0]["google_event_id"] == "google-event-123"
    # and the row is gone
    assert await _rows(session_factory) == []


async def test_failed_commit_reports_when_orphan_cleanup_itself_fails(
    app, client, session_factory, calendar: CalendarSpy
) -> None:
    from tests.conftest import set_session_cookie

    set_session_cookie(client)
    _failing_commit_app(app, session_factory)
    calendar.delete_error = CalendarSyncError("cleanup failed")

    response = await client.post("/api/sessions", json=create_body())

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "could not be removed" in detail
    # the original DB error is not masked by the cleanup failure
    assert "server log" in detail
    assert await _rows(session_factory) == []


async def test_create_session_mixed_naive_string_boundary_is_422_not_500(
    auth_client: httpx.AsyncClient, calendar: CalendarSpy
) -> None:
    # The original defect: an aware start plus a naive *string* end used to blow
    # up inside the model validator (TypeError → 500) instead of answering 422.
    response = await auth_client.post(
        "/api/sessions",
        json=create_body(start_at="2024-11-12T19:00:00+08:00", end_at="2024-11-12T21:00:00"),
    )

    assert response.status_code == 422
    assert calendar.created == []


async def test_create_session_naive_string_boundaries_are_422(auth_client: httpx.AsyncClient, calendar: CalendarSpy) -> None:
    response = await auth_client.post(
        "/api/sessions",
        json=create_body(start_at="2024-11-12T19:00:00", end_at="2024-11-12T21:00:00"),
    )

    assert response.status_code == 422
    assert "timezone" in response.json()["detail"].lower()
    assert calendar.created == []
