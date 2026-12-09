"""Pydantic v2 request/response schemas.

Normative reference: ``docs/CONTRACT.md`` §4 — field names, nesting and
nullability mirror the documented JSON **exactly**; the frontend types are
written against this file.

Validation rules enforced here (so routers do not repeat them):

* ``start_at`` / ``end_at`` / ``reference_iso`` must be timezone-aware → ``422``
  when naive.
* ``end_at > start_at`` for ``SessionCreate`` / ``SessionUpdate`` when both ends
  are present.
* ``match_type`` and ``status`` are constrained literals, so an unknown value is
  a ``422`` rather than a silent typo.
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import get_settings
from .models import DEFAULT_PLAYER_TIMEZONE

__all__ = [
    "AliasCreate",
    "AttendeeMatch",
    "AuthMe",
    "DraftSession",
    "MatchType",
    "MentionMatch",
    "ParseRequest",
    "ParseResponse",
    "PlayerCreate",
    "PlayerListResponse",
    "PlayerOut",
    "PlayerUpdate",
    "SessionCreate",
    "SessionListResponse",
    "SessionOut",
    "SessionStatus",
    "SessionUpdate",
]

#: Parse-result classification for a single mention (CONTRACT §4.4).
MatchType = Literal["exact", "suggested", "unresolved", "skipped"]

#: Session lifecycle states (CONTRACT §4.2 / §4.3).
SessionStatus = Literal["confirmed", "cancelled"]


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _default_tz() -> tzinfo:
    """Configured default timezone, falling back to UTC for bad values."""

    name = get_settings().DEFAULT_TIMEZONE or DEFAULT_PLAYER_TIMEZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):  # pragma: no cover - tzdata missing
        from datetime import timezone as _timezone

        return _timezone.utc


def _require_aware(value: datetime, field: str) -> datetime:
    """Raise a validation error for naive datetimes (CONTRACT §4.3: ``422``)."""

    if not _is_aware(value):
        raise ValueError(f"{field} must be timezone-aware (include an ISO 8601 offset, e.g. +08:00)")
    return value


def _is_aware(value: datetime) -> bool:
    """True when ``value`` carries a real UTC offset."""

    return value.tzinfo is not None and value.utcoffset() is not None


def _coerce_aware(value: datetime, field: str) -> datetime:
    """Attach the default timezone when the parser produced a naive datetime.

    Parse *drafts* come from an LLM/regex fallback, so a missing offset is a
    mistake to repair rather than to reject; ``start_at``/``end_at`` on a
    ``SessionCreate`` stay strict.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=_default_tz())
    return value


def _alias_text(item: object) -> str:
    """Best-effort display text for one alias value (str or ``PlayerAlias``)."""

    if item is None:
        return ""
    if isinstance(item, str):
        return item.strip()
    for attribute in ("display_alias", "label", "alias"):
        text = getattr(item, attribute, None)
        if isinstance(text, str) and text.strip():
            return text.strip()
    return ""


# ---------------------------------------------------------------------------
# Players (CONTRACT §4.1)
# ---------------------------------------------------------------------------


