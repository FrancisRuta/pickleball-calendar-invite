#!/usr/bin/env python3
"""One-shot Google OAuth helper: obtain a long-lived Calendar refresh token.

This is a standalone, stdlib-only utility for the single-user Pickleball Sync
setup. It performs the OAuth 2.0 "installed app / loopback" flow by hand:

  1. spins up a short-lived local HTTP server on
         http://localhost:8765/
     used as the OAuth redirect URI,
  2. prints the Google consent URL and waits for exactly one redirect,
  3. exchanges the returned ``code`` at
         https://oauth2.googleapis.com/token
     (``grant_type=authorization_code``),
  4. prints the resulting ``refresh_token`` so you can paste it into
     ``GOOGLE_CALENDAR_REFRESH_TOKEN`` in ``backend/.env``.

The requested scope is
    https://www.googleapis.com/auth/calendar.events
(create / read / update / delete events on the calendars the account can edit).

Prerequisites
-------------
* Create an OAuth client of type "Desktop app" (or "Web application") in Google
  Cloud Console and add the redirect URI **http://localhost:8765/** to its
  "Authorized redirect URIs" list. The exact string matters — it must match
  byte-for-byte, including the trailing slash.
* Provide the client credentials either through the environment
  (``GOOGLE_OAUTH_CLIENT_ID`` / ``GOOGLE_OAUTH_CLIENT_SECRET``, the same names the
  backend uses) or with ``--client-id`` / ``--client-secret``.

Usage
-----
    export GOOGLE_OAUTH_CLIENT_ID=...apps.googleusercontent.com
    export GOOGLE_OAUTH_CLIENT_SECRET=...
    python3 scripts/google_oauth_setup.py

    # or explicitly:
    python3 scripts/google_oauth_setup.py --client-id ID --client-secret SECRET

    python3 scripts/google_oauth_setup.py --help

Note: a ``refresh_token`` is only returned when the consent screen actually
issues one. This script always sends ``access_type=offline`` and
``prompt=consent`` to force that; if you still get none, revoke the app's access
at https://myaccount.google.com/permissions and run it again.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

# --- Fixed OAuth configuration ------------------------------------------------

REDIRECT_URI = "http://localhost:8765/"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REDIRECT_HOST = "localhost"
REDIRECT_PORT = 8765

SUCCESS_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Pickleball Sync — OAuth complete</title></head>
<body style="font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;line-height:1.5">
<h1>Authorization received</h1>
<p>You can close this tab and return to your terminal — the refresh token is
printed there.</p>
</body></html>"""

