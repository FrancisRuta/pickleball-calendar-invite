"""Session routes: parse chat text, list, create, update and cancel sessions.

Normative reference: ``docs/CONTRACT.md`` §4.2 (``Session`` shape), §4.3 (endpoint
table), §4.4 (``ParseResponse``), §5 (services). Every route is admin-only via
:func:`app.auth.require_admin`.

Responsibilities
----------------
* This router never re-implements matching: mentions go through
  :func:`app.services.alias_resolution.is_skippable`, :func:`resolve_mention` and
  :func:`classify`; parsing goes through :func:`app.services.chat_parser.parse_schedule`.
* Calendar writes happen **inside** the request's transaction (flush → calendar →
  let ``get_session`` commit). A ``502``/``503`` raised by the calendar layer
  therefore rolls the row back, so the DB and Google never disagree silently.
* Datetimes are stored in UTC (SQLite drops the offset but keeps the wall clock, so
  UTC is the only instant-preserving choice) and serialized back in
  ``settings.DEFAULT_TIMEZONE`` so the JSON always carries an offset.

Testability note: ``parse_schedule``, ``create_event``, ``update_event`` and
``delete_event`` are defined below as thin delegating wrappers, so the test suite can
monkeypatch either ``app.routers.sessions.*`` (this module) **or** the owning service
module (``app.services.chat_parser`` / ``app.services.google_calendar``). No network
call is reachable in tests once either name is patched.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Final
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import require_admin
from ..config import get_settings
from ..db import get_session
from ..models import (
    STATUS_CANCELLED,
    STATUS_CONFIRMED,
    Player,
    Session as SessionORM,
    utcnow,
)
from ..schemas import (
    DraftSession,
    MentionMatch,
    ParseRequest,
    ParseResponse,
    SessionCreate,
    SessionListResponse,
    SessionOut,
    SessionUpdate,
)
from ..services import chat_parser, google_calendar
from ..services.alias_resolution import (
    FUZZY_CUTOFF,
    RosterEntry,
    build_roster,
    classify,
    is_skippable,
    resolve_mention,
)
from ..services.google_calendar import CalendarSyncError, IntegrationNotConfigured
from .players import HTTP_422, as_aware, player_out

__all__ = ["router", "session_out"]

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/sessions",
    tags=["sessions"],
    dependencies=[Depends(require_admin)],
)

SessionDep = Annotated[AsyncSession, Depends(get_session)]


# Thin delegating wrappers. They give the test suite *two* valid patch points —
# ``app.routers.sessions.parse_schedule`` (this module) and
# ``app.services.chat_parser.parse_schedule`` / ``app.services.google_calendar.*``
# (the owning modules) — while keeping a single implementation in the services.
async def parse_schedule(*args: Any, **kwargs: Any) -> Any:
    """Delegate to :func:`app.services.chat_parser.parse_schedule`."""

    return await chat_parser.parse_schedule(*args, **kwargs)


async def create_event(session: Any) -> str:
    """Delegate to :func:`app.services.google_calendar.create_event`."""

    return await google_calendar.create_event(session)


async def update_event(session: Any) -> None:
    """Delegate to :func:`app.services.google_calendar.update_event`."""

    await google_calendar.update_event(session)


async def delete_event(session: Any) -> None:
    """Delegate to :func:`app.services.google_calendar.delete_event`."""

    await google_calendar.delete_event(session)


#: Default event length when only a start time is known (CONTRACT §5).
DEFAULT_DURATION: Final[timedelta] = timedelta(hours=2)
_TIME_FIELDS: Final[tuple[str, str]] = ("start_at", "end_at")

_NOT_CONFIGURED_DETAIL: Final[str] = (
    "Google Calendar is not configured. Set GOOGLE_OAUTH_CLIENT_ID, "
    "GOOGLE_OAUTH_CLIENT_SECRET and GOOGLE_CALENDAR_REFRESH_TOKEN in backend/.env."
)


def _calendar_error(exc: Exception, action: str) -> HTTPException:
    """Translate a calendar-layer failure into the CONTRACT §4 status code.

    ``IntegrationNotConfigured`` → ``503`` (missing credentials); any other
    ``CalendarSyncError`` → ``502`` (upstream failure). The exception chain is
    inspected too: a missing integration must always surface as ``503`` even if the
    calendar service wrapped it further down the stack.
    """

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, IntegrationNotConfigured):
            return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_CONFIGURED_DETAIL)
        nxt = current.__cause__ or current.__context__
        current = nxt if isinstance(nxt, BaseException) else None
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=f"Google Calendar {action} failed: {exc}",
    )


# --- datetime helpers --------------------------------------------------------


def _app_timezone() -> ZoneInfo:
    """``settings.DEFAULT_TIMEZONE`` as a ``ZoneInfo`` (UTC when unknown)."""

    name = get_settings().DEFAULT_TIMEZONE or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:  # unknown tz name must not break a response
        logger.warning("Unknown DEFAULT_TIMEZONE %r; falling back to UTC", name)
        return ZoneInfo("UTC")


def _display(value: datetime | None) -> datetime | None:
    """UTC (or naive-UTC) → the app timezone, always tz-aware."""

    if value is None:
        return None
    return as_aware(value).astimezone(_app_timezone())


def _iso(value: datetime | None) -> str | None:
    """ISO 8601 with offset, as the frontend expects."""

    shown = _display(value)
    return shown.isoformat() if shown is not None else None


def _validate_window(start: datetime, end: datetime) -> None:
    """Raise 422 for a naive timestamp or ``end_at <= start_at`` (CONTRACT §4.3)."""

    for name, value in zip(_TIME_FIELDS, (start, end)):
        if value.tzinfo is None or value.utcoffset() is None:
            raise HTTPException(
                status_code=HTTP_422,
                detail=f"{name} must include a timezone offset (e.g. 2024-11-12T19:00:00+08:00).",
            )
    if end <= start:
        raise HTTPException(
            status_code=HTTP_422,
            detail="end_at must be after start_at.",
        )


def _to_utc(value: datetime) -> datetime:
    """Normalize an aware datetime to UTC before storing it."""

    return value.astimezone(timezone.utc)


def _parse_reference(raw: datetime | str | None) -> datetime:
    """Coerce ``reference_iso`` into an aware datetime (422 when unusable).

    :class:`app.schemas.ParseRequest` already validates the value into a
    timezone-aware ``datetime``; this helper keeps the endpoint working for a raw
    string too (e.g. a direct service-style call in tests).
    """

    if isinstance(raw, datetime):
        if raw.tzinfo is None or raw.utcoffset() is None:
            raise HTTPException(
                status_code=HTTP_422,
                detail="reference_iso must include a timezone offset (e.g. 2024-11-12T19:00:00+08:00).",
            )
        return raw

    text = (raw or "").strip()
    if not text:
        raise HTTPException(
            status_code=HTTP_422,
            detail="reference_iso must be an ISO 8601 timestamp.",
        )
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    except ValueError:
        try:  # tolerate "Fri, 15 Nov 2024 19:00:00 +0800" and friends
            from dateutil.parser import isoparse

            parsed = isoparse(text)
        except (ValueError, OverflowError, TypeError):
            parsed = None
    if parsed is None:
        raise HTTPException(
            status_code=HTTP_422,
            detail=f"reference_iso {raw!r} is not a valid ISO 8601 timestamp.",
        )
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise HTTPException(
            status_code=HTTP_422,
            detail="reference_iso must include a timezone offset (e.g. 2024-11-12T19:00:00+08:00).",
        )
    return parsed


# --- serialization helpers ---------------------------------------------------


def session_out(row: SessionORM, players_by_email: dict[str, Player]) -> SessionOut:
    """Serialize a session row into the API ``Session`` shape (CONTRACT §4.2)."""

    attendees: list[Any] = []
    seen: set[str] = set()
    for raw_email in row.attendee_emails or ():
        key = str(raw_email).strip().casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        player = players_by_email.get(key)
        if player is not None:
            attendees.append(player_out(player))

    return SessionOut(
        id=row.id,
        title=row.title,
        venue=row.venue or "",
        court_label=row.court_label or "",
        start_at=_display(row.start_at),
        end_at=_display(row.end_at),
        attendee_emails=[str(email) for email in (row.attendee_emails or ())],
        attendees=attendees,
        status=row.status,
        google_event_id=row.google_event_id,
        created_at=_display(row.created_at),
        updated_at=_display(row.updated_at or row.created_at),
    )


async def _players_by_email(db: AsyncSession) -> dict[str, Player]:
    """Roster indexed by lowercased email, for ``Session.attendees`` resolution."""

    players = list(await db.scalars(select(Player)))
    return {player.email.casefold(): player for player in players}


async def _get_session_row(db: AsyncSession, session_id: str) -> SessionORM:
    """Load a session by path id or raise a 404."""

    try:
        key = uuid.UUID(str(session_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.") from exc
    row = await db.get(SessionORM, key)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return row


async def _session_out_for(db: AsyncSession, row: SessionORM) -> SessionOut:
    """Convenience wrapper: resolve the roster then serialize."""

    return session_out(row, await _players_by_email(db))


def _normalize_emails(raw: list[str] | None) -> list[str]:
    """Strip/lowercase/dedupe attendee emails, rejecting obvious nonsense."""

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw or ():
        email = str(item or "").strip().lower()
        if not email or email in seen:
            continue
        if "@" not in email or " " in email:
            raise HTTPException(
                status_code=HTTP_422,
                detail=f"{item!r} is not a valid attendee email address.",
            )
        seen.add(email)
        cleaned.append(email)
    return cleaned


# --- parse -------------------------------------------------------------------


def _mention_text(item: Any) -> str:
    """Pull the mention string out of whatever the parser produced."""

    if isinstance(item, dict):
        return str(item.get("mention") or item.get("text") or "").strip()
    return str(item or "").strip()


_MATCH_TYPES: Final[frozenset[str]] = frozenset({"exact", "suggested", "unresolved", "skipped"})


def _clamp_confidence(raw: Any) -> float:
    """Coerce a parser confidence into the schema's ``0..1`` range."""

    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return min(1.0, max(0.0, value))


