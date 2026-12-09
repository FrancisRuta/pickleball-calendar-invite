# Build Contract — authoritative interface spec

This file is the single source of truth for cross-team interfaces. `plan.md` describes **what** to
build; this file pins down **exactly how** the pieces fit so backend and frontend can be written in
parallel without drift. If you believe something here is wrong, message the captain instead of
silently diverging.

All commands are run from the repository root:
`/home/ffdruta/Projects/pickleball-calendar-invite`

`plan.md` describes a root folder named `pickleball-sync/`; that root **is** this repository, so
nothing is nested — `backend/`, `frontend/`, `docker-compose.yml` live directly at the root.

---

## 1. Stack decisions

| Concern | Decision |
| --- | --- |
| Backend | Python 3.12, FastAPI, SQLAlchemy 2.0 **async** (`asyncpg`), Pydantic v2, `pydantic-settings` |
| DB driver (tests) | `aiosqlite` so the suite runs without Postgres |
| Migrations | none — `Base.metadata.create_all()` on app startup (small single-user app; documented in README) |
| Auth | Google OAuth 2.0 **server-side** flow, hand-rolled with `httpx` (no authlib), signed cookie via `itsdangerous` |
| LLM | Google Gemini via **raw REST** `generateContent` through `httpx` (explicit `429` handling, no SDK) |
| Calendar | `google-api-python-client` with a long-lived **refresh token** from env (single-user app) |
| Frontend | Vite + React 18 + TypeScript, plain CSS (no Tailwind/UI kit), `fetch`-based API client (no react-query) |
| Ports | backend `8000`, frontend dev `5173`, postgres `5432` |

### Dependency pins

`backend/pyproject.toml` (project = `pickleball-sync-backend`, requires-python `>=3.11`):

```
fastapi>=0.115
uvicorn[standard]>=0.32
sqlalchemy[asyncio]>=2.0.36
asyncpg>=0.30
aiosqlite>=0.20        # dev/test
pydantic>=2.9
pydantic-settings>=2.6
httpx>=0.27
itsdangerous>=2.2
google-api-python-client>=2.149
google-auth>=2.35
google-auth-httplib2>=0.2
python-dateutil>=2.9
pytest>=8.3            # dev/test
pytest-asyncio>=0.24   # dev/test
```

`frontend/package.json` deps: `react@^18.3.1`, `react-dom@^18.3.1`;
devDeps: `vite@^5.4.10`, `@vitejs/plugin-react@^4.3.3`, `typescript@^5.6.3`, `@types/react@^18.3.12`,
`@types/react-dom@^18.3.1`.
Scripts: `dev` (vite), `build` (`tsc -b && vite build`), `preview`, `typecheck` (`tsc --noEmit`).

---

## 2. Environment variables

`backend/.env.example` — names and defaults are normative:

```
DATABASE_URL=postgresql+asyncpg://pickleball:pickleball@localhost:5432/pickleball
ALLOWED_EMAIL=you@example.com
SESSION_SECRET=dev-only-change-me
GOOGLE_OAUTH_CLIENT_ID=
GOOGLE_OAUTH_CLIENT_SECRET=
GOOGLE_OAUTH_REDIRECT_URI=http://localhost:8000/api/auth/google/callback
GOOGLE_CALENDAR_REFRESH_TOKEN=
GOOGLE_CALENDAR_ID=primary
GEMINI_API_KEY=
GEMINI_MODEL=gemini-2.0-flash
DEFAULT_TIMEZONE=Asia/Manila
FRONTEND_ORIGIN=http://localhost:5173
COOKIE_SECURE=false
CORS_ALLOW_ORIGINS=http://localhost:5173
```

`frontend/.env.example`:

```
VITE_API_BASE_URL=http://localhost:8000
```

Rules:
- `DATABASE_URL` may be `postgresql+asyncpg://…` or `sqlite+aiosqlite:///…`; config must accept both.
- Empty optional values (`GEMINI_API_KEY`, `GOOGLE_*`) must **not** crash import/startup. Missing
  credentials turn into a clearly-worded `503` at call time, never a traceback.
