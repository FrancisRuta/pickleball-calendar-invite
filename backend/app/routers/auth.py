"""Google OAuth (single-user) authentication routes.

Normative reference: ``docs/CONTRACT.md`` §4.5 (auth model) and §4.3 (endpoint
table). This router owns only the four HTTP endpoints; the cookie signing, the
``require_admin`` guard and the Google ``httpx`` calls live in ``app.auth``.

Endpoints
---------
``GET  /api/auth/google/login``    307 → Google consent screen
``GET  /api/auth/google/callback`` 307 → ``FRONTEND_ORIGIN`` (sets ``pbsession``)
``GET  /api/auth/me``              200 ``{"authenticated": bool, "email": str | null}``
``POST /api/auth/logout``          204, clears the cookie

CSRF/state: the consent URL carries a random ``state`` which is mirrored into a
short-lived, signed, http-only cookie. The callback only issues a session cookie
when the two match, so a replayed or forged callback cannot mint a session.
"""

from __future__ import annotations

import logging
import secrets
from typing import Final

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from ..auth import (
    STATE_COOKIE_NAME,
    NotConfiguredError,
    build_authorize_url,
    clear_session_cookie,
    fetch_user_email,
    issue_session_cookie,
    new_state_token,
    read_session_email,
)
from ..config import get_settings
from ..schemas import AuthMe

__all__ = ["router"]

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

#: Cookie holding the signed OAuth ``state`` between ``login`` and ``callback``;
#: the name itself is owned by :mod:`app.auth` (``pbstate``).
#: The user has ten minutes to finish the Google consent screen.
STATE_MAX_AGE_SECONDS: Final[int] = 600
_STATE_SALT: Final[str] = "pickleball-oauth-state"


def _state_serializer() -> URLSafeTimedSerializer:
    """Serializer for the ``state`` cookie, salted apart from the session cookie.

    Built per call (not module import) so a test that monkeypatches
    ``SESSION_SECRET`` immediately gets a serializer with the new secret.
    """

    return URLSafeTimedSerializer(get_settings().SESSION_SECRET, salt=_STATE_SALT)


def _redirect(url: str) -> RedirectResponse:
    """307 redirect, matching CONTRACT §4.3."""

    return RedirectResponse(url=url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/google/login", summary="Start the Google OAuth consent flow")
async def google_login() -> RedirectResponse:
    """Redirect (307) to Google's consent screen with a fresh signed ``state``."""

    settings = get_settings()
    state = new_state_token()

    try:
        authorize_url = build_authorize_url(state)
    except NotConfiguredError as exc:
        # Empty GOOGLE_OAUTH_CLIENT_ID/SECRET must surface as a clear 503, never a
        # traceback (CONTRACT §2).
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Google OAuth is not configured. Set GOOGLE_OAUTH_CLIENT_ID and "
                "GOOGLE_OAUTH_CLIENT_SECRET in backend/.env."
            ),
        ) from exc

    response = _redirect(authorize_url)
    response.set_cookie(
        key=STATE_COOKIE_NAME,
        value=_state_serializer().dumps(state),
        max_age=STATE_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.COOKIE_SECURE,
        path="/",
    )
    return response


@router.get("/google/callback", summary="Finish the Google OAuth flow")
async def google_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """Verify ``state``, exchange ``code`` for the user's email, gate on ALLOWED_EMAIL."""

    settings = get_settings()

    # Google redirects back with ?error=access_denied when the user cancels.
    if error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Google authorization was not completed ({error}).",
        )

    stored_state = request.cookies.get(STATE_COOKIE_NAME)
    if not state or not stored_state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth state is missing. Start again from /api/auth/google/login.",
        )
    try:
        expected_state = _state_serializer().loads(stored_state, max_age=STATE_MAX_AGE_SECONDS)
    except SignatureExpired as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The sign-in attempt expired. Please connect Google again.",
        ) from exc
    except BadSignature as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth state could not be verified. Start again from /api/auth/google/login.",
        ) from exc
    if not isinstance(expected_state, str) or not secrets.compare_digest(expected_state, state):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth state mismatch. Start again from /api/auth/google/login.",
        )

    if not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google did not return an authorization code.",
        )

    try:
        email = await fetch_user_email(code)
    except NotConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Google OAuth is not configured. Set GOOGLE_OAUTH_CLIENT_ID and "
                "GOOGLE_OAUTH_CLIENT_SECRET in backend/.env."
            ),
        ) from exc
    except httpx.HTTPError as exc:  # upstream token/userinfo failure
        logger.warning("Google OAuth exchange failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not verify your Google account with Google. Please try again.",
        ) from exc

    email = (email or "").strip()
    if not email:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Google did not return an email address for this account.",
        )

    if not settings.ALLOWED_EMAIL or email.casefold() != settings.ALLOWED_EMAIL.casefold():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"{email} is not allowed to use this app. "
                "Sign in with the ALLOWED_EMAIL account configured on the server."
            ),
        )

    response = _redirect(settings.FRONTEND_ORIGIN or "/")
    issue_session_cookie(response, email)
    response.delete_cookie(STATE_COOKIE_NAME, path="/")
    return response


@router.get("/me", response_model=AuthMe, summary="Current admin session (never 401)")
async def auth_me(request: Request) -> AuthMe:
    """Report the current session; always 200 so the UI can gate on it."""

    settings = get_settings()
    email = read_session_email(request)
    if not email:
        return AuthMe(authenticated=False, email=None)
    if not settings.ALLOWED_EMAIL or email.casefold() != settings.ALLOWED_EMAIL.casefold():
        # A validly signed cookie for the *wrong* account is not an admin session.
        return AuthMe(authenticated=False, email=None)
    return AuthMe(authenticated=True, email=email)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, summary="Clear the session cookie")
async def logout() -> Response:
    """Clear the ``pbsession`` cookie. Idempotent; never requires a session."""

    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_session_cookie(response)
    return response
