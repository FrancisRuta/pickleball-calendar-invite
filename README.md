# Pickleball Schedule & Google Calendar Sync

Turn a messy Messenger pickleball group-chat message into structured sessions and
real Google Calendar invites.

Paste the chat text → an LLM (Gemini free tier) extracts sessions and player mentions →
you review the draft cards (resolving nicknames against your roster) → save → the app
creates, updates, and cancels Google Calendar events with `sendUpdates="all"`.

**Single-user by design.** Only the one Google account matching `ALLOWED_EMAIL` can use
the app — it parses chat text, holds everyone's email addresses, and can write to your
calendar. There are no public RSVP links or waitlists.

| Piece | Stack | Port |
| --- | --- | --- |
| Frontend | Vite + React 18 + TypeScript | `5173` |
| Backend | FastAPI + SQLAlchemy 2.0 (async) + Pydantic v2 | `8000` |
| Database | PostgreSQL 16 (Docker Compose) | `5432` |

---

## Prerequisites

- **Docker** with the Compose plugin (`docker compose version` ≥ v2)
- **Python 3.11+** (the project is developed on 3.12)
- **Node.js 20+** and npm
- A **Google account** (for OAuth + Calendar)
- A **Google AI Studio** API key for Gemini — free tier, **no billing account**

No global Python/Node packages are installed; everything lives in the repo
(`backend/.venv`, `frontend/node_modules`).

---

## 1. Clone, then configure environment files

From the repository root:

```bash
cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env
```