- `settings` is a `pydantic-settings` `BaseSettings` subclass in `app/config.py`, cached via
  `@lru_cache` and exported as `get_settings()`.

---

## 3. Database

Portable types only, so `aiosqlite` works in tests:

- UUID PKs: `sa.Uuid(as_uuid=True)` with `default=uuid.uuid4`
- timestamps: `sa.DateTime(timezone=True)`, defaults computed in Python (`datetime.now(timezone.utc)`)
- JSON list column: `JSONB().with_variant(sa.JSON(), "sqlite")` from
  `from sqlalchemy.dialects.postgresql import JSONB`

Tables (exactly as `plan.md` §3, plus the noted natural keys):

- `players` — `id`, `display_name` (not null), `email` (unique, not null), `timezone`
  (default `'Asia/Manila'`), `created_at`
- `player_aliases` — `id` (int PK, autoincrement), `player_id` FK → `players.id` `ON DELETE CASCADE`,
  `alias` (not null, **unique case-insensitively**). Enforce case-insensitivity with a
  `unique=True` column holding the **normalized alias** plus a `display_alias` holding what the user
  typed. Delete a `Player` cascades its aliases; the ORM relationship must use
  `cascade="all, delete-orphan"` and `passive_deletes=True` as well.
- `sessions` — `id`, `title`, `venue` (default `""`), `court_label` (default `""`), `start_at`,
  `end_at`, `attendee_emails` (JSON list of strings, default `[]`), `status`
  (`'confirmed' | 'cancelled'`, default `'confirmed'`), `google_event_id` (nullable),
  `created_at`, `updated_at` (bumped on update in the router, not a DB trigger)

Models live in `backend/app/models.py`. `backend/app/db.py` owns `Base`, the async `engine`, an
`async_sessionmaker` named `SessionLocal`, the `get_session` FastAPI dependency (yields, commits on
success, rolls back on exception), and `init_models()`.

---

## 4. API contract (exact JSON)

Base path `/api`. All responses are `application/json`. Errors use FastAPI's default
`{"detail": "..."}` shape with these status codes: `401` not authenticated, `403` wrong email,
`404` not found, `409` duplicate/conflict, `422` validation, `429` upstream rate limit, `502`
upstream failure, `503` integration not configured.

The frontend API client must surface `detail` text to the user.

### 4.1 Player

```jsonc
{
  "id": "8f1c…-uuid",
  "display_name": "Lina Reyes",
  "email": "lina@example.com",
  "timezone": "Asia/Manila",
  "aliases": ["lina", "lin"],          // display forms as typed, sorted
  "created_at": "2024-11-05T02:11:00Z"
}
```

### 4.2 Session

```jsonc
{
  "id": "uuid",
  "title": "Tuesday Night Pickleball",
  "venue": "Paseo Verde Courts",
  "court_label": "Court 3",
  "start_at": "2024-11-12T19:00:00+08:00",   // tz-aware ISO 8601, always
  "end_at": "2024-11-12T21:00:00+08:00",
  "attendee_emails": ["lina@example.com"],
  "attendees": [Player],                      // resolved from roster; [] when email is unknown
  "status": "confirmed",                      // "confirmed" | "cancelled"
  "google_event_id": "abc123" ,               // null when not synced
  "created_at": "…Z",
  "updated_at": "…Z"
}
```

### 4.3 Endpoints