def _resolve_player(
    player_id: Any,
    players_by_id: dict[Any, Player],
    players_by_str_id: dict[str, Player],
) -> Player | None:
    """Look a parser-supplied ``player_id`` up in the roster (UUID or stringified)."""

    if player_id is None:
        return None
    player = players_by_id.get(player_id)
    if player is None:
        player = players_by_str_id.get(str(player_id))
    return player


def _match_from_parser(
    item: dict[str, Any],
    players_by_id: dict[Any, Player],
    players_by_str_id: dict[str, Player],
) -> MentionMatch | None:
    """Build a ``MentionMatch`` from a parser-expanded attendee dict.

    CONTRACT §4.4: "``chat_parser.py`` decides ``match_type``, the router does not
    recompute it." The deterministic fallback parser therefore returns attendee
    dicts that already carry ``match_type``/``confidence``/``save_alias``; honour
    them here. ``None`` means "this dict is not self-consistent — fall back to
    resolving the raw mention string instead".
    """

    mention = _mention_text(item)
    if not mention:
        return None

    match_type = str(item.get("match_type") or "").strip()
    if match_type not in _MATCH_TYPES:
        return None

    if match_type in ("skipped", "unresolved"):
        return MentionMatch(
            mention=mention,
            match_type=match_type,  # type: ignore[arg-type]  # literal narrowed above
            player=None,
            suggestions=[],
            # CONTRACT §4.4: confidence is 0.0 for both ``unresolved`` and ``skipped``.
            confidence=0.0,
            save_alias=False,
        )

    # ``exact``/``suggested`` must carry a player (CONTRACT §4.4); without a
    # resolvable one, let the string path re-derive it from the roster.
    player = _resolve_player(item.get("player_id"), players_by_id, players_by_str_id)
    if player is None:
        return None

    suggestions: list[Any] = []
    seen: set[Any] = {player.id}
    if match_type == "suggested":
        for candidate in item.get("suggestions") or ():
            if not isinstance(candidate, dict):
                continue
            candidate_player = _resolve_player(
                candidate.get("player_id"), players_by_id, players_by_str_id
            )
            if candidate_player is None or candidate_player.id in seen:
                continue
            seen.add(candidate_player.id)
            suggestions.append(player_out(candidate_player))
            if len(suggestions) >= 3:
                break

    return MentionMatch(
        mention=mention,
        match_type=match_type,  # type: ignore[arg-type]  # literal narrowed above
        player=player_out(player),
        suggestions=suggestions,
        confidence=_clamp_confidence(item.get("confidence")) or (1.0 if match_type == "exact" else FUZZY_CUTOFF),
        save_alias=bool(item.get("save_alias", match_type == "suggested")),
    )


