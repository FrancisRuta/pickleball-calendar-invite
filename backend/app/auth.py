"""Single-user auth: Google OAuth 2.0 + a signed session cookie.

Normative reference: ``docs/CONTRACT.md`` §1 (hand-rolled ``httpx`` flow, no
authlib), §4.3 (auth endpoints) and §4.5 (cookie + dependency contract).

Session cookie
--------------
* name :data:`COOKIE_NAME` (``pbsession``)
* value ``URLSafeTimedSerializer(SESSION_SECRET).dumps({"email": …})``
* ``max_age`` 7 days, ``httponly``, ``samesite="lax"``, ``secure=COOKIE_SECURE``,
  ``path="/"``

Authorization is a single email check: only ``settings.ALLOWED_EMAIL`` gets in.
Missing/invalid/expired credentials are ``401``; a valid cookie for the wrong
email is ``403``.

Nothing in this module touches the network at import time, and missing Google
credentials raise :class:`NotConfiguredError` **when a call is attempted** (the
routers map that to ``503``), never a startup traceback.
"""

from __future__ import annotations

import logging
import secrets
from typing import Annotated, Any, Final
from urllib.parse import urlencode

import httpx
from fastapi import Depends, HTTPException, Request, Response, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .config import Settings, get_settings

logger = logging.getLogger(__name__)

__all__ = [
    "COOKIE_NAME",
    "GOOGLE_AUTHORIZE_URL",
    "GOOGLE_SCOPES",
    "GOOGLE_TOKEN_URL",
    "GOOGLE_USERINFO_URL",
    "NotConfiguredError",
    "SESSION_MAX_AGE_SECONDS",
    "STATE_COOKIE_NAME",
    "build_authorize_url",
    "clear_session_cookie",
    "fetch_user_email",
    "google_oauth_configured",
    "issue_session_cookie",
    "new_state_token",
    "read_session_email",
    "require_admin",
]

#: Session cookie name (CONTRACT §4.5).
COOKIE_NAME: Final[str] = "pbsession"

#: Short-lived cookie holding the OAuth ``state`` between /login and /callback.
STATE_COOKIE_NAME: Final[str] = "pbstate"

#: 7 days (CONTRACT §4.5).
SESSION_MAX_AGE_SECONDS: Final[int] = 7 * 24 * 60 * 60

GOOGLE_AUTHORIZE_URL: Final[str] = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL: Final[str] = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL: Final[str] = "https://www.googleapis.com/oauth2/v2/userinfo"

#: Login scopes. The calendar scope is requested too so the consent screen can
#: mint the long-lived refresh token the sync service needs (CONTRACT §1).
GOOGLE_SCOPES: Final[tuple[str, ...]] = (
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/calendar",
)

#: Upstream HTTP timeout for the two Google calls.
_HTTP_TIMEOUT_SECONDS: Final[float] = 10.0


class NotConfiguredError(RuntimeError):
    """Raised when a Google integration is used without credentials configured.

    Routers should catch this and answer ``503`` (CONTRACT §4 error table).
    """

    def __init__(self, message: str = "Google OAuth is not configured", *, missing: list[str] | None = None) -> None:
        super().__init__(message)
        self.missing: list[str] = list(missing or [])

    @property
    def detail(self) -> str:
        """Human-readable explanation safe to surface via a ``503`` ``detail``."""

        return str(self)


# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------


def google_oauth_configured(settings: Settings | None = None) -> bool:
    """True when both the OAuth client id and secret are present."""

    resolved = settings or get_settings()
    return bool(resolved.GOOGLE_OAUTH_CLIENT_ID and resolved.GOOGLE_OAUTH_CLIENT_SECRET)


def _require_oauth_settings(settings: Settings) -> tuple[str, str, str]:
    """Return ``(client_id, client_secret, redirect_uri)`` or raise ``NotConfiguredError``."""

    missing = [
        name
        for name in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET")
        if not getattr(settings, name, "")
    ]
    if missing:
        raise NotConfiguredError(
            "Google OAuth is not configured: set " + ", ".join(missing) + " in backend/.env",
            missing=missing,
        )
    return (
        settings.GOOGLE_OAUTH_CLIENT_ID,
        settings.GOOGLE_OAUTH_CLIENT_SECRET,
        settings.GOOGLE_OAUTH_REDIRECT_URI,
    )


# ---------------------------------------------------------------------------
# Cookie signing
# ---------------------------------------------------------------------------


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    """Signer for the session cookie payload (CONTRACT §4.5)."""

    return URLSafeTimedSerializer(settings.SESSION_SECRET)


def issue_session_cookie(response: Response, email: str, settings: Settings | None = None) -> str:
    """Sign ``{"email": email}`` into the session cookie and return the raw token."""

    resolved = settings or get_settings()
    token = _serializer(resolved).dumps({"email": email})
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=resolved.COOKIE_SECURE,
        path="/",
    )
    return token


