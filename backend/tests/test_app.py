"""Application wiring tests: route mounting, CORS, health and OpenAPI.

CONTRACT §4 (base path ``/api``), §4.5 (CORS with credentials) and §1 (routers
mounted without doubling the prefix).
"""

from __future__ import annotations

import httpx

from app.config import get_settings


async def test_health_is_dependency_free(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_every_api_route_lives_under_the_api_prefix(app) -> None:
    # FastAPI 0.166 mounts routers lazily, so the advertised paths come from the
    # OpenAPI document rather than from ``app.routes`` (whose entries are
    # ``_IncludedRouter`` wrappers without a ``path``).
    paths = set(app.openapi()["paths"])

    assert paths, "the OpenAPI document advertised no paths"
    assert all(path.startswith("/api/") for path in paths), paths


def test_contract_routes_are_mounted(app) -> None:
    paths = set(app.openapi()["paths"])

    assert {
        "/api/auth/google/login",
        "/api/auth/google/callback",
        "/api/auth/me",
        "/api/auth/logout",
        "/api/players",
        "/api/players/{player_id}",
        "/api/players/{player_id}/aliases",
        "/api/players/{player_id}/aliases/{alias}",
        "/api/sessions/parse",
        "/api/sessions",
        "/api/sessions/{session_id}",
    } <= paths


async def test_cors_allows_the_configured_frontend_origin(client: httpx.AsyncClient) -> None:
    origin = get_settings().cors_allow_origins_list[0]

    response = await client.get("/api/health", headers={"Origin": origin})

    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == origin
    assert response.headers.get("access-control-allow-credentials") == "true"


async def test_cors_preflight_for_a_mutating_request(client: httpx.AsyncClient) -> None:
    origin = get_settings().cors_allow_origins_list[0]

    response = await client.options(
        "/api/sessions",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )

    assert response.status_code in {200, 204}
    assert response.headers.get("access-control-allow-origin") == origin
    assert "POST" in response.headers.get("access-control-allow-methods", "")


async def test_unknown_api_path_is_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/does-not-exist")

    assert response.status_code == 404


def test_openapi_schema_builds(app) -> None:
    # A broken response_model would raise here rather than at request time.
    schema = app.openapi()

    assert schema["info"]["title"] == "Pickleball Sync API"
    assert "/api/sessions/parse" in schema["paths"]
    assert "/api/players" in schema["paths"]