def _attendee_matches(
    mentions: list[Any],
    roster: list[RosterEntry],
    players_by_id: dict[Any, Player],
) -> list[MentionMatch]:
    """Expand draft mentions into ``MentionMatch`` objects per CONTRACT §4.4.

    Two input shapes are accepted, because both exist in practice:

    * ``mentions: ["lin", "court"]`` — the Gemini path; resolution happens here.
    * ``attendees: [{..., "match_type": …}]`` — what the deterministic fallback
      returns; its classification is authoritative (CONTRACT §4.4), so it is used
      as-is and only the player objects are re-hydrated from the roster.

    ``is_skippable`` is checked **before** resolution so chat filler becomes
    ``skipped`` rather than ``unresolved`` (CONTRACT §5).
    """

    players_by_str_id = {str(player_id): player for player_id, player in players_by_id.items()}
    matches: list[MentionMatch] = []
    for item in mentions or ():
        if isinstance(item, dict):
            parsed = _match_from_parser(item, players_by_id, players_by_str_id)
            if parsed is not None:
                matches.append(parsed)
                continue

        mention = _mention_text(item)
        if not mention:
            continue

        if is_skippable(mention):
            matches.append(
                MentionMatch(
                    mention=mention,
                    match_type="skipped",
                    player=None,
                    suggestions=[],
                    confidence=0.0,
                    save_alias=False,
                )
            )
            continue

        candidates = resolve_mention(mention, roster)
        match_type = classify(candidates)
        best = candidates[0] if candidates else None
        best_player = players_by_id.get(best.player_id) if best is not None else None

        if match_type == "unresolved" or best is None or best_player is None:
            matches.append(
                MentionMatch(
                    mention=mention,
                    match_type="unresolved",
                    player=None,
                    suggestions=[],
                    confidence=0.0,
                    save_alias=False,
                )
            )
            continue

        if match_type == "exact":
            matches.append(
                MentionMatch(
                    mention=mention,
                    match_type="exact",
                    player=player_out(best_player),
                    suggestions=[],
                    confidence=float(best.score),
                    save_alias=False,
                )
            )
            continue

        suggestions = [
            player_out(players_by_id[candidate.player_id])
            for candidate in candidates[:3]
            if candidate.player_id in players_by_id
        ]
        matches.append(
            MentionMatch(
                mention=mention,
                match_type="suggested",
                player=player_out(best_player),
                suggestions=suggestions,
                confidence=float(best.score),
                save_alias=True,
            )
        )
    return matches


