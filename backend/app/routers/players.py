"""Roster endpoints: players and their aliases.

Normative reference: ``docs/CONTRACT.md`` §4.1 (``Player`` shape) and §4.3
(endpoint table). Every route here is admin-only via :func:`app.auth.require_admin`.

Design notes
------------
* Aliases are stored twice: ``alias`` holds the **normalized** form (unique across
  the whole roster, so matching is case- and punctuation-insensitive) while
  ``display_alias`` preserves what the admin actually typed. ``normalize`` comes
  from :mod:`app.services.alias_resolution` — matching logic is never duplicated.
* Emails are compared case-insensitively (stored lowercased) because Google
  Calendar attendee addressing is case-insensitive in practice; that also makes
  the "duplicate email" rule in CONTRACT §4.3 well-defined.
* :func:`player_out` and :func:`as_aware` are also imported by
  ``routers/sessions.py`` so both routers serialize roster rows identically.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Annotated, Final

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import require_admin
from ..db import get_session
from ..models import DEFAULT_PLAYER_TIMEZONE, Player, PlayerAlias, utcnow
from ..schemas import (
    AliasCreate,
    PlayerCreate,
    PlayerListResponse,
    PlayerOut,
    PlayerUpdate,
)
from ..services.alias_resolution import normalize

__all__ = ["HTTP_422", "router", "as_aware", "player_out", "parse_uuid"]

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/players",
    tags=["players"],
    dependencies=[Depends(require_admin)],
)

SessionDep = Annotated[AsyncSession, Depends(get_session)]

#: ``422 Unprocessable Content``. Newer Starlette renamed ``HTTP_422_UNPROCESSABLE_ENTITY``
#: and warns when the old name is used, so prefer the new one and fall back to the
#: numeric code on older releases (CONTRACT §1 only pins ``fastapi>=0.115``).
HTTP_422: Final[int] = getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422)

#: Deliberately permissive: one ``@``, no whitespace. Deliverability/syntax
#: perfection is Google's job; we only reject nonsense before it reaches the DB.
_EMAIL_RE: Final[re.Pattern[str]] = re.compile(r"^[^@\s]+@[^@\s]+$")

_EMAIL_MAX: Final[int] = 320
_NAME_MAX: Final[int] = 255


# --- shared serialization helpers (also used by routers/sessions.py) --------


def as_aware(value: datetime) -> datetime:
    """Return ``value`` as a timezone-aware datetime.

    PostgreSQL keeps the offset; SQLite (used by the test suite) hands datetimes
    back naive even though the column is ``DateTime(timezone=True)``. Everything
    we store is UTC, so a naive read is interpreted as UTC and the JSON therefore
    always carries an offset — CONTRACT §4.2 requires tz-aware ISO 8601 "always".
    """

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def player_out(player: Player) -> PlayerOut:
    """Serialize an ORM :class:`~app.models.Player` into the API ``Player`` shape."""

    return PlayerOut(
        id=player.id,
        display_name=player.display_name,
        email=player.email,
        timezone=player.timezone or DEFAULT_PLAYER_TIMEZONE,
        aliases=player.sorted_aliases,
        created_at=as_aware(player.created_at or utcnow()),
    )


def normalize_email(raw: str | None) -> str:
    """Trim and lowercase an email address, validating its basic shape."""

    email = (raw or "").strip().lower()
    if not email or len(email) > _EMAIL_MAX or not _EMAIL_RE.match(email):
        raise HTTPException(
            status_code=HTTP_422,
            detail=f"{raw!r} is not a valid email address.",
        )
    return email


def _clean_name(raw: str | None, field: str) -> str:
    """Trim a display name / timezone and reject empty values."""

    value = (raw or "").strip()
    if not value:
        raise HTTPException(
            status_code=HTTP_422,
            detail=f"{field} must not be empty.",
        )
    if len(value) > _NAME_MAX:
        raise HTTPException(
            status_code=HTTP_422,
            detail=f"{field} must be at most {_NAME_MAX} characters.",
        )
    return value


def parse_uuid(raw: str) -> uuid.UUID:
    """Parse a path id, mapping a malformed UUID to the same 404 as "not found".

    ``Uuid(as_uuid=True)`` columns want a real ``uuid.UUID``; feeding a hand-edited
    URL string straight to ``db.get`` would raise instead of returning 404.
    """

    try:
        return uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found.") from exc


async def _get_player(db: AsyncSession, player_id: str) -> Player:
    """Load a player by id (path string) or raise a 404."""

    player = await db.get(Player, parse_uuid(player_id))
    if player is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found.")
    return player


async def _email_taken(db: AsyncSession, email: str, *, exclude_player_id: object | None = None) -> Player | None:
    """Return the other player already using ``email`` (case-insensitively), if any."""

    stmt = select(Player).where(sa.func.lower(Player.email) == email)
    if exclude_player_id is not None:
        stmt = stmt.where(Player.id != exclude_player_id)
    return await db.scalar(stmt)


async def _alias_owner(db: AsyncSession, alias_key: str) -> PlayerAlias | None:
    """Return the alias row already occupying ``alias_key``, if any."""

    return await db.scalar(select(PlayerAlias).where(PlayerAlias.alias == alias_key))


# --- routes -----------------------------------------------------------------


@router.get("", response_model=PlayerListResponse, summary="List the roster")
async def list_players(db: SessionDep) -> PlayerListResponse:
    """``GET /api/players`` → ``{"players": [Player]}``, sorted by display name."""

    players = list(await db.scalars(select(Player).order_by(sa.func.lower(Player.display_name), Player.display_name)))
    return PlayerListResponse(players=[player_out(player) for player in players])


@router.post(
    "",
    response_model=PlayerOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create a player",
)
async def create_player(payload: PlayerCreate, db: SessionDep) -> PlayerOut:
    """``POST /api/players`` → 201 ``Player``; 409 when the email is taken."""

    display_name = _clean_name(payload.display_name, "display_name")
    email = normalize_email(payload.email)
    timezone_name = (payload.timezone or "").strip() or None

    existing = await _email_taken(db, email)
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{email} is already on the roster as {existing.display_name}.",
        )

    player = Player(
        display_name=display_name,
        email=email,
        timezone=timezone_name or DEFAULT_PLAYER_TIMEZONE,
    )
    db.add(player)
    try:
        await db.flush()
    except IntegrityError as exc:  # concurrent insert of the same email
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{email} is already on the roster.",
        ) from exc

    await db.refresh(player)
    return player_out(player)


@router.patch("/{player_id}", response_model=PlayerOut, summary="Update a player")
async def update_player(player_id: str, payload: PlayerUpdate, db: SessionDep) -> PlayerOut:
    """``PATCH /api/players/{player_id}`` → 200 ``Player``; 409 duplicate email."""

    player = await _get_player(db, player_id)
    changes = payload.model_dump(exclude_unset=True)

    if "display_name" in changes and changes["display_name"] is not None:
        player.display_name = _clean_name(changes["display_name"], "display_name")
    if "email" in changes and changes["email"] is not None:
        email = normalize_email(changes["email"])
        other = await _email_taken(db, email, exclude_player_id=player.id)
        if other is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"{email} is already on the roster as {other.display_name}.",
            )
        player.email = email
    if "timezone" in changes and changes["timezone"] is not None:
        player.timezone = _clean_name(changes["timezone"], "timezone")

    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That email address is already on the roster.",
        ) from exc

    await db.refresh(player)
    return player_out(player)


@router.delete("/{player_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a player")
async def delete_player(player_id: str, db: SessionDep) -> None:
    """``DELETE /api/players/{player_id}`` → 204; aliases cascade (CONTRACT §3)."""

    player = await _get_player(db, player_id)
    await db.delete(player)
    await db.flush()


@router.post("/{player_id}/aliases", response_model=PlayerOut, summary="Add an alias")
async def add_alias(player_id: str, payload: AliasCreate, db: SessionDep) -> PlayerOut:
    """``POST /api/players/{player_id}/aliases`` → 200 ``Player``; 409 if taken."""

    player = await _get_player(db, player_id)

    typed = (payload.alias or "").strip()
    alias_key = normalize(typed)
    if not alias_key:
        raise HTTPException(
            status_code=HTTP_422,
            detail="An alias must contain at least one letter or digit.",
        )
    if len(typed) > _NAME_MAX:
        raise HTTPException(
            status_code=HTTP_422,
            detail=f"An alias must be at most {_NAME_MAX} characters.",
        )

    owner = await _alias_owner(db, alias_key)
    if owner is not None:
        if owner.player_id == player.id:
            detail = f"{typed} is already an alias for {player.display_name}."
        else:
            owner_player = await db.get(Player, owner.player_id)
            owner_name = owner_player.display_name if owner_player else "another player"
            detail = f"{typed} is already an alias for {owner_name}."
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    db.add(PlayerAlias(player_id=player.id, alias=alias_key, display_alias=typed))
    try:
        await db.flush()
    except IntegrityError as exc:  # concurrent insert of the same alias
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{typed} is already taken as an alias.",
        ) from exc

    await db.refresh(player)
    return player_out(player)


@router.delete(
    "/{player_id}/aliases/{alias}",
    response_model=PlayerOut,
    summary="Remove an alias",
)
async def remove_alias(player_id: str, alias: str, db: SessionDep) -> PlayerOut:
    """``DELETE /api/players/{player_id}/aliases/{alias}`` → 200 ``Player``; 404 if absent.

    ``alias`` is URL-quoted by the client; it is normalized here so the display
    spelling ("Lina R.") removes the same row as the normalized key ("lina r").
    """

    player = await _get_player(db, player_id)
    alias_key = normalize(alias)

    row = await db.scalar(
        select(PlayerAlias).where(
            PlayerAlias.player_id == player.id,
            PlayerAlias.alias == alias_key,
        )
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{alias} is not an alias for {player.display_name}.",
        )

    await db.delete(row)
    await db.flush()
    await db.refresh(player)
    return player_out(player)
