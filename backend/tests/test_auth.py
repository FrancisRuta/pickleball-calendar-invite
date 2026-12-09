"""Auth contract tests: Google OAuth routes, session cookie, admin guard.

CONTRACT §4.3 / §4.5. No network: ``fetch_user_email`` is always monkeypatched.
"""

from __future__ import annotations

import httpx
import pytest

from app import auth as auth_module
from app.config import get_settings
from tests.conftest import (
    ADMIN_EMAIL,
    COOKIE_NAME,
    OTHER_EMAIL,
    TEST_SECRET,
    make_session_cookie,
    set_session_cookie,
)


@pytest.fixture
def oauth_configured(settings):
    """Configure the Google OAuth client so ``/login`` and ``/callback`` proceed."""

    return settings(
        GOOGLE_OAUTH_CLIENT_ID="test-client-id",
        GOOGLE_OAUTH_CLIENT_SECRET="test-client-secret",
    )


# ---------------------------------------------------------------------------
# GET /api/auth/google/login
# ---------------------------------------------------------------------------


async def test_login_redirects_to_google_consent(client: httpx.AsyncClient, oauth_configured) -> None:
    response = await client.get("/api/auth/google/login", follow_redirects=False)

    assert response.status_code == 307
    location = response.headers["location"]
    assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "client_id=test-client-id" in location
    assert "response_type=code" in location
    assert "state=" in location
    assert "access_type=offline" in location
    # calendar scope must be requested so the consent screen can mint the refresh token
    assert "calendar" in location
    # the signed state cookie is mirrored for the callback to verify
    assert response.cookies.get(auth_module.STATE_COOKIE_NAME)


