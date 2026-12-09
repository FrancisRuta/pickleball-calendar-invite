# Verification Report — Pickleball Sync

Full-stack verification of the build described by `plan.md` and pinned by
`docs/CONTRACT.md`. Everything below was **actually executed** in this repository on
2026-12-09 (Asia/Manila host clock) against the final code from tasks t1–t7.

Repository root: `/home/ffdruta/Projects/pickleball-calendar-invite`

| Tool | Version |
| --- | --- |
| Python | 3.12.3 (`backend/.venv`) |
| FastAPI / Starlette | 0.166.0 |
| SQLAlchemy | 2.1.10 (async, public 2.0 API only) |
| Pydantic / pydantic-settings | 2.14.4 |
| pytest / pytest-asyncio | 9.2.0 / 1.5.0 (`asyncio_mode = "auto"`, fixture loop scope `function`) |
| Node / npm | Node 20+ (npm from the repo's `frontend/node_modules`) |
| Vite | 5.4.21 |
| TypeScript | 5.6.x (`tsc -b` / `tsc --noEmit`) |
| Docker / Compose | Docker 29.6.2, Compose v5.3.1 |

---

## 1. Verification matrix

| # | Command (from the stated directory) | Result |
| --- | --- | --- |
| 1 | `cd backend && .venv/bin/pip install -e '.[dev]'` | **PASS** — wheel built, editable install of `pickleball-sync-backend 0.1.0`; `import app.main` resolves to `backend/app`. Build artifact (`*.egg-info`) removed afterwards. |
| 2 | `cd backend && .venv/bin/python -m pytest -q` | **PASS** — `197 passed in 3.1 s` (repeated 8× back to back with identical results) |
| 3 | `cd frontend && npm install` | **PASS** — dependencies present; `npm audit` reports advisories in the vite 5.x dev toolchain only (dev-only, not shipped in the built bundle) |
| 4 | `cd frontend && npx tsc --noEmit` | **PASS** — no TypeScript errors |
| 5 | `cd frontend && npm run build` (`tsc -b && vite build`) | **PASS** — `dist/index.html` 0.40 kB, `dist/assets/index-*.css` 9.23 kB, `dist/assets/index-*.js` 177.00 kB (54.63 kB gzip), 40 modules |
| 6 | `docker compose config -q` | **PASS** — compose file validates; only the `postgres` service is enabled (backend/frontend stubs stay commented out, as documented) |
| 7 | Live end-to-end smoke test (§3) | **PASS** — real `uvicorn` on `127.0.0.1:8811` with SQLite; auth guard, roster CRUD, alias, parse, session-create `503`, CORS preflight and OpenAPI all verified over HTTP |
| 8 | `python3 scripts/google_oauth_setup.py --help` | **PASS** — stdlib-only helper, flags `--client-id/--client-secret/--timeout/--no-browser`, redirect `http://localhost:8765/`, scope `calendar.events` |

The contract's `pytest` command (`cd backend && python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' && .venv/bin/pytest -q`) is satisfied: the venv already existed with the same pins, the editable install was re-run successfully (row 1), and every documented dependency imports cleanly.

---

## 2. Backend test suite (197 tests)

`cd backend && .venv/bin/python -m pytest -q` → **197 passed in 3.1 s**.
No Postgres, no network: every test runs on `sqlite+aiosqlite:///:memory:` with the
`get_session` dependency overridden, and Gemini / the Google Calendar client are always
faked (`httpx.ASGITransport` talks ASGI directly, so the app lifespan never opens a DB).

| File | Tests | Contract coverage |
| --- | --- | --- |
| `tests/conftest.py` | – | in-memory engine (`StaticPool` + `PRAGMA foreign_keys=ON`), session factory, `get_session` override, ASGI `client` / `auth_client`, settings env-override helper, player factory |
| `tests/test_alias_resolution.py` | 36 | §5 `normalize`, `build_roster` (ORM rows, API dicts, alias objects), exact alias/display-name/email-local hits, fuzzy ≥ `FUZZY_CUTOFF` → `suggested`, unresolved, dedupe, `limit`, `classify`, `is_skippable`/`SKIP_WORDS` |
| `tests/test_schemas.py` | 29 | §4.1/§4.2/§4.4 — `PlayerOut` alias display forms + sorting + tz coercion; `SessionCreate`/`SessionUpdate` naive → 422, inverted/zero-length → 422, status enum; `DraftSession` swaps inverted ranges and coerces naive timestamps (documented deviations); `ParseRequest` requires an aware reference |
| `tests/test_auth.py` | 25 | §4.3/§4.5 — `/login` 307 w/ state + offline + calendar scope, 503 when unconfigured; `/callback` success cookie (`httponly`, `samesite=lax`, `max_age=604800`) + 307 to `FRONTEND_ORIGIN`, wrong email → 403, bad/missing/mismatched state → 400/422 (no token exchange), `error=access_denied` → 400, upstream failure → 502; `/me` always 200 (anonymous, wrong account, tampered, foreign secret, expired); logout 204 then unauthenticated; guard matrix 401/403/200; `pbsession` naming |
| `tests/test_players.py` | 23 | §4.3 — list/sort, create 201 (email lowercased, tz default), duplicate email → 409 (case-insensitive), invalid email → 422, PATCH 200/409/404 (incl. malformed uuid), DELETE 204 + `ON DELETE CASCADE` verified in the DB, alias add/remove with case-insensitive global uniqueness (self-clash 409), blank alias 422, 404s |
| `tests/test_parse.py` | 24 | §4.4/§5 — stubbed LLM payload expansion into `exact`/`suggested`/`unresolved`/`skipped`, `suggestions` ≤ 3, degraded warning passthrough, forced `degraded` when an LLM returns no drafts for non-empty text, defensive 200 on parser exception; real regex fallback (date + clock + venue + court + mentions, `MMM D` / `7:00 pm` / `@venue`, 2 h default duration, no date/time → no draft); prose-introduced mention lists ("Who's in: lina, mark", "Who's in? lina + macky and juan"); `parse_schedule` unconfigured / 429 / HTTP 500 / empty-LLM degradation paths; one router+fallback end-to-end run |
| `tests/test_sessions.py` | 31 | §4.2/§4.3/§5 — create persists + calendar sync (id stored, 201 shape, roster-resolved `attendees`, UTC instants passed to the client); 422 matrix (naive start/end incl. naive ISO strings, `end ≤ start`, inverted, empty title, bad attendee email) with no calendar call; calendar unconfigured → 503 and API failure → 502 both roll the row back; list newest first with `+08:00` offsets; PATCH patches the event, inverted-vs-stored-row → 422, `status:"cancelled"` deletes the event and clears the id, unsynced rows never call Calendar; DELETE soft-cancels (row kept, event deleted, id cleared), idempotent second DELETE, failure → 502 with rollback; cancelled sessions visible in the list; **a failed commit after a successful Calendar insert deletes the orphaned event (500 with a clear detail), and a failing cleanup is reported without masking the DB error** |
| `tests/test_calendar_service.py` | 22 | §5 — `build_event_body` mapping (`summary`, `Venue — Court 3` location, `{"dateTime","timeZone": DEFAULT_TIMEZONE}`, attendees, description, dedupe, naive→app-tz); `create_event` / `update_event` / `delete_event` all send **`sendUpdates="all"`**; missing credentials → `IntegrationNotConfigured`; `HttpError` → `CalendarSyncError` with status; update without an event id errors instead of duplicating; delete tolerates 404/410 and is a no-op without an id; `sync_health` configured/unconfigured |
| `tests/test_app.py` | 7 | §4/§4.5 — health, every advertised OpenAPI path under `/api/`, all 12 contract routes mounted (FastAPI 0.166 mounts routers lazily, so paths are read from `app.openapi()`), CORS allow-origin + credentials on GET and preflight, unknown path 404, OpenAPI builds |

Contract §7's required coverage is therefore fully present: alias normalization/matching
(exact, fuzzy, unresolved), player+alias CRUD including the `409` paths, auth guard
`401`/`403`, parse with a stubbed LLM payload **and** the degraded fallback, and session
create/patch/delete including the `cancelled` → calendar-delete path.

---

## 3. Live end-to-end smoke test

Real server, real HTTP, real SQLite file — no ASGI shortcuts:

```bash
cd backend
rm -f smoke.db
DATABASE_URL="sqlite+aiosqlite:///./smoke.db" \
ALLOWED_EMAIL="admin@test.local" \
SESSION_SECRET="smoke-secret" \
DEFAULT_TIMEZONE="Asia/Manila" \
GOOGLE_OAUTH_CLIENT_ID="" GOOGLE_OAUTH_CLIENT_SECRET="" GEMINI_API_KEY="" \
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8811 --log-level warning
```

Observed (server on `127.0.0.1:8811`, cookie minted with
`URLSafeTimedSerializer("smoke-secret").dumps({"email": "admin@test.local"})`):

| Request | Result |
| --- | --- |
| `GET /api/health` | `200 {"status":"ok"}` |
| `GET /api/auth/me` (no cookie) | `200 {"authenticated":false,"email":null}` |
| `GET /api/players` (no cookie) | `401` |
| `GET /api/auth/google/login` (no Google creds) | `503` with a `detail` naming `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` — clear error, no traceback |
| `POST /api/players` `{"display_name":"Lina Reyes","email":"lina@example.com"}` | `201` with uuid, lowercased email, `timezone: "Asia/Manila"`, `aliases: []`, tz-aware `created_at` |
| `POST /api/players/{id}/aliases` `{"alias":"lin"}` | `200`, `aliases: ["lin"]` (display form preserved) |
| `GET /api/players` | `200 {"players":[…]}` |
| `POST /api/sessions/parse` (`"Tuesday 7pm-9pm @ Paseo Verde Courts, Court 3\nPlayers: lin, juan"`, `reference_iso 2024-11-05T10:00:00+08:00`) | `200`, `degraded: true` + Gemini-not-configured warning, one draft: `start_at 2024-11-05T19:00:00+08:00`, `end_at …21:00:00`, `venue "Paseo Verde Courts"`, `court_label "Court 3"`, mentions `lin` → `exact` (Lina Reyes) and `juan` → `unresolved` |
| `POST /api/sessions` (valid body, Calendar unconfigured) | `503` with `detail` naming `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_CALENDAR_REFRESH_TOKEN` |
| `GET /api/sessions` afterwards | `200 {"sessions":[]}` — the failed sync left **no** orphan row (transaction rolled back) |
| `OPTIONS /api/sessions` (preflight from `http://localhost:5173`) | `access-control-allow-origin: http://localhost:5173`, `access-control-allow-credentials: true`, methods include `POST` |
| `GET /openapi.json` | `12` paths, all under `/api` |

Cleanup: the server was stopped and `backend/smoke.db` deleted (`ls smoke.db` →
`No such file or directory`). No Postgres container was started and no external API was
called (all Google/Gemini env values were deliberately empty).

The frontend production build was verified separately (`frontend/dist/index.html` +
hashed assets, row 5 of the matrix); the UI was not exercised against the live server in
this report because Google OAuth — the only way the SPA is gated in — requires real
Google credentials.

---

## 4. Contract audit

| Contract item | Status | Evidence |
| --- | --- | --- |
| §1 stack: FastAPI + SQLAlchemy 2.x async, Pydantic v2, `pydantic-settings`, no authlib, raw REST Gemini, `google-api-python-client`, Vite + React 18 + TS, plain CSS, `fetch` client | **PASS** | `backend/pyproject.toml`, `frontend/package.json`, `app/config.py`, `app/services/*.py`, `frontend/src/api/client.ts` |
| §2 env vars + defaults | **PASS** | `backend/.env.example` and `frontend/.env.example` match the contract table byte-for-byte; `Settings` accepts both Postgres and SQLite URLs; empty optional values never crash startup (smoke rows 4–6) |
| §3 portable DB types, natural keys, cascade delete | **PASS** | `app/models.py` (`sa.Uuid`, Python-side timestamps, `JSONB().with_variant`), normalized `alias` + `display_alias`, `cascade="all, delete-orphan"` + `passive_deletes=True`; cascade verified in `test_players.py` |
| §3 no migrations, `create_all()` on startup | **PASS** | `app/main.py` lifespan → `db.init_models()`; smoke test created `smoke.db` schema on boot |
| §4 API base path `/api`, JSON everywhere, `{"detail"}` errors, status codes | **PASS** | `test_app.py` (all OpenAPI paths under `/api`), `test_*.py` status assertions (401/403/404/409/422/429/502/503) |
| §4.1–§4.4 exact JSON shapes (`Player`, `Session`, `ParseResponse`, `SessionCreate/Update`) | **PASS** | `app/schemas.py`, `tests/test_schemas.py`, endpoint tests assert field names/values |
| §4.3 endpoint table (12 routes) | **PASS** | `test_app.py` route set; live `/openapi.json` listed all 12 |
| §4.3 `start_at`/`end_at` tz-aware, `end > start` (422) | **PASS** | router `_validate_window` + schema guards, `test_sessions.py` 422 matrix |
| §4.3 `PATCH status="cancelled"` deletes the event like `DELETE` | **PASS** | `test_patch_session_to_cancelled_deletes_event` |
| §4.4 parser semantics: `exact`/`suggested`/`unresolved`/`skipped`, `suggestions` ≤ 3, `confidence`, `save_alias` | **PASS** | `chat_parser.build_attendees` → router `_attendee_matches`; `test_parse.py` |
| §4.4 degraded fallback: `degraded: true` + warning, ≥ 1 draft when a date/time exists, never `[]` undegraded for non-empty text | **PASS** | `test_parse.py` (unconfigured, 429, 500, empty-LLM paths + live smoke) |
| §4.5 cookie name/flags/age, `require_admin`, `/me` never 401, CORS with credentials | **PASS** | `app/auth.py`, `test_auth.py`, `test_app.py`, live preflight |
| §5 `alias_resolution` single source of matching | **PASS** | imported by `chat_parser.py` and `routers/sessions.py`; no duplicated matcher |
| §5 `chat_parser` Gemini REST + `generationConfig` JSON schema, 429 retry then fallback | **PASS** | `_gemini_payload`/`_call_gemini`/`parse_schedule`; 429 path covered by tests |
| §5 `google_calendar`: `sendUpdates="all"` on every call, `asyncio.to_thread`, typed exceptions, event body mapping | **PASS** | `test_calendar_service.py` (all three operations assert `sendUpdates="all"`) |
| §5 "no orphaned event if the DB write fails after a successful insert" | **PASS** | `routers/sessions.py` commits inside the create handler and best-effort deletes the event on a DB failure; `test_sessions.py::test_failed_commit_deletes_the_orphaned_calendar_event` (cleanup succeeds) and `…cleanup_itself_fails` (cleanup failure reported, original error not masked), both asserting no row is left behind |
| §6 frontend typed client (`credentials: "include"`, `ApiError{status,detail}`), `getMe` gate, parse→review→save flow, pending/error states, roster manager, session list with edit/cancel | **PASS (code audit)** | `frontend/src/api/{types,client}.ts`, `App.tsx`, `DashboardPage.tsx`, components; `tsc --noEmit` + `vite build` clean. Not exercised in a browser (OAuth-gated) |
| §7 testing setup (`pytest-asyncio` auto, `ASGITransport`, sqlite memory, monkeypatched integrations) | **PASS** | `backend/pyproject.toml`, `tests/conftest.py` |
| §7 verification commands | **PASS** | matrix rows 1–6 |
| §8 no secrets committed, only `*.env.example` | **PASS** | `.gitignore` ignores `.env`/`.env.*` and un-ignores `.env.example`; repository contains only placeholder templates |
| §8 `plan.md` untouched | **PASS** | only `docs/VERIFICATION.md` and README corrections were made by QA |
| §8 every endpoint guarded except the three auth routes | **PASS** | `test_auth.py` guard matrix; `routers/*` use `Depends(require_admin)` |

---

## 5. Known deviations and limitations

These are real behaviours of the shipped code, recorded rather than "fixed" (the
application files belong to their owning tasks):

1. **Calendar scope differs between login and token helper.** `GET /api/auth/google/login`
   requests the broader `https://www.googleapis.com/auth/calendar` scope (so one consent
   can both mint the refresh token and prove identity), while
   `scripts/google_oauth_setup.py` requests `.../auth/calendar.events`. Both are
   sufficient for `events().insert/patch/delete`; a refresh token minted by either flow
   works. README §5 states this explicitly.
2. ~~A DB commit failure after a successful Calendar insert could orphan an event.~~
   **Resolved by task t9.** `routers/sessions.py` now commits inside the create handler; if
   that commit fails it rolls back and best-effort deletes the event it just created
   (logging cleanup failures without masking the original DB error, and answering `500`
   with a detail that says whether the event was removed). Covered by
   `test_sessions.py::test_failed_commit_deletes_the_orphaned_calendar_event` and
   `::test_failed_commit_reports_when_orphan_cleanup_itself_fails`; the 502/503
   failure-path rollback remains covered by the calendar-error tests.
3. **Schema-level aware-timestamp checks only inspect real `datetime` objects.**
   `SessionCreate` / `SessionUpdate` / `ParseRequest` reject naive datetimes, and the
   routers' `_validate_window` / `_parse_reference` correctly turn naive ISO *strings*
   into `422` (respectively coerce them), so the API contract holds — but the Pydantic
   models alone would accept a naive string. `DraftSession` likewise coerces naive strings
   only through the router's `_draft_time`.
4. ~~Regex fallback mention extraction was line/list-oriented.~~ **Resolved by task t5**:
   "Players: lin, macky, juan", one-name-per-line lists **and** prose introductions such as
   "Who's in: lina, mark" / "Who's in? lina + macky and juan" now resolve into attendees
   (`test_parse.py::test_fallback_reads_mentions_introduced_by_prose` and
   `::test_fallback_reads_question_form_and_plus_and_separators`). Mentions the parser
   cannot confidently attribute still stay as notes for manual review. Saving is never blocked — unknown mentions stay
   `unresolved`/`suggested` for manual resolution in the UI.
5. **`HTTP_422_UNPROCESSABLE_ENTITY` is deprecated by the installed Starlette.** Response
   codes are unchanged (`422`), and the current test run is warning-free; a future Starlette
   release may require `HTTP_422_UNPROCESSABLE_CONTENT`.
6. **`npm audit` reports dev-toolchain advisories** (vite 5.x/esbuild dev server). None of
   those packages ship in the production bundle (`dist/`); the built output is 177 kB JS +
   9 kB CSS of first-party code plus React.

---

## 6. Re-running this verification

```bash
# backend
cd backend
.venv/bin/python -m pytest -q                    # 197 passed

# frontend
cd ../frontend
npx tsc --noEmit                                 # clean
npm run build                                    # dist/ emitted

# compose
cd ..
docker compose config -q                         # valid

# live smoke (port 8811, SQLite file, cleaned up afterwards)
cd backend
rm -f smoke.db
DATABASE_URL="sqlite+aiosqlite:///./smoke.db" ALLOWED_EMAIL="admin@test.local" \
SESSION_SECRET="smoke-secret" DEFAULT_TIMEZONE="Asia/Manila" \
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8811
# …in another shell: exercise /api/health, /api/auth/me, /api/players, /api/sessions/parse
# afterwards: stop the server and `rm -f backend/smoke.db`
```

To do a *real* Google end-to-end run, set `ALLOWED_EMAIL`, `GOOGLE_OAUTH_CLIENT_ID`,
`GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_CALENDAR_REFRESH_TOKEN` (from
`scripts/google_oauth_setup.py`) and `GEMINI_API_KEY` in `backend/.env`, start Postgres
with `docker compose up -d`, and follow README §2–§7. That path was intentionally not
exercised here: it needs live Google credentials and would create real calendar invites.