class PlayerOut(BaseModel):
    """A roster player as returned by every player endpoint."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    display_name: str
    email: str
    timezone: str
    #: Display forms as typed, sorted (CONTRACT §4.1).
    aliases: list[str] = Field(default_factory=list)
    created_at: datetime

    @field_validator("created_at", mode="before")
    @classmethod
    def _aware_created_at(cls, value: object) -> object:
        return _coerce_aware(value, "created_at") if isinstance(value, datetime) else value

    @field_validator("aliases", mode="before")
    @classmethod
    def _serialize_aliases(cls, value: object) -> list[str]:
        """Accept ORM ``PlayerAlias`` rows, plain strings, or ``None``."""

        if value is None:
            return []
        if isinstance(value, (str, bytes)):
            return [str(value)]
        return sorted(
            (text for text in (_alias_text(item) for item in value) if text),
            key=str.casefold,
        )


class PlayerCreate(BaseModel):
    """``POST /api/players`` body — ``timezone`` is optional."""

    display_name: str = Field(min_length=1, max_length=255)
    email: str = Field(min_length=3, max_length=320)
    timezone: str = Field(default=DEFAULT_PLAYER_TIMEZONE, max_length=64)

    @field_validator("display_name", "email", "timezone", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class PlayerUpdate(BaseModel):
    """``PATCH /api/players/{id}`` body — every field optional."""

    display_name: str | None = Field(default=None, min_length=1, max_length=255)
    email: str | None = Field(default=None, min_length=3, max_length=320)
    timezone: str | None = Field(default=None, max_length=64)

    @field_validator("display_name", "email", "timezone", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class AliasCreate(BaseModel):
    """``POST /api/players/{id}/aliases`` body."""

    alias: str = Field(min_length=1, max_length=255)

    @field_validator("alias", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


# ---------------------------------------------------------------------------
# Parsing (CONTRACT §4.4)
# ---------------------------------------------------------------------------


class MentionMatch(BaseModel):
    """One resolved/unresolved mention inside a draft session.

    Called ``AttendeeMatch`` in CONTRACT §4.4; both names refer to this class.
    """

    mention: str
    match_type: MatchType
    player: PlayerOut | None = None
    #: Up to three candidates; ``[]`` unless ``match_type == "suggested"``.
    suggestions: list[PlayerOut] = Field(default_factory=list)
    #: 0..1; ``0.0`` for ``unresolved``/``skipped``.
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    #: UI hint only — the frontend decides whether to actually persist the alias.
    save_alias: bool = False


#: Alias matching the CONTRACT vocabulary for the same schema.
AttendeeMatch = MentionMatch


class DraftSession(BaseModel):
    """A parsed-but-unsaved session."""

    #: Stable per-response id used as the React key.
    id: str
    title: str
    venue: str = ""
    court_label: str = ""
    start_at: datetime
    end_at: datetime
    #: Display-only free text from the chat ("bring extra balls").
    notes: str | None = None
    attendees: list[MentionMatch] = Field(default_factory=list)

    @field_validator("start_at", "end_at", mode="before")
    @classmethod
    def _parse_aware(cls, value: object, info) -> object:  # noqa: ANN001 - pydantic signature
        if isinstance(value, datetime):
            return _coerce_aware(value, info.field_name)
        return value

    @model_validator(mode="before")
    @classmethod
    def _ordered(cls, data: object) -> object:
        """Swap an inverted range instead of rejecting it.

        A draft is a review surface, not a write: the user fixes the times in the
        UI, so a swapped range must not turn a whole parse into a ``422``.
        """

        if isinstance(data, dict):
            start, end = data.get("start_at"), data.get("end_at")
            if isinstance(start, datetime) and isinstance(end, datetime):
                # Compare on the same footing: ``_coerce_aware`` gives both a zone.
                aware_start = _coerce_aware(start, "start_at")
                aware_end = _coerce_aware(end, "end_at")
                if aware_end < aware_start:
                    data = {**data, "start_at": end, "end_at": start}
        return data


class ParseRequest(BaseModel):
    """``POST /api/sessions/parse`` body."""

    raw_text: str = Field(min_length=1)
    #: "Now" for the parser, so relative dates resolve against the user's clock.
    reference_iso: datetime

    @field_validator("reference_iso", mode="before")
    @classmethod
    def _aware(cls, value: object) -> object:
        if isinstance(value, datetime):
            return _require_aware(value, "reference_iso")
        return value


class ParseResponse(BaseModel):
    """``POST /api/sessions/parse`` response."""

    drafts: list[DraftSession] = Field(default_factory=list)
    #: True when the deterministic fallback produced the drafts.
    degraded: bool = False
    #: Human-readable reason when ``degraded`` is true.
    warning: str | None = None


# ---------------------------------------------------------------------------
# Sessions (CONTRACT §4.2 / §4.3)
# ---------------------------------------------------------------------------


class SessionCreate(BaseModel):
    """``POST /api/sessions`` body."""

    title: str = Field(min_length=1, max_length=255)
    venue: str = Field(default="", max_length=255)
    court_label: str = Field(default="", max_length=120)
    start_at: datetime
    end_at: datetime
    attendee_emails: list[str] = Field(default_factory=list)

    @field_validator("title", "venue", "court_label", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("start_at", "end_at", mode="before")
    @classmethod
    def _aware(cls, value: object, info) -> object:  # noqa: ANN001 - pydantic signature
        if isinstance(value, datetime):
            return _require_aware(value, info.field_name)
        return value

    @field_validator("attendee_emails", mode="before")
    @classmethod
    def _clean_emails(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, (str, bytes)):
            return [str(value)]
        return [str(item).strip() for item in value if str(item).strip()]

    @model_validator(mode="after")
    def _end_after_start(self) -> "SessionCreate":
        # A naive boundary already failed its field validator (``422``); only
        # compare when both ends are aware so this never raises ``TypeError``.
        if _is_aware(self.start_at) and _is_aware(self.end_at) and self.end_at <= self.start_at:
            raise ValueError("end_at must be after start_at")
        return self


class SessionUpdate(BaseModel):
    """``PATCH /api/sessions/{id}`` body — every field optional.

    ``None``/absent means "leave unchanged"; ``status: "cancelled"`` via PATCH
    must cancel the Google Calendar event exactly like ``DELETE`` does.
    """

    title: str | None = Field(default=None, min_length=1, max_length=255)
    venue: str | None = Field(default=None, max_length=255)
    court_label: str | None = Field(default=None, max_length=120)
    start_at: datetime | None = None
    end_at: datetime | None = None
    attendee_emails: list[str] | None = None
    status: SessionStatus | None = None

    @field_validator("title", "venue", "court_label", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("start_at", "end_at", mode="before")
    @classmethod
    def _aware(cls, value: object, info) -> object:  # noqa: ANN001 - pydantic signature
        if isinstance(value, datetime):
            return _require_aware(value, info.field_name)
        return value

    @field_validator("attendee_emails", mode="before")
    @classmethod
    def _clean_emails(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, (str, bytes)):
            return [str(value)]
        return [str(item).strip() for item in value if str(item).strip()]

    @model_validator(mode="after")
    def _ordered_when_both(self) -> "SessionUpdate":
        # Only enforce ordering when the patch supplies both ends; when it
        # supplies one, the router compares against the stored row.
        start, end = self.start_at, self.end_at
        if start is not None and end is not None and _is_aware(start) and _is_aware(end) and end <= start:
            raise ValueError("end_at must be after start_at")
        return self


class SessionOut(BaseModel):
    """A saved session (CONTRACT §4.2)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    venue: str
    court_label: str
    start_at: datetime
    end_at: datetime
    attendee_emails: list[str] = Field(default_factory=list)
    #: Resolved roster players; ``[]`` when an email is not on the roster.
    attendees: list[PlayerOut] = Field(default_factory=list)
    status: SessionStatus
    #: ``None`` until the Google Calendar event exists.
    google_event_id: str | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("start_at", "end_at", "created_at", "updated_at", mode="before")
    @classmethod
    def _aware_timestamps(cls, value: object) -> object:
        # CONTRACT §4.2: ``start_at``/``end_at`` are tz-aware ISO 8601 *always*.
        # PostgreSQL ``timestamptz`` already returns aware values; this only
        # matters for the SQLite test driver, which drops the offset.
        return _coerce_aware(value, "timestamp") if isinstance(value, datetime) else value

    @field_validator("attendee_emails", mode="before")
    @classmethod
    def _emails(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (str, bytes)):
            return [str(value)]
        return [str(item) for item in value]


# ---------------------------------------------------------------------------
# Auth (CONTRACT §4.3 / §4.5)
# ---------------------------------------------------------------------------


class AuthMe(BaseModel):
    """``GET /api/auth/me`` payload — never a ``401``."""

    authenticated: bool
    email: str | None = None


# ---------------------------------------------------------------------------
# Envelope responses
# ---------------------------------------------------------------------------


class PlayerListResponse(BaseModel):
    """``GET /api/players`` payload."""

    players: list[PlayerOut] = Field(default_factory=list)


class SessionListResponse(BaseModel):
    """``GET /api/sessions`` payload (newest ``start_at`` first)."""

    sessions: list[SessionOut] = Field(default_factory=list)
