"""Shared pytest fixtures for the backend test suite.

Design (see ``docs/CONTRACT.md`` §7):

* The suite runs entirely on ``sqlite+aiosqlite`` — no Postgres, no network.
* ``get_session`` is overridden per test with a session bound to a fresh
  in-memory engine, so every test starts from an empty schema and the ``app.db``
  module-level engine is never used.
* Google Calendar / Gemini are monkeypatched by the individual test modules; no
  test performs real HTTP.
* The lifespan handler is *not* run: ``httpx.ASGITransport`` speaks ASGI directly
  without startup/shutdown, so ``create_app()``'s ``init_models()`` never touches a
  real database. The schema is created by the ``engine`` fixture instead.

Environment variables are set at import time, *before* ``app.config`` is first
imported, so the cached ``Settings`` instance (and ``app.db.engine``) are built
for SQLite. Tests that need different settings use the ``settings`` fixture,
which monkeypatches the environment and clears ``get_settings``' cache.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

# --- Test environment (must happen before importing ``app.*``) --------------
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["ALLOWED_EMAIL"] = "admin@test.local"
os.environ["SESSION_SECRET"] = "test-session-secret"
os.environ["GOOGLE_OAUTH_CLIENT_ID"] = ""
os.environ["GOOGLE_OAUTH_CLIENT_SECRET"] = ""
os.environ["GOOGLE_OAUTH_REDIRECT_URI"] = "http://localhost:8000/api/auth/google/callback"
os.environ["GOOGLE_CALENDAR_REFRESH_TOKEN"] = ""
os.environ["GOOGLE_CALENDAR_ID"] = "primary"
os.environ["GEMINI_API_KEY"] = ""
os.environ["GEMINI_MODEL"] = "gemini-2.0-flash"
os.environ["DEFAULT_TIMEZONE"] = "Asia/Manila"
os.environ["FRONTEND_ORIGIN"] = "http://localhost:5173"
os.environ["COOKIE_SECURE"] = "false"
os.environ["CORS_ALLOW_ORIGINS"] = "http://localhost:5173"

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from itsdangerous import URLSafeTimedSerializer  # noqa: E402
from sqlalchemy import event  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import models  # noqa: E402,F401  (registers tables on Base.metadata)
from app.config import Settings, get_settings  # noqa: E402
from app.db import Base, get_session  # noqa: E402
from app.models import Player, PlayerAlias  # noqa: E402

#: Email the tests authenticate as (matches ``ALLOWED_EMAIL`` above).
ADMIN_EMAIL = "admin@test.local"
#: A valid Google account that is *not* the allowed admin.
OTHER_EMAIL = "intruder@example.com"
#: Secret used for cookies when a test does not override ``SESSION_SECRET``.
TEST_SECRET = "test-session-secret"
#: Session cookie name (CONTRACT §4.5).
COOKIE_NAME = "pbsession"

#: Fixed reference instant for date-parsing tests: Tue 2024-11-05 10:00 +08:00.
REFERENCE = datetime(2024, 11, 5, 10, 0, tzinfo=timezone(timedelta(hours=8)))


# ---------------------------------------------------------------------------
# Clock determinism for signed cookies
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session", autouse=True)
def _frozen_signing_clock():
    """Pin ``itsdangerous``' signing clock for the whole session.

    The sandbox host clock occasionally reports a time years in the future for a
    brief moment. ``itsdangerous`` compares the signature timestamp with "now" in
    both directions, so a cookie minted during such a jump is rejected as
    ``SignatureExpired`` (negative age) by the very next request — the correct
    application behaviour, but a non-deterministic test failure: it surfaced as a
    random ``401 Not authenticated`` in roughly 1 run in 40.

    Freezing the signer's clock makes the signature age exactly ``0`` for both
    signing and verification, so the suite is deterministic. Nothing about the
    application is bypassed: tampering, wrong-secret and expiry tests still fail
    for their own reasons (the expiry test sets ``SESSION_MAX_AGE_SECONDS`` to a
    negative value, and age ``0 > -1`` still counts as expired).
    """

    from itsdangerous.timed import TimestampSigner

    frozen = int(time.time())
    original = TimestampSigner.get_timestamp

    def _get_timestamp(self) -> int:  # noqa: ANN001 - mirror the library signature
        return frozen

    TimestampSigner.get_timestamp = _get_timestamp  # type: ignore[method-assign]
    try:
        yield frozen
    finally:
        TimestampSigner.get_timestamp = original  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# Engine / session fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    """A fresh in-memory SQLite engine with the full schema created.

    ``StaticPool`` keeps every connection on the same in-memory database, and the
    ``PRAGMA foreign_keys`` listener restores ``ON DELETE CASCADE`` (SQLite leaves
    it off by default, unlike PostgreSQL).
    """

    sqlite_engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )

    @event.listens_for(sqlite_engine.sync_engine, "connect")
    def _fk_pragma(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    async with sqlite_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    try:
        yield sqlite_engine
    finally:
        await sqlite_engine.dispose()


@pytest_asyncio.fixture
async def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory bound to the per-test engine."""

    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


