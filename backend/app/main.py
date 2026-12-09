"""FastAPI application factory and router wiring.

Normative reference: ``docs/CONTRACT.md`` §4 (base path ``/api``), §4.5 (CORS),
§1 (no migrations — schema is created on startup).

Run with::

    cd backend && uvicorn app.main:app --reload --port 8000

Route ownership
---------------
Every API route lives in ``app/routers/*`` (``auth``, ``players``, ``sessions``).
Those modules define ``router = APIRouter(...)``. They may carry their own
``/api/...`` prefix or a bare one, so :func:`_api_prefix_for` mounts each router
at the canonical path without doubling it either way.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import get_settings
from .db import dispose_engine, init_models
from .routers import auth as auth_routes
from .routers import players as players_routes
from .routers import sessions as sessions_routes

logger = logging.getLogger(__name__)

__all__ = ["app", "create_app"]

API_PREFIX: Final[str] = "/api"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Create the schema before serving traffic, dispose the pool on shutdown."""

    await init_models()
    try:
        yield
    finally:
        await dispose_engine()


def _api_prefix_for(router: object, default_prefix: str) -> str:
    """Prefix to pass to ``include_router`` so every route lands under ``/api``.

    * router already declares an ``/api...`` prefix → include as-is
    * router's own paths already start with ``/api`` → include as-is
    * router has a non-``/api`` prefix (e.g. ``/players``) → mount under ``/api``
    * router has no prefix at all → use ``default_prefix`` (e.g. ``/api/auth``)
    """

    own_prefix = str(getattr(router, "prefix", "") or "")
    if own_prefix.startswith(API_PREFIX):
        return ""

    paths = [str(getattr(route, "path", "") or "") for route in getattr(router, "routes", [])]
    if any(path == API_PREFIX or path.startswith(f"{API_PREFIX}/") for path in paths):
        return ""

    if own_prefix.startswith("/"):
        return API_PREFIX

    return default_prefix


def _mount(app: FastAPI, router: object, default_prefix: str, tag: str) -> None:
    prefix = _api_prefix_for(router, default_prefix)
    app.include_router(router, prefix=prefix, tags=[tag])  # type: ignore[arg-type]
    logger.debug("mounted %s router (own prefix %r, mount prefix %r)", tag, getattr(router, "prefix", ""), prefix)


def create_app() -> FastAPI:
    """Build and configure the FastAPI application."""

    settings = get_settings()

    app = FastAPI(
        title="Pickleball Sync API",
        version="0.1.0",
        description="Turn Messenger chat text into pickleball sessions and Google Calendar invites.",
        lifespan=lifespan,
    )

    # CORS for the Vite dev server (CONTRACT §4.5).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allow_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get(f"{API_PREFIX}/health", tags=["health"])
    async def health() -> dict[str, str]:
        """Liveness probe — intentionally dependency-free and unauthenticated."""

        return {"status": "ok"}

    _mount(app, auth_routes.router, f"{API_PREFIX}/auth", "auth")
    _mount(app, players_routes.router, f"{API_PREFIX}/players", "players")
    _mount(app, sessions_routes.router, f"{API_PREFIX}/sessions", "sessions")

    return app


app = create_app()