| Method & path | Request body | Response |
| --- | --- | --- |
| `GET /api/auth/google/login` | – | `307` redirect to Google consent |
| `GET /api/auth/google/callback` | – | `307` to `FRONTEND_ORIGIN` on success (sets cookie); `403` if email ≠ `ALLOWED_EMAIL` |
| `GET /api/auth/me` | – | `200 {"authenticated": bool, "email": str \| null}` (never `401`) |
| `POST /api/auth/logout` | – | `204`, clears cookie |
| `GET /api/players` | – | `200 {"players": [Player]}` |
| `POST /api/players` | `{"display_name", "email", "timezone"?}` | `201 Player`; `409` duplicate email |
| `PATCH /api/players/{player_id}` | `{"display_name"?, "email"?, "timezone"?}` | `200 Player`; `409` duplicate email |
| `DELETE /api/players/{player_id}` | – | `204` |
| `POST /api/players/{player_id}/aliases` | `{"alias": "lin"}` | `200 Player`; `409` alias already taken (by anyone) |
| `DELETE /api/players/{player_id}/aliases/{alias}` | – | `200 Player` (alias url-quoted); `404` if absent |
| `POST /api/sessions/parse` | `{"raw_text": "…", "reference_iso": "…ISO…"}` | `200 ParseResponse` |
| `GET /api/sessions` | – | `200 {"sessions": [Session]}` — newest `start_at` first |
| `POST /api/sessions` | `SessionCreate` | `201 Session`; `502` if calendar sync fails |
| `PATCH /api/sessions/{session_id}` | `SessionUpdate` (all fields optional) | `200 Session`; `502` on calendar failure |
| `DELETE /api/sessions/{session_id}` | – | `200 Session` with `status: "cancelled"` |

`SessionCreate`:

```jsonc
{
  "title": "Tuesday Night Pickleball",
  "venue": "",
  "court_label": "",
  "start_at": "2024-11-12T19:00:00+08:00",
  "end_at": "2024-11-12T21:00:00+08:00",
  "attendee_emails": ["lina@example.com"]
}
```

`SessionUpdate`: every `SessionCreate` field optional (`null`-absent means "leave unchanged");
`status` accepted as `"confirmed" | "cancelled"` — setting `"cancelled"` via PATCH must delete the
Google event exactly like `DELETE` does.

`start_at` / `end_at` must be tz-aware (`422` when naive) and `end_at > start_at` (`422`).

### 4.4 ParseResponse (the parser contract)

```jsonc
{
  "drafts": [
    {
      "id": "draft-1",                       // stable per-response id, used as React key
      "title": "Tuesday Night Pickleball",
      "venue": "Paseo Verde Courts",
      "court_label": "Court 3",
      "start_at": "2024-11-12T19:00:00+08:00",
      "end_at": "2024-11-12T21:00:00+08:00",
      "notes": "Bring extra balls",           // string | null, display only
      "attendees": [
        {
          "mention": "lina",                  // exactly as it appeared in the chat text
          "match_type": "exact",              // "exact" | "suggested" | "unresolved" | "skipped"
          "player": Player | null,            // set for exact (always) and suggested (best guess)
          "suggestions": [Player],            // up to 3; [] unless match_type == "suggested"
          "confidence": 0.91,                 // 0..1 float; 0.0 for unresolved/skipped
          "save_alias": false                 // hint only; UI decides
        }
      ]
    }
  ],
  "degraded": false,
  "warning": null                             // string when degraded == true
}
```

Semantics — `chat_parser.py` decides `match_type`, the router does not recompute it:

- `exact` — case-insensitive hit in `player_aliases` **or** on `players.display_name`/`players.email`
  local part. `player` is filled, `confidence` ≈ 1.0.
- `suggested` — fuzzy hit ≥ `FUZZY_CUTOFF` (0.72). `player` = best candidate, `suggestions` = up to 3
  candidates, `confidence` = score.
- `unresolved` — no candidate. `player` is `null`.
- `skipped` — mention recognized but intentionally not a person (e.g. "court", "open play").

`degraded: true` + a human-readable `warning` is returned when Gemini is unavailable, rate-limited
(`429`) or unconfigured and the **deterministic regex fallback** produced the drafts instead. The
fallback must still fill `title`, `start_at`, `end_at`, `venue` where the text allows, and must always
return at least one draft when the text contains a recognizable date/time. Never return `[]` with
`degraded: false` for non-empty text.