def _draft_time(raw: Any, fallback: datetime) -> str:
    """Coerce a parser-provided timestamp into a tz-aware ISO 8601 string."""

    if isinstance(raw, datetime):
        value = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            return raw.strip()
    else:
        return _iso(fallback) or fallback.isoformat()

    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=_app_timezone())
    return _iso(value) or value.isoformat()


def _draft_notes(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _build_draft(
    draft: Any,
    index: int,
    reference: datetime,
    roster: list[RosterEntry],
    players_by_id: dict[Any, Player],
) -> DraftSession:
    """Turn one parser draft dict into the public ``DraftSession`` shape."""

    data: dict[str, Any] = draft if isinstance(draft, dict) else getattr(draft, "__dict__", {}) or {}
    title = str(data.get("title") or "").strip() or "Pickleball session"
    start_fallback = reference
    end_fallback = reference + DEFAULT_DURATION

    start_iso = _draft_time(data.get("start_at"), start_fallback)
    try:
        start_dt = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    except ValueError:
        start_dt = start_fallback
    end_fallback = start_dt + DEFAULT_DURATION

    mentions = data.get("mentions")
    if mentions is None:
        mentions = data.get("attendees") or []

    return DraftSession(
        id=str(data.get("id") or f"draft-{index + 1}"),
        title=title,
        venue=str(data.get("venue") or "").strip(),
        court_label=str(data.get("court_label") or "").strip(),
        start_at=start_iso,
        end_at=_draft_time(data.get("end_at"), end_fallback),
        notes=_draft_notes(data.get("notes")),
        attendees=_attendee_matches(list(mentions or []), roster, players_by_id),
    )


@router.post("/parse", response_model=ParseResponse, summary="Parse pasted chat text into drafts")
async def parse_chat_text(payload: ParseRequest, db: SessionDep) -> ParseResponse:
    """``POST /api/sessions/parse`` → 200 ``ParseResponse`` (never 500 on an LLM failure).

    The parser owns degradation: a Gemini outage or a missing API key comes back as
    ``degraded: true`` plus a ``warning`` and deterministic regex drafts. If the
    parser raises unexpectedly we still answer 200 with a degraded, empty payload
    rather than breaking the importer screen.
    """

    settings = get_settings()
    reference = _parse_reference(payload.reference_iso)
    raw_text = payload.raw_text or ""

    players = list(await db.scalars(select(Player)))
    roster = build_roster(players)
    players_by_id = {player.id: player for player in players}

    try:
        drafts, degraded, warning = await parse_schedule(raw_text, reference, roster, settings)
    except Exception as exc:  # defensive: the parser must never 500 the endpoint
        logger.exception("chat parser failed unexpectedly")
        return ParseResponse(
            drafts=[],
            degraded=True,
            warning=f"The chat parser failed ({type(exc).__name__}). Nothing was extracted — please retry.",
        )

    built = [
        _build_draft(draft, index, reference, roster, players_by_id)
        for index, draft in enumerate(drafts or [])
    ]
    if not built and raw_text.strip() and not degraded:
        degraded = True
        warning = warning or "No sessions could be extracted from that text. Please try again or add details."
        logger.info("parser returned no drafts for non-empty text")

    return ParseResponse(
        drafts=built,
        degraded=bool(degraded),
        warning=(warning or None) if degraded else None,
    )


# --- list --------------------------------------------------------------------


@router.get("", response_model=SessionListResponse, summary="List sessions")
async def list_sessions(db: SessionDep) -> SessionListResponse:
    """``GET /api/sessions`` → newest ``start_at`` first (CONTRACT §4.3)."""

    rows = list(await db.scalars(select(SessionORM).order_by(SessionORM.start_at.desc())))
    players_by_email = await _players_by_email(db)
    return SessionListResponse(sessions=[session_out(row, players_by_email) for row in rows])


# --- create ------------------------------------------------------------------


@router.post("", response_model=SessionOut, status_code=status.HTTP_201_CREATED, summary="Create a session")
async def create_session(payload: SessionCreate, db: SessionDep) -> SessionOut:
    """``POST /api/sessions`` → 201 ``Session``; 502/503 when Calendar sync fails.

    Order matters: the row is flushed (still inside the transaction), the Google
    event is created, ``google_event_id`` is stored, and the transaction is
    committed **inside this handler**. Any calendar exception propagates before the
    commit, so a failed sync leaves no half-saved session behind.

    The explicit commit is what lets us honour CONTRACT §5's last sentence: if the
    DB write fails *after* a successful Calendar insert, the event is deleted
    best-effort so no invisible orphan is left behind (the dependency's own commit,
    which runs afterwards, is then a harmless no-op).
    """

    start_at = payload.start_at
    end_at = payload.end_at
    _validate_window(start_at, end_at)

    title = (payload.title or "").strip()
    if not title:
        raise HTTPException(
            status_code=HTTP_422,
            detail="title must not be empty.",
        )

    row = SessionORM(
        title=title,
        venue=(payload.venue or "").strip(),
        court_label=(payload.court_label or "").strip(),
        start_at=_to_utc(start_at),
        end_at=_to_utc(end_at),
        attendee_emails=_normalize_emails(payload.attendee_emails),
        status=STATUS_CONFIRMED,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(row)
    await db.flush()  # assigns the UUID; still uncommitted

    try:
        google_event_id = await create_event(row)
    except (IntegrationNotConfigured, CalendarSyncError) as exc:
        raise _calendar_error(exc, "sync") from exc

    row.google_event_id = google_event_id
    session_label = str(row.id)

    try:
        await db.commit()
    except Exception as exc:  # noqa: BLE001 - any DB failure must not orphan the event
        logger.error(
            "session %s: DB write failed after Google Calendar event %s was created; "
            "rolling back and attempting to delete the orphaned event",
            session_label,
            google_event_id,
        )
        await db.rollback()

        # After ``rollback()`` the ORM row is expired/detached, so hand
        # ``delete_event`` a plain snapshot of the two fields it reads. The call
        # goes through the module-level wrapper, so tests can still monkeypatch it.
        orphan = SimpleNamespace(google_event_id=google_event_id, id=session_label)
        try:
            await delete_event(orphan)
            cleanup_ok = True
        except Exception as cleanup_exc:  # noqa: BLE001 - never mask the original DB error
            cleanup_ok = False
            logger.warning(
                "session %s: could not delete orphaned Google Calendar event %s "
                "after a failed DB write: %s",
                session_label,
                google_event_id,
                cleanup_exc,
            )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "The session could not be saved; the Google Calendar event was removed."
                if cleanup_ok
                else (
                    "The session could not be saved and the Google Calendar event "
                    "could not be removed (see the server log)."
                )
            ),
        ) from exc

    return await _session_out_for(db, row)


