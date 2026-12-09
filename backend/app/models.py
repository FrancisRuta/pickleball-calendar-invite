"""SQLAlchemy 2.0 ORM models.

Normative reference: ``docs/CONTRACT.md`` §3 (portable types so ``aiosqlite`` works
in the test suite) and ``plan.md`` §3 (column list). Declarative style is
``Mapped[...]`` + ``mapped_column`` with **no custom ``__init__``** — construct rows
with normal keyword arguments, e.g. ``Player(display_name=..., email=...)``.

Portability rules honoured here:

* UUID primary keys: ``sa.Uuid(as_uuid=True)`` with ``default=uuid.uuid4``
* timestamps: :class:`UTCDateTime` (a ``DateTime(timezone=True)`` that
  normalizes to UTC) with Python-side defaults
* JSON lists: ``JSONB().with_variant(sa.JSON(), "sqlite")``
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Final

import sqlalchemy as sa
from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

__all__ = [
    "DEFAULT_PLAYER_TIMEZONE",
    "SESSION_STATUSES",
    "STATUS_CANCELLED",
    "STATUS_CONFIRMED",
    "Player",
    "PlayerAlias",
    "Session",
    "UTCDateTime",
    "utcnow",
]

#: Fallback timezone for a new player (CONTRACT §3: ``default 'Asia/Manila'``).
DEFAULT_PLAYER_TIMEZONE: Final[str] = "Asia/Manila"

#: Allowed values for ``sessions.status``.
STATUS_CONFIRMED: Final[str] = "confirmed"
STATUS_CANCELLED: Final[str] = "cancelled"
SESSION_STATUSES: Final[tuple[str, str]] = (STATUS_CONFIRMED, STATUS_CANCELLED)

#: Longest alias/display strings we store; keeps parity between PG and SQLite.
_NAME_MAX = 255
_EMAIL_MAX = 320


def utcnow() -> datetime:
    """Timezone-aware ``now`` in UTC (Python-side default for every timestamp)."""

    return datetime.now(timezone.utc)


class UTCDateTime(sa.types.TypeDecorator[datetime]):
    """``DateTime(timezone=True)`` that normalizes to UTC on the way in and out.

    Portable and lossless across both drivers:

    * PostgreSQL ``timestamptz`` stores an instant; we bind it as UTC and hand it
      back as UTC, so the app never depends on the server's session timezone.
    * SQLite has no timestamp type: SQLAlchemy writes the *wall clock* and reads
      it back naive, dropping the offset. Without normalization a row written as
      ``19:00+08:00`` comes back as naive ``19:00``, which readers then mistake
      for UTC (an 8-hour shift). Binding UTC removes the ambiguity.

    A naive value is therefore interpreted as UTC — the project's storage
    convention. Request payloads never reach a column naive (``SessionCreate`` /
    ``SessionUpdate`` reject them with ``422``), so wall-clock times typed by a
    user are always made aware before they are stored.
    """

    impl = sa.DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: sa.Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def process_result_value(self, value: datetime | None, dialect: sa.Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def _json_list() -> sa.types.TypeEngine[Any]:
    """A JSON array column that is ``JSONB`` on PostgreSQL and ``JSON`` on SQLite."""

    return JSONB().with_variant(JSON(), "sqlite")


class Player(Base):
    """A roster member: one person who can be invited to sessions."""

    __tablename__ = "players"

    id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    display_name: Mapped[str] = mapped_column(sa.String(_NAME_MAX), nullable=False)
    email: Mapped[str] = mapped_column(
        sa.String(_EMAIL_MAX),
        nullable=False,
        unique=True,
        index=True,
    )
    timezone: Mapped[str] = mapped_column(
        sa.String(64),
        nullable=False,
        default=DEFAULT_PLAYER_TIMEZONE,
        server_default=DEFAULT_PLAYER_TIMEZONE,
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
    )

    # ``selectin`` because every read path (roster list, parse, player create)
    # needs the aliases and this keeps the routers free of lazy-load errors in
    # async context. Deleting a player removes its aliases at the DB level
    # (``passive_deletes`` → ON DELETE CASCADE) and in the ORM (delete-orphan).
    aliases: Mapped[list["PlayerAlias"]] = relationship(
        back_populates="player",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
        order_by="PlayerAlias.alias",
    )

    # --- Convenience views used by schemas/routers/tests -------------------

    @property
    def sorted_aliases(self) -> list[str]:
        """Alias strings as the user typed them, sorted case-insensitively."""

        return sorted((alias.label for alias in self.aliases if alias.label), key=str.casefold)

    @property
    def normalized_aliases(self) -> list[str]:
        """Normalized (unique-key) alias strings, sorted."""

        return sorted(alias.alias for alias in self.aliases if alias.alias)

    def add_alias(self, alias: str, display_alias: str | None = None) -> "PlayerAlias":
        """Create a :class:`PlayerAlias` attached to this player (not yet added to a session)."""

        from .services.alias_resolution import normalize

        return PlayerAlias(
            player=self,
            alias=normalize(alias),
            display_alias=(display_alias or alias or "").strip(),
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Player id={self.id!s} display_name={self.display_name!r} email={self.email!r}>"


class PlayerAlias(Base):
    """A normalized alias spelling pointing at a :class:`Player`.

    Uniqueness is case-insensitive thanks to storing the **normalized** form in
    ``alias`` (see ``app/services/alias_resolution.normalize``) while
    ``display_alias`` keeps what the user actually typed for display.
    """

    __tablename__ = "player_aliases"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    player_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True),
        sa.ForeignKey("players.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: Normalized, globally unique spelling (``"lin"``, ``"lina r"``).
    alias: Mapped[str] = mapped_column(sa.String(_NAME_MAX), nullable=False, unique=True, index=True)
    #: The spelling the user typed, preserved for display.
    display_alias: Mapped[str] = mapped_column(sa.String(_NAME_MAX), nullable=False, default="")

    player: Mapped[Player] = relationship(back_populates="aliases")

    @property
    def label(self) -> str:
        """Display form, falling back to the normalized alias when empty."""

        return self.display_alias or self.alias

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<PlayerAlias id={self.id} alias={self.alias!r} display_alias={self.display_alias!r}>"


class Session(Base):
    """A pickleball session that may be mirrored to Google Calendar."""

    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    title: Mapped[str] = mapped_column(sa.String(_NAME_MAX), nullable=False)
    venue: Mapped[str] = mapped_column(sa.String(_NAME_MAX), nullable=False, default="")
    court_label: Mapped[str] = mapped_column(sa.String(120), nullable=False, default="")
    start_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    end_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    #: Resolved attendee email addresses (JSON array of strings).
    attendee_emails: Mapped[list[str]] = mapped_column(
        _json_list(),
        nullable=False,
        default=list,
    )
    status: Mapped[str] = mapped_column(
        sa.String(20),
        nullable=False,
        default=STATUS_CONFIRMED,
        server_default=STATUS_CONFIRMED,
    )
    #: Set once the Calendar event exists; enables idempotent patch/delete.
    google_event_id: Mapped[str | None] = mapped_column(sa.String(_NAME_MAX), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
    )
    # ``onupdate`` is Python/SQLAlchemy-side (not a DB trigger, per CONTRACT §3);
    # routers may also set it explicitly after a PATCH.
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
    )

    @property
    def is_cancelled(self) -> bool:
        return self.status == STATUS_CANCELLED

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<Session id={self.id!s} title={self.title!r} "
            f"start_at={self.start_at.isoformat() if self.start_at else None} status={self.status!r}>"
        )