@pytest_asyncio.fixture
async def db_session(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """A plain session for seeding/inspecting rows inside a test."""

    async with session_factory() as session:
        yield session


# ---------------------------------------------------------------------------
# Settings override
# ---------------------------------------------------------------------------


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Settings]]:
    """Return a callable that applies env overrides and refreshes ``get_settings``.

    Usage::

        def test_x(settings):
            settings(GOOGLE_OAUTH_CLIENT_ID="cid", GEMINI_API_KEY="k")
            assert get_settings().GEMINI_API_KEY == "k"

    Every override is undone automatically at the end of the test.
    """

    def apply(**overrides: Any) -> Settings:
        for key, value in overrides.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, str(value))
        get_settings.cache_clear()
        return get_settings()

    yield apply
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# ASGI app / HTTP client fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def app(session_factory: async_sessionmaker[AsyncSession]) -> Any:
    """The FastAPI application with ``get_session`` bound to the test engine."""

    from app.main import create_app

    application = create_app()

    async def _override_get_session() -> AsyncIterator[AsyncSession]:
        # Mirrors app.db.get_session semantics: commit on success, roll back on
        # exception, always close.
        session = session_factory()
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    application.dependency_overrides[get_session] = _override_get_session
    return application


@pytest_asyncio.fixture
async def client(app: Any) -> AsyncIterator[httpx.AsyncClient]:
    """Unauthenticated HTTP client speaking ASGI directly to the app."""

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http_client:
        yield http_client


def make_session_cookie(email: str = ADMIN_EMAIL, secret: str = TEST_SECRET) -> str:
    """Sign a ``pbsession`` cookie value for ``email`` exactly like the app does."""

    return URLSafeTimedSerializer(secret).dumps({"email": email})


def set_session_cookie(http_client: httpx.AsyncClient, email: str = ADMIN_EMAIL, secret: str = TEST_SECRET) -> None:
    http_client.cookies.set(COOKIE_NAME, make_session_cookie(email, secret))


@pytest_asyncio.fixture
async def auth_client(client: httpx.AsyncClient) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client carrying a valid admin ``pbsession`` cookie."""

    set_session_cookie(client, ADMIN_EMAIL)
    yield client


# ---------------------------------------------------------------------------
# Data factories
# ---------------------------------------------------------------------------


async def create_player(
    session: AsyncSession,
    *,
    display_name: str = "Lina Reyes",
    email: str | None = None,
    timezone_name: str = "Asia/Manila",
    aliases: tuple[str, ...] = (),
) -> Player:
    """Insert one player (plus optional aliases) and return the ORM row."""

    from app.services.alias_resolution import normalize

    player = Player(
        display_name=display_name,
        email=(email or f"{display_name.split()[0].lower()}@example.com"),
        timezone=timezone_name,
    )
    session.add(player)
    await session.flush()
    for alias in aliases:
        session.add(
            PlayerAlias(
                player_id=player.id,
                alias=normalize(alias),
                display_alias=alias,
            )
        )
    await session.commit()
    await session.refresh(player)
    return player


@pytest.fixture
def player_factory(session_factory: async_sessionmaker[AsyncSession]) -> Callable[..., Awaitable[Player]]:
    """Json-style factory usable from async tests: ``await player_factory(...)``."""

    async def factory(**kwargs: Any) -> Player:
        async with session_factory() as session:
            return await create_player(session, **kwargs)

    return factory


def new_uuid() -> uuid.UUID:
    return uuid.uuid4()