ERROR_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Pickleball Sync — OAuth failed</title></head>
<body style="font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;line-height:1.5">
<h1>Authorization failed</h1>
<p>{message}</p>
<p>Check the terminal for details, then try again.</p>
</body></html>"""


class _CallbackHandler(BaseHTTPRequestHandler):
    """Captures the first OAuth redirect and answers it with a tiny HTML page."""

    #: Filled in place once the redirect arrives: {"code": ...} or {"error": ...}
    params: dict[str, str] = {}
    #: Set by the handler when the redirect was handled (right page requested).
    handled = False

    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)

        if parsed.path not in ("/", ""):
            # Browsers love /favicon.ico; ignore it and keep waiting.
            self._respond(404, b"not found", "text/plain; charset=utf-8")
            return

        for key in ("code", "error", "error_description", "state"):
            values = query.get(key)
            if values:
                _CallbackHandler.params[key] = values[0]

        if "code" in _CallbackHandler.params:
            _CallbackHandler.handled = True
            self._respond(200, SUCCESS_HTML.encode(), "text/html; charset=utf-8")
        elif "error" in _CallbackHandler.params:
            _CallbackHandler.handled = True
            message = _CallbackHandler.params.get(
                "error_description", _CallbackHandler.params["error"]
            )
            self._respond(
                400,
                ERROR_HTML.format(message=message).encode(),
                "text/html; charset=utf-8",
            )
        else:
            self._respond(400, b"missing code", "text/plain; charset=utf-8")

    def _respond(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # silence stderr chatter
        return


def build_auth_url(client_id: str, state: str) -> str:
    """Return the Google consent URL requesting offline calendar.events access."""
    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": CALENDAR_SCOPE,
            # offline + consent => Google issues a refresh_token every time.
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
        }
    )
    return f"{AUTH_URL}?{query}"


def wait_for_code(state: str, timeout_seconds: int = 300) -> str:
    """Serve the loopback redirect and return the authorization code."""
    _CallbackHandler.params = {}
    _CallbackHandler.handled = False

    try:
        server = HTTPServer((REDIRECT_HOST, REDIRECT_PORT), _CallbackHandler)
    except OSError as exc:
        raise SystemExit(
            f"Could not bind {REDIRECT_URI} ({exc}).\n"
            "Is another copy of this script already running, or is port "
            f"{REDIRECT_PORT} in use? Free the port and retry."
        ) from exc

    server.timeout = timeout_seconds
    print(f"Waiting for the redirect on {REDIRECT_URI} (Ctrl-C to abort) ...")
    try:
        # Bounded loop: stops as soon as the real redirect is handled.
        while not _CallbackHandler.handled:
            server.handle_request()
    finally:
        server.server_close()

    params = _CallbackHandler.params
    if "error" in params:
        detail = params.get("error_description", params["error"])
        raise SystemExit(f"Google returned an error: {detail}")
    if "code" not in params:
        raise SystemExit(
            "Timed out waiting for the OAuth redirect. Re-run the script and "
            "complete the consent screen within a few minutes."
        )
    if params.get("state") != state:
        raise SystemExit(
            "State mismatch on the OAuth redirect — aborting rather than "
            "exchanging a code this script did not request."
        )
    return params["code"]


def exchange_code(code: str, client_id: str, client_secret: str) -> dict[str, Any]:
    """POST the authorization code to Google's token endpoint."""
    body = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
        }
    ).encode()
    request = urllib.request.Request(
        TOKEN_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8", "replace")
        raise SystemExit(
            f"Token exchange failed with HTTP {exc.code}.\n"
            f"Response: {payload}\n"
            "Most common cause: the redirect URI registered in Google Cloud "
            f"does not exactly match {REDIRECT_URI}"
        ) from exc
    except urllib.error.URLError as exc:
        raise SystemExit(
            f"Could not reach {TOKEN_URL}: {exc.reason}. Check your network."
        ) from exc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="google_oauth_setup.py",
        description=(
            "Perform the one-time Google OAuth consent flow and print a "
            "refresh token for GOOGLE_CALENDAR_REFRESH_TOKEN."
        ),
        epilog=(
            "Redirect URI that must be registered on the OAuth client: "
            f"{REDIRECT_URI}\nScope requested: {CALENDAR_SCOPE}"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--client-id",
        default=os.environ.get("GOOGLE_OAUTH_CLIENT_ID", ""),
        help="OAuth client id (default: $GOOGLE_OAUTH_CLIENT_ID)",
    )
    parser.add_argument(
        "--client-secret",
        default=os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", ""),
        help="OAuth client secret (default: $GOOGLE_OAUTH_CLIENT_SECRET)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        metavar="SECONDS",
        help="How long to wait for the browser redirect (default: 300)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Only print the consent URL instead of trying to open a browser",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    client_id = (args.client_id or "").strip()
    client_secret = (args.client_secret or "").strip()
    if not client_id or not client_secret:
        print(
            "Missing OAuth client credentials.\n\n"
            "Set GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET in your "
            "environment (or pass --client-id / --client-secret).\n"
            "Create them in Google Cloud Console → APIs & Services → "
            "Credentials → OAuth client ID (type: Desktop app), and add\n"
            f"  {REDIRECT_URI}\n"
            "to its authorized redirect URIs.\n\n"
            "Run with --help for details.",
            file=sys.stderr,
        )
        return 2

    state = secrets.token_urlsafe(24)
    auth_url = build_auth_url(client_id, state)

    print()
    print("=" * 78)
    print("Step 1 — open this URL in your browser, sign in, and grant access:")
    print()
    print(auth_url)
    print()
    print("=" * 78)
    print(f"Scope requested : {CALENDAR_SCOPE}")
    print(f"Redirect URI    : {REDIRECT_URI}")
    print()

    if not args.no_browser:
        try:
            import webbrowser

            webbrowser.open(auth_url)
        except Exception:  # pragma: no cover - best effort convenience only
            pass

    code = wait_for_code(state, timeout_seconds=args.timeout)
    print("Step 2 — authorization code received; exchanging it for tokens ...")

    tokens = exchange_code(code, client_id, client_secret)
    refresh_token = tokens.get("refresh_token")

    print()
    if not refresh_token:
        print(
            "Google did not return a refresh_token.\n"
            "Fix: revoke this app's access at "
            "https://myaccount.google.com/permissions and run the script again.",
            file=sys.stderr,
        )
        print(f"Raw token response (no secret is shown beyond what you own): {tokens}")
        return 1

    print("=" * 78)
    print("Step 3 — paste this line into backend/.env (never commit it):")
    print()
    print(f"GOOGLE_CALENDAR_REFRESH_TOKEN={refresh_token}")
    print()
    print("=" * 78)
    print("Done. The backend reads the token at startup and refreshes access")
    print("tokens automatically when it syncs calendar events.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