Now edit `backend/.env` and fill in the values below (see the
[environment variable table](#environment-variables)). Set `ALLOWED_EMAIL`,
`GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` and
`GOOGLE_CALENDAR_REFRESH_TOKEN` for the full app; `SESSION_SECRET` should be changed
before you expose it. `GEMINI_API_KEY` is optional: without it the parser answers with
`degraded: true` and deterministic regex drafts instead of failing.

> `.env` files are git-ignored on purpose. Never commit real secrets — only the
> `*.env.example` templates belong in version control.

---

## 2. Start PostgreSQL

```bash
docker compose up -d
docker compose ps            # wait until the postgres healthcheck says "healthy"
```

The default `docker compose up` starts **only the database** (the backend and frontend
run locally in development). The compose file also contains clearly-marked,
commented-out `backend` / `frontend` service stubs and notes on what full-stack
containerization would require — that is a documented next step, not the default path.

Tables are created automatically on backend startup via `Base.metadata.create_all()`
(there are no Alembic migrations — a deliberate simplification for a single-user app).
To wipe everything and start over:

```bash
docker compose down -v       # -v also deletes the postgres volume
docker compose up -d
```

---

## 3. Run the backend

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/uvicorn app.main:app --reload --port 8000
```

- API docs: <http://localhost:8000/docs>
- Health probe: `curl -s http://localhost:8000/api/auth/me` → `{"authenticated": false, "email": null}`

Run it from inside `backend/` so the `app` package and `backend/.env` resolve naturally.

---

## 4. Run the frontend

In a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Open <http://localhost:5173>. The UI first calls `GET /api/auth/me`; while you are not
signed in it shows a **“Connect Google”** screen. Clicking it redirects to
`http://localhost:8000/api/auth/google/login`.

---

## 5. Google Cloud setup (OAuth + Calendar API)

Do this once. You need one Google Cloud project with the Calendar API enabled and an
OAuth client whose redirect URI matches the backend exactly.

1. **Create/choose a project** at <https://console.cloud.google.com/>.
2. **Enable the Google Calendar API:** *APIs & Services → Library → Google Calendar API →
   Enable*.
3. **Configure the OAuth consent screen:** *APIs & Services → OAuth consent screen*.
   - User type: **External**.
   - Fill in the app name, your support email, and developer contact email.
   - **Test users:** add the Google account you will sign in with. While the app is in
     *Testing* mode only test users can authorize it — that is exactly right for a
     single-user app, and it avoids Google's verification review.
   - Scopes: you may add `https://www.googleapis.com/auth/calendar` here, or let it be
     requested at runtime. The app's own login (`GET /api/auth/google/login`) requests
     `openid email profile` plus `https://www.googleapis.com/auth/calendar`, so one
     consent screen can both prove your identity and mint the long-lived refresh token
     the sync service needs. `scripts/google_oauth_setup.py` (step 7) requests the
     narrower `https://www.googleapis.com/auth/calendar.events`; either token works for
     creating, patching, and deleting events.
4. **Create OAuth credentials:** *APIs & Services → Credentials → Create credentials →
   OAuth client ID*.
   - Application type: **Web application**. (Take note of the *Client ID* and *Client
     secret* — they go into `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET`.)
   - **Authorized redirect URIs** — add both, spelled exactly:

     ```
     http://localhost:8000/api/auth/google/callback   # the running app
     http://localhost:8765/                           # scripts/google_oauth_setup.py
     ```

     The trailing slash on the second one matters. A mismatch here is the most common
     cause of `redirect_uri_mismatch`, so copy/paste rather than retype.
   - Save, then put the client id/secret into `backend/.env`.
5. **Set the access gate:** `ALLOWED_EMAIL` in `backend/.env` must be the exact address
   you will sign in with. After OAuth, the backend only sets the session cookie when the
   authenticated email matches `ALLOWED_EMAIL` — anyone else gets `403 Forbidden`, and
   the delivered Google consent screen only ever authenticates your one account.

The app uses **server-side OAuth** (no client-side token exchange): the backend receives
the callback, verifies the email against `ALLOWED_EMAIL`, and sets a signed, HttpOnly
cookie named `pbsession` (7 days, `SameSite=Lax`, `Secure` only when `COOKIE_SECURE=true`).

---

## 6. Gemini API key (free tier, no billing)

1. Sign in at <https://aistudio.google.com/apikey>.
2. **Create API key** (a Google Cloud project is auto-created or reused).
3. Copy it into `GEMINI_API_KEY` in `backend/.env`. Leave `GEMINI_MODEL=gemini-2.0-flash`
   unless you deliberately want another model.

The free tier requires **no billing account**, which is what keeps this app from
generating surprise charges. The tradeoff is quota: when Gemini answers `429 Too Many
Requests`, the parser retries once, then falls back to a deterministic regex parser and
the response comes back with `degraded: true` plus a human-readable `warning` that the UI
shows in a yellow banner. Sessions can still be created from the fallback drafts — check
the fields carefully, since a regex parser is less forgiving than the LLM.

---

## 7. Get the Google Calendar refresh token

The backend needs a **long-lived refresh token** so it can create/update/delete calendar
events without you signing in again. Get it with the bundled helper:

```bash
# reads GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET from the environment
export GOOGLE_OAUTH_CLIENT_ID=....apps.googleusercontent.com
export GOOGLE_OAUTH_CLIENT_SECRET=...
python3 scripts/google_oauth_setup.py
```

What it does:

1. Starts a one-shot HTTP server on `http://localhost:8765/`.
2. Prints (and tries to open) the Google consent URL for the scope
   `https://www.googleapis.com/auth/calendar.events` with `access_type=offline&prompt=consent`
   (narrower than the app's own login scope — see step 5 — and sufficient for the sync).
3. Catches the redirect, exchanges the code at `https://oauth2.googleapis.com/token`.
4. Prints a line ready to paste into `backend/.env`:

   ```
   GOOGLE_CALENDAR_REFRESH_TOKEN=1//0g...
   ```

`python3 scripts/google_oauth_setup.py --help` documents the flags
(`--client-id`, `--client-secret`, `--timeout`, `--no-browser`). It is stdlib-only, so it
runs before the venv is even created. If no refresh token is returned, revoke the app at
<https://myaccount.google.com/permissions> and run it again — Google only mints one on a
fresh consent.

Optionally set `GOOGLE_CALENDAR_ID` if you want events on a secondary calendar instead of
`primary` (use the calendar's *Calendar ID* from its settings).

Restart the backend after editing `.env` so the new values are loaded.

---

## Environment variables

### `backend/.env` (from `backend/.env.example`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+asyncpg://pickleball:pickleball@localhost:5432/pickleball` | Async SQLAlchemy URL. `sqlite+aiosqlite:///./dev.db` also works. |
| `ALLOWED_EMAIL` | `you@example.com` | The only Google account allowed to use the app. |
| `SESSION_SECRET` | `dev-only-change-me` | Signs the `pbsession` cookie. **Change before exposing the app.** |
| `GOOGLE_OAUTH_CLIENT_ID` | *(empty)* | OAuth client id. |
| `GOOGLE_OAUTH_CLIENT_SECRET` | *(empty)* | OAuth client secret. |
| `GOOGLE_OAUTH_REDIRECT_URI` | `http://localhost:8000/api/auth/google/callback` | Must match the registered redirect URI. |
| `GOOGLE_CALENDAR_REFRESH_TOKEN` | *(empty)* | Long-lived calendar token from `scripts/google_oauth_setup.py`. |
| `GOOGLE_CALENDAR_ID` | `primary` | Target calendar. |
| `GEMINI_API_KEY` | *(empty)* | Google AI Studio key. |
| `GEMINI_MODEL` | `gemini-2.0-flash` | Gemini model id. |
| `DEFAULT_TIMEZONE` | `Asia/Manila` | Zone used when the chat text states none. |
| `FRONTEND_ORIGIN` | `http://localhost:5173` | Where the OAuth callback redirects after login. |
| `COOKIE_SECURE` | `false` | Set `true` when serving over HTTPS. |
| `CORS_ALLOW_ORIGINS` | `http://localhost:5173` | Comma-separated allowed browser origins. |

Empty optional values never crash startup — the missing integration turns into a clear
`503 “integration not configured”` error at call time.

### `frontend/.env` (from `frontend/.env.example`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `http://localhost:8000` | Base URL the SPA calls (credentials are sent as cookies). |

---

## Running the tests

```bash
cd backend
.venv/bin/pytest -q          # pytest-asyncio, asyncio_mode = "auto", testpaths = ["tests"]
```

That is **197 tests** covering alias resolution, player/alias CRUD (including the `409`
paths), the auth guard (`401`/`403`), the parse endpoint with a stubbed LLM payload *and*
the degraded fallback, session create/patch/delete (including the `cancelled` →
calendar-delete path), the orphaned-event cleanup when a DB commit fails after a successful
Calendar insert, and the Google Calendar service's `sendUpdates="all"` requests.

The suite runs against in-memory SQLite (`sqlite+aiosqlite:///:memory:`) with the
`get_session` dependency overridden, so **no Postgres and no network** are required.
Google Calendar and Gemini are monkeypatched in every test.

Typecheck + production build for the frontend, and the compose sanity check:

```bash
cd frontend
npx tsc --noEmit
npm run build

cd ..
docker compose config -q
```

A full verification report — exact commands, results, the live end-to-end smoke test on
port `8811`, a contract-by-contract audit, and the known deviations/limitations — lives in
[`docs/VERIFICATION.md`](docs/VERIFICATION.md).

---

## Project structure

```text
pickleball-sync/                 # this repository
├── docker-compose.yml           # Postgres 16 only by default (+ commented app stubs)
├── plan.md                      # the input spec
├── README.md
├── docs/
│   ├── CONTRACT.md              # authoritative interface spec (the source of truth)
│   └── VERIFICATION.md          # full verification report + contract audit
├── scripts/
│   └── google_oauth_setup.py    # one-shot refresh-token helper (stdlib only)
├── backend/
│   ├── pyproject.toml           # deps + pytest config (pip install -e '.[dev]')
│   ├── .env.example
│   ├── app/
│   │   ├── main.py              # FastAPI app, CORS, startup table creation
│   │   ├── config.py            # pydantic-settings Settings / get_settings()
│   │   ├── db.py                # engine, SessionLocal, get_session, init_models()
│   │   ├── models.py            # players, player_aliases, sessions
│   │   ├── schemas.py           # Pydantic v2 request/response models
│   │   ├── auth.py              # OAuth cookie + require_admin dependency
│   │   ├── services/
│   │   │   ├── alias_resolution.py   # pure matching: normalize/resolve/classify
│   │   │   ├── chat_parser.py        # Gemini extraction + regex fallback
│   │   │   └── google_calendar.py    # events insert/patch/delete, sendUpdates=all
│   │   └── routers/
│   │       ├── auth.py          # /api/auth/google/login, /google/callback, /me, /logout
│   │       ├── players.py       # roster + aliases CRUD
│   │       └── sessions.py      # parse, list, create, patch, cancel
│   └── tests/                   # 197 pytest tests (in-memory SQLite, no network)
│       ├── conftest.py
│       ├── test_alias_resolution.py
│       ├── test_schemas.py
│       ├── test_auth.py
│       ├── test_players.py
│       ├── test_parse.py
│       ├── test_sessions.py
│       ├── test_calendar_service.py
│       └── test_app.py
└── frontend/
    ├── package.json
    ├── .env.example
    └── src/
        ├── main.tsx             # React root
        ├── App.tsx              # getMe() auth gate → DashboardPage
        ├── styles.css           # plain CSS (no UI kit)
        ├── api/
        │   ├── client.ts        # typed fetch wrappers (credentials: "include"), ApiError
        │   └── types.ts         # mirrors CONTRACT §4 field-for-field
        ├── lib/
        │   ├── datetime.ts      # tz-aware formatting helpers
        │   └── draft.ts         # draft ↔ SessionCreate mapping
        ├── components/
        │   ├── ChatImporter.tsx
        │   ├── DraftSessionCard.tsx
        │   ├── UnresolvedMentionResolver.tsx
        │   ├── RosterManager.tsx
        │   └── SessionList.tsx
        └── pages/
            └── DashboardPage.tsx
```

The end-to-end flow: paste chat text in `ChatImporter` → `POST /api/sessions/parse` →
one editable `DraftSessionCard` per session (with `UnresolvedMentionResolver` rows for
nicknames the roster does not know) → **Save session** → `POST /api/sessions` writes to
Postgres and creates the Google Calendar event → `SessionList` shows it, with edit
(`PATCH`) and cancel (`DELETE`, which removes the calendar event) actions.

---

## Troubleshooting

**`429` from Gemini — the parser returns `degraded: true`.**
You hit the free-tier rate limit. This is expected, not a bug: the app retries once and
then uses the deterministic regex parser, and the UI shows the warning text from the
response. Wait a minute and re-parse for full LLM quality, or keep the fallback drafts —
they still fill title, start/end, and venue whenever the text allows, and always produce
at least one draft when a date/time is recognizable. Check your quota at
<https://aistudio.google.com/>.

**`503` “integration not configured”.**
A credential is missing in `backend/.env` — usually `GEMINI_API_KEY` (parsing), or
`GOOGLE_OAUTH_CLIENT_ID` + `GOOGLE_OAUTH_CLIENT_SECRET` + `GOOGLE_CALENDAR_REFRESH_TOKEN`
(calendar sync). Fill in the values and restart `uvicorn`. `curl` the endpoint to see the
exact `detail` message.

**`403` after signing in — wrong email.**
The Google account you authenticated with is not `ALLOWED_EMAIL`. Sign out
(`POST /api/auth/logout`, or clear the `pbsession` cookie), set `ALLOWED_EMAIL` to the
exact address you used (no aliases, no `+tags`, no Gmail dot-variants), and restart the
backend. Also confirm that account is listed as a **test user** on the OAuth consent
screen while the app is in *Testing* mode.

**`redirect_uri_mismatch` on the Google screen.**
The redirect URI registered on the OAuth client does not exactly match
`GOOGLE_OAUTH_REDIRECT_URI` (`http://localhost:8000/api/auth/google/callback`), or for the
token script `http://localhost:8765/` including the trailing slash. Fix it in
*Credentials → your OAuth client → Authorized redirect URIs*.

**`502` on save/cancel — calendar sync failed.**
The Google Calendar API call itself failed. Check that the Calendar API is enabled on the
project, that the refresh token came from the same OAuth client, and that the consent
screen still grants a calendar scope (`calendar` for the app's own login, `calendar.events`
for `scripts/google_oauth_setup.py`). Re-run `scripts/google_oauth_setup.py` to mint a
fresh token.

**Backend cannot connect to Postgres.**
`docker compose ps` should show `pickleball-postgres` as `healthy`; if not,
`docker compose logs postgres`. Port `5432` may already be taken by a native Postgres
install — either stop it or change the published port and update `DATABASE_URL`.

**Frontend sees CORS errors or `401` on every call.**
The SPA must be served from the origin listed in `CORS_ALLOW_ORIGINS`
(`http://localhost:5173` by default) and the backend must run on the host in
`VITE_API_BASE_URL`. Requests need `credentials: "include"` (the API client already does
this) and the backend must allow credentials.

---

## Design notes

- **No `courts` table.** `venue` and `court_label` live directly on `sessions`.
- **Idempotent calendar sync.** `sessions.google_event_id` is stored, so edits patch the
  existing event and cancellations delete it instead of duplicating.
- **All calendar writes use `sendUpdates="all"`**, so attendees actually receive the
  invites and updates.
- **Nickname resolution is deterministic first.** Exact (case-insensitive) alias matches
  attach automatically; fuzzy matches (≥ `0.72`) are surfaced for one-click confirmation;
  unmatched mentions can be linked, quick-added, or skipped as headcount only — saving is
  never blocked by an unknown nickname.
- **The Calendar call happens inside the request's database transaction.** The session row
  is flushed, the Google event is created, the returned `google_event_id` is stored, and
  only then does the request commit — so a failed sync (`502`/`503`) rolls the row back and
  the database never disagrees with Google.
- **No orphaned calendar events.** If the database write fails *after* a successful Google
  insert, the backend rolls back and best-effort deletes the event it just created (a failed
  cleanup is logged and reported in the `500` detail instead of being masked), so the
  calendar never keeps an event the app does not know about.

---

## Known limitations

Documented rather than hidden — the full list, with evidence, is in
[`docs/VERIFICATION.md`](docs/VERIFICATION.md) §5:

- The regex fallback reads mentions from list-shaped lines ("Players: lin, macky"),
  one-name-per-line input, and prose introductions ("Who's in: lina, mark" / "Who's in?
  lina + macky and juan"); anything it cannot confidently attribute stays as a note for
  manual resolution in the draft card.
- Only `datetime` objects are rejected when naive at the Pydantic layer; naive ISO
  *strings* are caught by the routers (final answer is still `422`, or the app timezone for
  parse drafts).
- `npm audit` flags advisories in the Vite 5.x dev toolchain; nothing from it ships in the
  production bundle.