### 4.5 Auth model

- Cookie name: `pbsession`, value = `itsdangerous.URLSafeTimedSerializer(SESSION_SECRET).dumps({"email": …})`,
  `max_age = 7 days`, flags: `httponly=True`, `samesite="lax"`, `secure=settings.COOKIE_SECURE`,
  `path="/"`.
- A FastAPI dependency `require_admin` in `app/auth.py` reads the cookie, verifies the signature and
  age, and confirms `payload["email"] == settings.ALLOWED_EMAIL`; it raises `401` otherwise.
  Every router **except** `/api/auth/login`, `/api/auth/callback` and `/api/auth/me` depends on it.
- `GET /api/auth/me` returns `{"authenticated": false, "email": null}` instead of raising.
- CORS: allow `settings.CORS_ALLOW_ORIGINS` (comma-separated) with `allow_credentials=True`,
  methods `*`, headers `*`.

---

## 5. Service modules

### `app/services/alias_resolution.py` — **written by the captain, do not rewrite**

Pure functions, no I/O:

```python
normalize(text: str) -> str                      # lowercase, strip, collapse non-alnum to single space
class RosterEntry:  player_id, display_name, email, aliases: tuple[str, ...]
class Candidate:    player_id, display_name, email, score: float, matched_on: str
FUZZY_CUTOFF = 0.72
EXACT_SCORE = 1.0          # score of a case-insensitive hit
resolve_mention(mention: str, roster: Sequence[RosterEntry], limit: int = 3) -> list[Candidate]
build_roster(players: Iterable[Any]) -> list[RosterEntry]   # duck-typed: id/display_name/email/aliases
classify(candidates: Sequence[Candidate]) -> str  # "exact" | "suggested" | "unresolved"
SKIP_WORDS: frozenset[str]
is_skippable(mention: str) -> bool               # chat filler → match_type "skipped"
```

`resolve_mention` returns candidates sorted by `score` descending; an empty list means unresolved.
Callers derive `match_type` with `classify(...)` (`score >= 0.999` → `exact`) and must check
`is_skippable(mention)` **before** resolving so filler words become `skipped`, not `unresolved`.
`build_roster` accepts ORM `Player` rows, API `Player` dicts, or alias objects carrying
`display_alias`/`alias`.
`google_calendar.py`, `chat_parser.py` and `routers/sessions.py` all consume this module — do not
duplicate matching logic elsewhere.

### `app/services/chat_parser.py`

- Public entry: `async def parse_schedule(raw_text: str, reference: datetime, roster: list[RosterEntry], settings: Settings) -> tuple[list[dict], bool, str | None]`
  returning `(drafts, degraded, warning)` where each draft matches §4.4 minus the `player`/
  `suggestions` expansion, which uses `resolve_mention`.
- Gemini call: `POST {GEMINI_BASE}/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}`
  with `generationConfig: {"responseMimeType": "application/json", "responseSchema": …}` requesting
  `sessions[].{title, venue, court_label, start_at, end_at, notes, mentions[]}`.
- `429` → one retry after a short `asyncio.sleep` (honouring `Retry-After` when present, capped at
  ~5 s), then fall back to regex with `degraded=True`. Any other HTTP/parse error → same fallback.
- Prompt must instruct: resolve relative dates against `reference` (pass it explicitly in the prompt
  as ISO 8601 with offset), emit tz-aware ISO 8601 using `settings.DEFAULT_TIMEZONE` when no zone is
  stated, default duration 2 h when no end time is given.
- Fallback parser: deterministic regex/`dateutil` scan for weekday names, `MMM D`/`M/D` dates, clock
  times (`7pm`, `7:00 pm`, `19:00`), `@`/`at`-prefixed venue text, and comma/`+`/`and`-separated
  mentions. Keep it in one private helper per concern.

### `app/services/google_calendar.py`