# --- update ------------------------------------------------------------------


@router.patch("/{session_id}", response_model=SessionOut, summary="Update a session")
async def update_session(session_id: str, payload: SessionUpdate, db: SessionDep) -> SessionOut:
    """``PATCH /api/sessions/{session_id}`` → 200 ``Session``.

    Every field is optional; absent means "leave unchanged". Setting
    ``status="cancelled"`` behaves exactly like ``DELETE`` (calendar event removed).
    """

    row = await _get_session_row(db, session_id)
    changes = payload.model_dump(exclude_unset=True)
    new_status = changes.pop("status", None)

    # Scalar text fields: only overwrite when the client actually sent a value.
    for field in ("title", "venue", "court_label"):
        if field in changes and changes[field] is not None:
            value = str(changes[field]).strip()
            if field == "title" and not value:
                raise HTTPException(
                    status_code=HTTP_422,
                    detail="title must not be empty.",
                )
            setattr(row, field, value)

    if "attendee_emails" in changes and changes["attendee_emails"] is not None:
        row.attendee_emails = _normalize_emails(changes["attendee_emails"])

    start_at = as_aware(changes.get("start_at") or row.start_at)
    end_at = as_aware(changes.get("end_at") or row.end_at)
    if "start_at" in changes or "end_at" in changes:
        _validate_window(start_at, end_at)
        row.start_at = _to_utc(start_at)
        row.end_at = _to_utc(end_at)

    if new_status is not None:
        if new_status not in (STATUS_CONFIRMED, STATUS_CANCELLED):
            raise HTTPException(
                status_code=HTTP_422,
                detail=f"status must be 'confirmed' or 'cancelled' (got {new_status!r}).",
            )
        row.status = new_status

    row.updated_at = utcnow()

    if row.status == STATUS_CANCELLED:
        # Cancel path: same calendar semantics as DELETE, even if it was already
        # cancelled (delete_event tolerates a missing event).
        await _delete_calendar_event(row)
    elif row.google_event_id:
        try:
            await update_event(row)
        except (IntegrationNotConfigured, CalendarSyncError) as exc:
            raise _calendar_error(exc, "update") from exc

    await db.flush()

    # Commit explicitly so a DB failure surfaces here, where we still know which
    # Calendar event was just patched. There is no reliable inverse for
    # events.patch, so we deliberately do NOT try to un-patch: the correct
    # response is a loud, diagnosable log naming the session and event ids.
    session_label = str(row.id)
    event_id_for_log = row.google_event_id
    try:
        await db.commit()
    except Exception as exc:  # noqa: BLE001 - log loudly, then surface a 500
        logger.error(
            "session %s: DB commit failed after patching Google Calendar event %s "
            "(calendar and database may now disagree; manual reconciliation may be needed)",
            session_label,
            event_id_for_log,
        )
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "The session update could not be saved. The Google Calendar event may "
                "have been updated already (see the server log)."
            ),
        ) from exc

    return await _session_out_for(db, row)


