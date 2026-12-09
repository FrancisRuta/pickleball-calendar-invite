"""Google Calendar sync service.

Normative reference: ``docs/CONTRACT.md`` §5 (``app/services/google_calendar.py``).

Public surface (consumed by ``app/routers/sessions.py`` and by the tests)::

    EVENT_TIMEZONE                      # settings.DEFAULT_TIMEZONE (resolved lazily)
    async def create_event(session) -> str
    async def update_event(session) -> None
    async def delete_event(session) -> None
    async def sync_health() -> dict
    class IntegrationNotConfigured(Exception)   # router maps -> 503
    class CalendarSyncError(Exception)          # router maps -> 502

Design rules honoured here:

* Credentials are built **lazily**, on first use, from ``GOOGLE_OAUTH_CLIENT_ID`` /
  ``GOOGLE_OAUTH_CLIENT_SECRET`` / ``GOOGLE_CALENDAR_REFRESH_TOKEN`` — never at import.
  The token refresh happens inside the worker thread (:func:`_build_service`), so no
  network or blocking work ever touches the event loop.
* Every Calendar call passes ``sendUpdates="all"`` so Google emails the attendees.
* Every blocking Google client call runs inside :func:`asyncio.to_thread`.
* :func:`_build_service` is the **single** patchable factory. Tests monkeypatch this
  module's ``create_event`` / ``update_event`` / ``delete_event``, or ``_build_service``
  itself, to keep the suite network-free.
* No raw ``googleapiclient.errors.HttpError`` / ``google.auth`` exception ever escapes:
  they are translated to :class:`CalendarSyncError` (→502). Missing configuration raises
  :class:`IntegrationNotConfigured` (→503).

The ``session`` argument is duck-typed (an ORM ``Session`` row, or any object with the
same attributes): ``title``, ``venue``, ``court_label``, ``start_at``, ``end_at``,
``attendee_emails``, ``google_event_id``. Keeping the ORM import out of this module
means it can be exercised without booting the database.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Final

from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from ..config import Settings, get_settings

__all__ = [
    "CalendarSyncError",
    "EVENT_TIMEZONE",
    "GOOGLE_CALENDAR_SCOPES",
    "IntegrationNotConfigured",
    "build_event_body",
    "create_event",
    "delete_event",
    "sync_health",
    "update_event",
]

logger = logging.getLogger(__name__)

#: Scope the stored refresh token must have been granted.
GOOGLE_CALENDAR_SCOPES: Final[tuple[str, ...]] = (
    "https://www.googleapis.com/auth/calendar.events",
)

#: OAuth token endpoint used to refresh the long-lived refresh token.
GOOGLE_TOKEN_URI: Final[str] = "https://oauth2.googleapis.com/token"

#: ``sendUpdates`` must be ``"all"`` on every mutation so attendees are emailed.
SEND_UPDATES: Final[str] = "all"

#: Statuses Google returns when the event is already gone.
_GONE_STATUSES: Final[frozenset[int]] = frozenset({404, 410})

#: Marker prefixed to every event description.
_DESCRIPTION_PREFIX: Final[str] = "Pickleball session created by Pickleball Sync."


# --------------------------------------------------------------------------- #
# Exceptions (routers map them to 503 / 502)
# --------------------------------------------------------------------------- #


class IntegrationNotConfigured(RuntimeError):
    """A required Google Calendar credential is missing (routers map to ``503``)."""

    def __init__(self, detail: str | None = None) -> None:
        self.detail = detail or (
            "Google Calendar is not configured. Set GOOGLE_OAUTH_CLIENT_ID, "
            "GOOGLE_OAUTH_CLIENT_SECRET and GOOGLE_CALENDAR_REFRESH_TOKEN."
        )
        super().__init__(self.detail)


class CalendarSyncError(RuntimeError):
    """A Google Calendar call failed (routers map to ``502``)."""

    def __init__(self, detail: str | None = None, *, status_code: int | None = None) -> None:
        self.detail = detail or "Google Calendar sync failed."
        self.status_code = status_code
        super().__init__(self.detail)


# --------------------------------------------------------------------------- #
# Settings / timezone helpers
# --------------------------------------------------------------------------- #


def _settings() -> Settings:
    """Current settings (indirection so tests can patch ``get_settings``)."""

    return get_settings()


def _event_timezone() -> str:
    """Event timezone, read at call time so config changes are reflected."""

    return _settings().DEFAULT_TIMEZONE or "UTC"


#: Contract names this constant; :func:`_event_timezone` re-reads settings per call so
#: a patched ``get_settings()`` is honoured (normally both values are identical).
EVENT_TIMEZONE: str = _event_timezone()


def _zone(zone_name: str) -> Any:
    """Return a ``tzinfo`` for ``zone_name``, falling back to UTC when unknown."""

    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(zone_name)
    except Exception:  # pragma: no cover - only for a broken tz database
        logger.warning("unknown timezone %r, falling back to UTC", zone_name)
        return timezone.utc


def _iso(dt: datetime, zone_name: str) -> str:
    """Render ``dt`` as ISO 8601 in ``zone_name``.

    Naive datetimes are interpreted **in** ``zone_name`` (never silently treated as
    UTC), matching how the schemas store tz-aware values.
    """

    tzinfo = _zone(zone_name)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tzinfo)
    return dt.astimezone(tzinfo).isoformat()


def _missing_credentials(settings: Settings) -> list[str]:
    """Names of the credential settings that are empty."""

    return [
        name
        for name, value in (
            ("GOOGLE_OAUTH_CLIENT_ID", settings.GOOGLE_OAUTH_CLIENT_ID),
            ("GOOGLE_OAUTH_CLIENT_SECRET", settings.GOOGLE_OAUTH_CLIENT_SECRET),
            ("GOOGLE_CALENDAR_REFRESH_TOKEN", settings.GOOGLE_CALENDAR_REFRESH_TOKEN),
        )
        if not (value or "").strip()
    ]


# --------------------------------------------------------------------------- #
# Credentials + service factory (the single patchable seam)
# --------------------------------------------------------------------------- #


def _credentials() -> Credentials:
    """Build (unrefreshed) refresh-token credentials.

    No network here: the actual token refresh happens in :func:`_build_service`,
    inside the worker thread. Missing configuration raises
    :class:`IntegrationNotConfigured` (→503), never a traceback.
    """

    settings = _settings()
    missing = _missing_credentials(settings)
    if missing:
        raise IntegrationNotConfigured(
            "Google Calendar is not configured: missing " + ", ".join(missing) + "."
        )

    return Credentials(
        token=None,
        refresh_token=settings.GOOGLE_CALENDAR_REFRESH_TOKEN,
        token_uri=GOOGLE_TOKEN_URI,
        client_id=settings.GOOGLE_OAUTH_CLIENT_ID,
        client_secret=settings.GOOGLE_OAUTH_CLIENT_SECRET,
        scopes=list(GOOGLE_CALENDAR_SCOPES),
    )


def _build_service() -> Any:
    """Build the Calendar v3 client. **The** single patchable factory for tests.

    Synchronous by design (the google client is blocking and the credential refresh
    below performs an HTTP call); every caller wraps this in :func:`asyncio.to_thread`.
    Failures are translated so no raw google exception escapes:

    * missing config → :class:`IntegrationNotConfigured`
    * auth/refresh/transport failure → :class:`CalendarSyncError`
    """

    credentials = _credentials()
    try:
        credentials.refresh(Request())
    except (RefreshError, GoogleAuthError) as exc:
        raise CalendarSyncError(f"Google Calendar authentication failed: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - transport errors, e.g. httplib2/socket
        raise CalendarSyncError(f"Google Calendar authentication failed: {exc}") from exc

    try:
        return build(
            "calendar",
            "v3",
            credentials=credentials,
            cache_discovery=False,
        )
    except Exception as exc:  # noqa: BLE001 - discovery/transport failure
        raise CalendarSyncError(f"Google Calendar client could not be built: {exc}") from exc


async def _service() -> Any:
    """Resolve the client off the event loop."""

    return await asyncio.to_thread(_build_service)


def _calendar_id() -> str:
    return _settings().GOOGLE_CALENDAR_ID or "primary"


# --------------------------------------------------------------------------- #
# Event payload
# --------------------------------------------------------------------------- #


def _clean_emails(raw: Any) -> list[str]:
    """Normalise ``attendee_emails``: strip, drop blanks, de-duplicate case-insensitively."""

    if not raw:
        return []
    seen: set[str] = set()
    emails: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        email = item.strip()
        if not email:
            continue
        key = email.casefold()
        if key in seen:
            continue
        seen.add(key)
        emails.append(email)
    return emails


def _venue_and_court(session: Any) -> tuple[str, str]:
    """``(venue, court_label)`` stripped for convenience."""

    venue = (getattr(session, "venue", "") or "").strip()
    court = (getattr(session, "court_label", "") or "").strip()
    return venue, court


def _location(session: Any) -> str:
    """``"Venue — Court 3"``, joining whichever parts are present (empties omitted)."""

    venue, court = _venue_and_court(session)
    if venue and court:
        return f"{venue} — {court}"
    return venue or court


def _description(session: Any) -> str:
    """``"Pickleball session created by Pickleball Sync."`` plus venue/court context."""

    venue, court = _venue_and_court(session)
    if venue and court:
        return f"{_DESCRIPTION_PREFIX}\n\nVenue: {venue} — {court}"
    if venue:
        return f"{_DESCRIPTION_PREFIX}\n\nVenue: {venue}"
    if court:
        return f"{_DESCRIPTION_PREFIX}\n\nCourt: {court}"
    return _DESCRIPTION_PREFIX


def build_event_body(session: Any) -> dict[str, Any]:
    """Translate a session row into a Google Calendar ``events`` resource body.

    ``summary`` = title, ``location`` = venue (+ court label), ``start``/``end`` as
    ``{"dateTime": dt.isoformat(), "timeZone": EVENT_TIMEZONE}``, ``attendees`` from
    ``attendee_emails`` (blanks/duplicates dropped), ``description`` noting Pickleball
    Sync as the source. ``reminders`` is left at the account default and no
    ``conferenceData`` is set, per CONTRACT §5.

    Exposed (not private) so the router/tests can assert the mapping directly.
    """

    zone_name = _event_timezone()
    start_at = getattr(session, "start_at", None)
    end_at = getattr(session, "end_at", None)
    if not isinstance(start_at, datetime) or not isinstance(end_at, datetime):
        raise CalendarSyncError("Session is missing a valid start_at/end_at.")

    body: dict[str, Any] = {
        "summary": (getattr(session, "title", "") or "Pickleball session").strip(),
        "description": _description(session),
        "start": {"dateTime": _iso(start_at, zone_name), "timeZone": zone_name},
        "end": {"dateTime": _iso(end_at, zone_name), "timeZone": zone_name},
    }

    location = _location(session)
    if location:
        body["location"] = location

    emails = _clean_emails(getattr(session, "attendee_emails", None))
    if emails:
        body["attendees"] = [{"email": email} for email in emails]

    return body


# --------------------------------------------------------------------------- #
# Error translation
# --------------------------------------------------------------------------- #


def _http_status(exc: HttpError) -> int | None:
    """Best-effort status code from a ``googleapiclient`` :class:`HttpError`."""

    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    if isinstance(status, int):
        return status
    try:
        return int(status)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _reason(exc: Any) -> str:
    """Short human-readable reason for logs and 502 details."""

    content = getattr(exc, "content", b"") or b""
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    text = str(content).strip()
    if len(text) > 300:
        text = text[:300] + "…"
    return text or str(exc)


def _wrap(action: str, exc: Exception) -> CalendarSyncError:
    """Translate any Google client failure into a :class:`CalendarSyncError`."""

    if isinstance(exc, HttpError):
        status = _http_status(exc)
        return CalendarSyncError(
            f"Google Calendar {action} failed ({status}): {_reason(exc)}",
            status_code=status,
        )
    if isinstance(exc, (RefreshError, GoogleAuthError)):
        return CalendarSyncError(f"Google Calendar authentication failed: {exc}")
    return CalendarSyncError(f"Google Calendar {action} failed: {exc}")


def _event_id_from(result: Any) -> str:
    """Extract ``id`` from an ``events.insert`` response."""

    event_id = ""
    if isinstance(result, dict):
        event_id = (result.get("id") or "").strip()
    if not event_id:
        raise CalendarSyncError("Google Calendar did not return an event id.")
    return event_id


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


async def create_event(session: Any) -> str:
    """Insert a Calendar event for ``session`` and return its ``google_event_id``.

    Raises :class:`IntegrationNotConfigured` when credentials are missing and
    :class:`CalendarSyncError` when Google rejects the request. The caller persists the
    returned id; if that DB write fails it should best-effort :func:`delete_event` to
    avoid an orphaned event.
    """

    body = build_event_body(session)

    def _insert(service: Any) -> Any:
        return (
            service.events()
            .insert(
                calendarId=_calendar_id(),
                body=body,
                sendUpdates=SEND_UPDATES,
            )
            .execute()
        )

    try:
        service = await _service()
        result = await asyncio.to_thread(_insert, service)
    except IntegrationNotConfigured:
        # Missing credentials must stay a 503, never be re-wrapped as a sync error.
        raise
    except Exception as exc:  # noqa: BLE001 - translated to a typed sync error
        raise _wrap("event creation", exc) from exc

    event_id = _event_id_from(result)
    logger.info("created Google Calendar event %s for session %s", event_id, getattr(session, "id", "?"))
    return event_id


async def update_event(session: Any) -> None:
    """Patch the Calendar event already linked to ``session``.

    A missing ``google_event_id`` is an error (→502): this function never silently
    creates a replacement event. A ``404``/``410`` from Google is **not** swallowed —
    the event no longer exists and the router must decide — it surfaces as
    ``CalendarSyncError("event no longer exists in Google Calendar …")``.
    """

    event_id = (getattr(session, "google_event_id", None) or "").strip()
    if not event_id:
        raise CalendarSyncError(
            "Cannot update Google Calendar: this session has no google_event_id yet."
        )

    body = build_event_body(session)

    def _patch(service: Any) -> Any:
        return (
            service.events()
            .patch(
                calendarId=_calendar_id(),
                eventId=event_id,
                body=body,
                sendUpdates=SEND_UPDATES,
            )
            .execute()
        )

    try:
        service = await _service()
        await asyncio.to_thread(_patch, service)
    except IntegrationNotConfigured:
        # Missing credentials must stay a 503, never be re-wrapped as a sync error.
        raise
    except HttpError as exc:
        status = _http_status(exc)
        if status in _GONE_STATUSES:
            raise CalendarSyncError(
                "event no longer exists in Google Calendar "
                f"(status {status}, id {event_id}); recreate it by clearing google_event_id",
                status_code=status,
            ) from exc
        raise _wrap("event update", exc) from exc
    except Exception as exc:  # noqa: BLE001 - translated to a typed sync error
        raise _wrap("event update", exc) from exc

    logger.info("patched Google Calendar event %s", event_id)


async def delete_event(session: Any) -> None:
    """Cancel the Calendar event linked to ``session``.

    This is the **only** operation that tolerates ``404``/``410`` (the event is already
    gone, which is what the caller wanted). A session that was never synced is a no-op.
    Any other Calendar failure raises :class:`CalendarSyncError`.
    """

    event_id = (getattr(session, "google_event_id", None) or "").strip()
    if not event_id:
        logger.info(
            "session %s has no google_event_id; nothing to delete", getattr(session, "id", "?")
        )
        return

    def _delete(service: Any) -> Any:
        return (
            service.events()
            .delete(
                calendarId=_calendar_id(),
                eventId=event_id,
                sendUpdates=SEND_UPDATES,
            )
            .execute()
        )

    try:
        service = await _service()
        await asyncio.to_thread(_delete, service)
    except IntegrationNotConfigured:
        # Missing credentials must stay a 503, never be re-wrapped as a sync error.
        raise
    except HttpError as exc:
        status = _http_status(exc)
        if status in _GONE_STATUSES:
            logger.info("Google Calendar event %s already gone (%s); treated as deleted", event_id, status)
            return
        raise _wrap("event deletion", exc) from exc
    except Exception as exc:  # noqa: BLE001 - translated to a typed sync error
        raise _wrap("event deletion", exc) from exc

    logger.info("deleted Google Calendar event %s", event_id)


async def sync_health() -> dict[str, Any]:
    """Report whether Calendar sync is configured, without any network call.

    Returns ``{"configured": bool, "detail": str}`` (CONTRACT §5). ``configured`` is
    True only when client id, client secret and refresh token are all non-empty.
    """

    settings = _settings()
    missing = _missing_credentials(settings)
    if missing:
        return {
            "configured": False,
            "detail": "Missing credentials: " + ", ".join(missing) + ".",
        }
    return {
        "configured": True,
        "detail": f"Google Calendar sync ready for {_calendar_id()} ({_event_timezone()}).",
    }