```python
EVENT_TIMEZONE = settings.DEFAULT_TIMEZONE
async def create_event(session) -> str          # returns google_event_id
async def update_event(session) -> None         # patch by session.google_event_id
async def delete_event(session) -> None         # tolerate 404/410 (already gone)
async def sync_health() -> dict                 # {"configured": bool, "detail": str}
```

- Build credentials from `GOOGLE_OAUTH_CLIENT_ID`/`SECRET`/`GOOGLE_CALENDAR_REFRESH_TOKEN` with
  `google.oauth2.credentials.Credentials(...)` then `Request()` from `google.auth.transport.requests`.
- Every call must pass `sendUpdates="all"`.
- Blocking client calls are wrapped in `asyncio.to_thread`, never called on the event loop directly.
- Missing config → raise `IntegrationNotConfigured` (map to `503` in routers). Calendar API failure →
  raise `CalendarSyncError` (map to `502`). Define both exception classes here.
- Event body: `summary=session.title`, `location` = `venue` (+ `court_label` when present, joined
  with `" — "`), `start/end` as `{"dateTime": iso, "timeZone": EVENT_TIMEZONE}`, `attendees` from
  `attendee_emails`, `description` noting it was created by Pickleball Sync.
- On create the event id is persisted **before** responding; if the DB write fails after a successful
  insert, best-effort delete the orphaned event.

---

## 6. Frontend contract

- `src/api/client.ts` exports typed wrappers only; **every** type in `src/api/types.ts` mirrors §4
  field-for-field (`Player`, `Session`, `AttendeeMatch`, `DraftSession`, `ParseResponse`,
  `AuthMe`, …). No `any` in exported surfaces.
- All requests use `credentials: "include"` and `VITE_API_BASE_URL` as the base. Non-2xx throws
  `ApiError` carrying `status` + `detail`.
- `App.tsx` gates on `getMe()`: unauthenticated → "Connect Google" screen linking to
  `${API}/api/auth/google/login`; authenticated → `DashboardPage`.
- Components are presentational + local state only; no global store. `DashboardPage` holds the
  session/roster state and the parse→review→save flow.
- Every mutation path must render a visible error message from `ApiError.detail` and a pending state
  on its button (disabled while in flight).
- Flow: paste text in `ChatImporter` → `POST /api/sessions/parse` → render one `DraftSessionCard` per
  draft (editable fields, attendee rows, per-row resolution via `UnresolvedMentionResolver`) →
  "Save session" → `POST /api/sessions` → refresh `SessionList`.
- `RosterManager` supports list/create/edit/delete players and add/remove aliases.
- `SessionList` shows saved sessions with edit (PATCH) and cancel (DELETE) affordances, and shows
  `status: "cancelled"` clearly.

---

## 7. Testing & verification

`backend/tests/` uses `pytest` + `pytest-asyncio` (`asyncio_mode = "auto"`) + `httpx.ASGITransport`
against `sqlite+aiosqlite:///:memory:`, overriding the `get_session` dependency. Google Calendar and
Gemini are always monkeypatched — no network in tests. Required coverage:
alias normalization/matching (exact, fuzzy, unresolved), player+alias CRUD incl. `409` paths, auth
guard `401`/`403`, parse endpoint with a stubbed LLM payload **and** the degraded fallback path,
session create/patch/delete incl. the `cancelled` → calendar-delete path.

Verification commands that must pass before a task is reported done:

```bash
cd backend && python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' && .venv/bin/pytest -q
cd frontend && npm install && npx tsc --noEmit && npm run build
docker compose config -q
```

Network access for package installs may be unavailable; if a command cannot run, say so explicitly
in your task output with the exact error instead of claiming success.

---

## 8. Non-negotiables

- No secrets committed; only `*.env.example` files with placeholder values.
- Nothing outside the repo root; no global tool installs.
- Every new endpoint needs the `require_admin` dependency (except the three auth routes named in §4.5).
- Keep `plan.md` untouched — it is the input spec.
- Report completion with the concrete list of files you created and which verification commands you
  actually ran.