def clear_session_cookie(response: Response, settings: Settings | None = None) -> None:
    """Expire the session cookie (logout, or a failed email check)."""

    resolved = settings or get_settings()
    response.delete_cookie(
        key=COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=resolved.COOKIE_SECURE,
    )


def read_session_email(request: Request, settings: Settings | None = None) -> str | None:
    """Return the email inside a valid session cookie, or ``None``.

    Never raises: a tampered, expired or absent cookie is simply "not
    authenticated". ``GET /api/auth/me`` uses this to answer ``200`` with
    ``authenticated: false`` instead of ``401``.
    """

    resolved = settings or get_settings()
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    try:
        payload: Any = _serializer(resolved).loads(token, max_age=SESSION_MAX_AGE_SECONDS)
    except SignatureExpired:
        logger.debug("session cookie expired")
        return None
    except (BadSignature, ValueError, TypeError):
        logger.debug("session cookie failed signature verification")
        return None
    if not isinstance(payload, dict):
        return None
    email = payload.get("email")
    if not isinstance(email, str) or not email.strip():
        return None
    return email.strip()


# ---------------------------------------------------------------------------
# Dependency used by every protected router
# ---------------------------------------------------------------------------


async def require_admin(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> str:
    """FastAPI dependency: ``401`` unless a valid admin session cookie is present.

    ``401`` — cookie missing, tampered with, or expired (re-authenticate).
    ``403`` — valid cookie, but the email is not ``settings.ALLOWED_EMAIL``.
    """

    email = read_session_email(request, settings)
    if not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated. Sign in with Google to continue.",
            headers={"WWW-Authenticate": "Cookie"},
        )
    allowed = (settings.ALLOWED_EMAIL or "").strip()
    if not allowed or email.strip().casefold() != allowed.casefold():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This Google account is not allowed to access Pickleball Sync.",
        )
    return email


# ---------------------------------------------------------------------------
# Google OAuth helpers
# ---------------------------------------------------------------------------


def new_state_token() -> str:
    """Opaque CSRF ``state`` value for the authorize redirect."""

    return secrets.token_urlsafe(24)


def build_authorize_url(state: str, settings: Settings | None = None) -> str:
    """Build the Google consent URL for ``GET /api/auth/google/login``.

    Raises :class:`NotConfiguredError` when the OAuth client is not configured so
    the router can answer ``503`` instead of redirecting to a broken page.
    """

    resolved = settings or get_settings()
    client_id, _client_secret, redirect_uri = _require_oauth_settings(resolved)
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(GOOGLE_SCOPES),
            "state": state,
            # ``offline`` + ``consent`` make Google hand back a refresh token,
            # which is what the Calendar sync service stores in its env.
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent",
        }
    )
    return f"{GOOGLE_AUTHORIZE_URL}?{query}"


async def fetch_user_email(code: str, settings: Settings | None = None) -> str:
    """Exchange an authorization ``code`` and return the account's email address.

    Two upstream calls: the token endpoint, then the OpenID userinfo endpoint
    (no JWT decoding, per CONTRACT §1).

    Raises
    ------
    NotConfiguredError
        OAuth client id/secret missing → routers answer ``503``.
    HTTPException(502)
        Google rejected the exchange or the userinfo response was unusable →
        routers let it propagate so the frontend can show ``detail``.
    """

    resolved = settings or get_settings()
    client_id, client_secret, redirect_uri = _require_oauth_settings(resolved)

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        try:
            token_response = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:  # network/DNS/timeout
            logger.warning("Google token exchange failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Could not reach Google's token endpoint: {exc}",
            ) from exc

        if token_response.status_code >= 400:
            logger.warning("Google token exchange rejected (%s): %s", token_response.status_code, token_response.text[:500])
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Google rejected the OAuth code exchange (HTTP {token_response.status_code}).",
            )

        try:
            token_payload = token_response.json()
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Google returned a non-JSON token response.",
            ) from exc

        access_token = token_payload.get("access_token") if isinstance(token_payload, dict) else None
        if not isinstance(access_token, str) or not access_token:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Google token response did not include an access token.",
            )

        try:
            userinfo_response = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            logger.warning("Google userinfo request failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Could not reach Google's userinfo endpoint: {exc}",
            ) from exc

    if userinfo_response.status_code >= 400:
        logger.warning("Google userinfo rejected (%s): %s", userinfo_response.status_code, userinfo_response.text[:500])
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Google userinfo request failed (HTTP {userinfo_response.status_code}).",
        )

    try:
        userinfo = userinfo_response.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Google returned a non-JSON userinfo response.",
        ) from exc

    email = userinfo.get("email") if isinstance(userinfo, dict) else None
    if not isinstance(email, str) or not email.strip():
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Google account did not expose an email address.",
        )
    return email.strip()