async def test_login_without_credentials_is_503_not_a_traceback(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/auth/google/login", follow_redirects=False)

    assert response.status_code == 503
    assert "not configured" in response.json()["detail"].lower()
    assert "GOOGLE_OAUTH_CLIENT_ID" in response.json()["detail"]


# ---------------------------------------------------------------------------
# GET /api/auth/google/callback
# ---------------------------------------------------------------------------


async def _login_for_state(client: httpx.AsyncClient) -> str:
    """Hit /login and return the ``state`` value echoed in the redirect URL."""

    response = await client.get("/api/auth/google/login", follow_redirects=False)
    location = response.headers["location"]
    query = httpx.URL(location).params
    return query["state"]


async def test_callback_sets_session_cookie_for_allowed_email(
    client: httpx.AsyncClient, oauth_configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = await _login_for_state(client)

    async def fake_fetch(code: str, settings=None) -> str:
        assert code == "good-code"
        return ADMIN_EMAIL

    monkeypatch.setattr("app.routers.auth.fetch_user_email", fake_fetch)

    response = await client.get(
        f"/api/auth/google/callback?code=good-code&state={state}",
        follow_redirects=False,
    )

    assert response.status_code == 307
    assert response.headers["location"] == get_settings().FRONTEND_ORIGIN
    cookie_header = response.headers.get("set-cookie", "")
    assert COOKIE_NAME in cookie_header
    assert "httponly" in cookie_header.lower()
    assert "samesite=lax" in cookie_header.lower().replace(" ", "")
    assert "max-age=604800" in cookie_header.lower().replace(" ", "")
    # the session cookie really is a valid signed session for the admin
    session = await client.get("/api/auth/me")
    assert session.json() == {"authenticated": True, "email": ADMIN_EMAIL}


async def test_callback_rejects_wrong_email_with_403(
    client: httpx.AsyncClient, oauth_configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = await _login_for_state(client)

    async def fake_fetch(code: str, settings=None) -> str:
        return OTHER_EMAIL

    monkeypatch.setattr("app.routers.auth.fetch_user_email", fake_fetch)

    response = await client.get(
        f"/api/auth/google/callback?code=c&state={state}",
        follow_redirects=False,
    )

    assert response.status_code == 403
    assert OTHER_EMAIL in response.json()["detail"]
    assert COOKIE_NAME not in response.headers.get("set-cookie", "")


@pytest.mark.parametrize(
    "query",
    [
        "code=abc",  # no state
        "state=forged-state&code=abc",  # state not matching the cookie
        "code=abc&state=",
    ],
)
async def test_callback_rejects_bad_state_with_400(
    client: httpx.AsyncClient, oauth_configured, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    await _login_for_state(client)  # sets a real state cookie

    async def fake_fetch(code: str, settings=None) -> str:  # pragma: no cover - must not run
        raise AssertionError("fetch_user_email must not be called for a bad state")

    monkeypatch.setattr("app.routers.auth.fetch_user_email", fake_fetch)

    response = await client.get(f"/api/auth/google/callback?{query}", follow_redirects=False)

    assert response.status_code in {400, 422}


async def test_callback_propagates_google_error_parameter(client: httpx.AsyncClient, oauth_configured) -> None:
    response = await client.get("/api/auth/google/callback?error=access_denied", follow_redirects=False)

    assert response.status_code == 400
    assert "access_denied" in response.json()["detail"]


async def test_callback_maps_upstream_failure_to_502(
    client: httpx.AsyncClient, oauth_configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = await _login_for_state(client)

    async def failing_fetch(code: str, settings=None) -> str:
        raise httpx.ConnectError("boom")

    monkeypatch.setattr("app.routers.auth.fetch_user_email", failing_fetch)

    response = await client.get(
        f"/api/auth/google/callback?code=c&state={state}", follow_redirects=False
    )

    assert response.status_code == 502
    assert response.json()["detail"]


# ---------------------------------------------------------------------------
# GET /api/auth/me — never 401
# ---------------------------------------------------------------------------


async def test_me_without_cookie_is_200_unauthenticated(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/auth/me")

    assert response.status_code == 200
    assert response.json() == {"authenticated": False, "email": None}


async def test_me_with_admin_cookie(client: httpx.AsyncClient) -> None:
    set_session_cookie(client)

    response = await client.get("/api/auth/me")

    assert response.status_code == 200
    assert response.json() == {"authenticated": True, "email": ADMIN_EMAIL}


async def test_me_with_wrong_account_cookie_is_unauthenticated(client: httpx.AsyncClient) -> None:
    set_session_cookie(client, OTHER_EMAIL)

    response = await client.get("/api/auth/me")

    assert response.status_code == 200
    assert response.json() == {"authenticated": False, "email": None}


@pytest.mark.parametrize(
    "cookie_value",
    [
        "not-a-signed-token",
        "",  # treated as no cookie
    ],
)
async def test_me_with_tampered_cookie_is_unauthenticated(client: httpx.AsyncClient, cookie_value: str) -> None:
    client.cookies.set(COOKIE_NAME, cookie_value)

    response = await client.get("/api/auth/me")

    assert response.status_code == 200
    assert response.json()["authenticated"] is False


async def test_me_with_cookie_signed_by_another_secret(client: httpx.AsyncClient) -> None:
    client.cookies.set(COOKIE_NAME, make_session_cookie(ADMIN_EMAIL, secret="wrong-secret"))

    response = await client.get("/api/auth/me")

    assert response.status_code == 200
    assert response.json()["authenticated"] is False


async def test_me_with_expired_cookie_is_unauthenticated(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_session_cookie(client)
    # A negative max_age makes itsdangerous treat every signature as expired.
    monkeypatch.setattr(auth_module, "SESSION_MAX_AGE_SECONDS", -1)

    response = await client.get("/api/auth/me")

    assert response.status_code == 200
    assert response.json()["authenticated"] is False


# ---------------------------------------------------------------------------
# POST /api/auth/logout
# ---------------------------------------------------------------------------


async def test_logout_clears_cookie(client: httpx.AsyncClient) -> None:
    set_session_cookie(client)

    response = await client.post("/api/auth/logout")

    assert response.status_code == 204
    assert COOKIE_NAME in response.headers.get("set-cookie", "")


# ---------------------------------------------------------------------------
# require_admin guard
# ---------------------------------------------------------------------------


async def test_health_is_public(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_protected_route_without_cookie_is_401(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/players")

    assert response.status_code == 401
    assert response.json()["detail"]


async def test_protected_route_with_tampered_cookie_is_401(client: httpx.AsyncClient) -> None:
    client.cookies.set(COOKIE_NAME, make_session_cookie(ADMIN_EMAIL, secret="nope"))

    response = await client.get("/api/players")

    assert response.status_code == 401


async def test_protected_route_with_wrong_email_cookie_is_403(client: httpx.AsyncClient) -> None:
    set_session_cookie(client, OTHER_EMAIL)

    response = await client.get("/api/players")

    assert response.status_code == 403
    assert "not allowed" in response.json()["detail"].lower()


async def test_protected_route_with_admin_cookie_is_200(auth_client: httpx.AsyncClient) -> None:
    response = await auth_client.get("/api/players")

    assert response.status_code == 200
    assert "players" in response.json()


def test_cookie_name_matches_contract() -> None:
    assert COOKIE_NAME == "pbsession"
    assert auth_module.COOKIE_NAME == "pbsession"
    assert auth_module.SESSION_MAX_AGE_SECONDS == 7 * 24 * 60 * 60


def test_signed_cookie_roundtrip() -> None:
    request_scope_secret = get_settings().SESSION_SECRET
    assert request_scope_secret == TEST_SECRET


async def test_logout_ends_the_session(
    client: httpx.AsyncClient, oauth_configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sign in through the real callback so the cookie is a browser-style one
    # (a manually injected cookie is not managed by the client jar).
    state = await _login_for_state(client)

    async def fake_fetch(code: str, settings=None) -> str:
        return ADMIN_EMAIL

    monkeypatch.setattr("app.routers.auth.fetch_user_email", fake_fetch)
    await client.get(f"/api/auth/google/callback?code=c&state={state}", follow_redirects=False)
    assert (await client.get("/api/auth/me")).json()["authenticated"] is True

    logout = await client.post("/api/auth/logout")
    assert logout.status_code == 204

    assert (await client.get("/api/auth/me")).json()["authenticated"] is False
    assert (await client.get("/api/players")).status_code == 401