# --- delete / cancel ---------------------------------------------------------


async def _delete_calendar_event(row: SessionORM) -> None:
    """Remove the Google event (if any) exactly like ``DELETE`` does.

    The stored ``google_event_id`` is cleared once the event is gone so a later
    PATCH never tries to patch a deleted event; ``delete_event`` itself tolerates a
    404/410 from Google.
    """

    if not row.google_event_id:
        return
    try:
        await delete_event(row)
    except (IntegrationNotConfigured, CalendarSyncError) as exc:
        raise _calendar_error(exc, "cancellation") from exc
    row.google_event_id = None


@router.delete("/{session_id}", response_model=SessionOut, summary="Cancel a session")
async def cancel_session(session_id: str, db: SessionDep) -> SessionOut:
    """``DELETE /api/sessions/{session_id}`` → 200 ``Session`` with ``status: "cancelled"``.

    The row is kept (soft cancel) so the history stays visible; the Google Calendar
    event is deleted with ``sendUpdates="all"`` inside the calendar service.

    No explicit compensation is needed here: ``delete_event`` tolerates a 404/410,
    so if the commit below were ever to fail the row would still read ``confirmed``
    and simply retrying the cancel removes the discrepancy (nothing invisible is
    left behind).
    """

    row = await _get_session_row(db, session_id)
    row.status = STATUS_CANCELLED
    row.updated_at = utcnow()
    await _delete_calendar_event(row)
    await db.flush()
    return await _session_out_for(db, row)
