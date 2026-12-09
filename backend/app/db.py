"""Database engine, session factory and FastAPI session dependency.

See ``docs/CONTRACT.md`` §3. No migrations: :func:`init_models` runs
``Base.metadata.create_all()`` on application startup (documented in the README).

Both drivers used by this project work through exactly the same code path:

* production — ``postgresql+asyncpg://…``
* tests — ``sqlite+aiosqlite:///:memory:``

SQLite gets a couple of extra knobs (no connection pool for in-memory databases,
``StaticPool`` so every session sees the same in-memory schema).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import StaticPool

from .config import get_settings

__all__ = [
    "Base",
    "SessionLocal",
    "engine",
    "dispose_engine",
    "get_session",
    "init_models",
    "session_scope",
]

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """Declarative base shared by every ORM model."""


def _is_sqlite(url: str) -> bool:
    return url.startswith("sqlite")


def _is_memory_sqlite(url: str) -> bool:
    return _is_sqlite(url) and (":memory:" in url or url.endswith("sqlite+aiosqlite://"))


def _create_engine() -> AsyncEngine:
    """Build the async engine for ``settings.DATABASE_URL``."""

    database_url = get_settings().DATABASE_URL
    kwargs: dict[str, object] = {"future": True, "echo": False}

    if _is_sqlite(database_url):
        # aiosqlite runs in a worker thread; disable pool recycling semantics
        # that do not apply and keep one shared connection for :memory:.
        kwargs["connect_args"] = {"check_same_thread": False}
        if _is_memory_sqlite(database_url):
            kwargs["poolclass"] = StaticPool
        else:
            kwargs["pool_pre_ping"] = True
    else:
        kwargs["pool_pre_ping"] = True

    return create_async_engine(database_url, **kwargs)


#: Process-wide async engine. ``expire_on_commit=False`` below means ORM objects
#: stay usable after the request's commit, which the routers rely on when they
#: serialize a freshly created row.
engine: AsyncEngine = _create_engine()

#: Async session factory. Named ``SessionLocal`` to mirror the classic sync name.
SessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a request-scoped session.

    Commits on success, rolls back when the endpoint raises, and always closes.
    """

    session = SessionLocal()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Same semantics as :func:`get_session`, for code that is not a request handler."""

    session = SessionLocal()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


async def init_models() -> None:
    """Create every table declared on :class:`Base` (idempotent)."""

    # Import the models module for its side effect of registering tables on Base.
    from . import models  # noqa: F401  (imported for metadata registration)

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    logger.info("database schema ready (%s)", engine.dialect.name)


async def dispose_engine() -> None:
    """Close pooled connections (used on shutdown and by tests)."""

    await engine.dispose()


def _enable_sqlite_foreign_keys() -> None:
    """Turn on ``PRAGMA foreign_keys`` so ON DELETE CASCADE works under SQLite.

    PostgreSQL enforces foreign keys unconditionally; SQLite does not unless the
    pragma is set per connection.
    """

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:  # pragma: no cover - driver glue
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()


if _is_sqlite(get_settings().DATABASE_URL):
    _enable_sqlite_foreign_keys()
