# Pickleball Schedule & Google Calendar Sync — Build Plan

## 1. Overview & Goals
A self-hosted **Python (FastAPI)** + **React (TypeScript)** + **PostgreSQL** web app designed for a single admin user (`ALLOWED_EMAIL`) to turn messy Messenger group chat text into structured pickleball sessions and dispatch Google Calendar invites automatically.

### Key Scope Decisions
* **No public RSVP links or waitlists:** Attendance is already confirmed in Messenger; the app focuses on parsing, reviewing, saving, and syncing calendar invites.
* **Single-user access locally:** Protected via Google OAuth (`ALLOWED_EMAIL` check) so only you can access the UI, roster emails, parser, and Google Calendar sync.
* **No separate `courts` table:** `venue` and `court_label` are stored directly on `sessions`.
* **Free-tier LLM:** Uses the Google Gemini API free tier via Google AI Studio (no billing account attached, preventing unexpected charges; handles HTTP `429` rate limits gracefully).

---

## 2. System Architecture
* **Frontend (`frontend/`):** React + TypeScript UI for pasting chat text, editing draft session cards, resolving unknown player mentions, managing the player/alias roster, and viewing/updating saved sessions.
* **Backend (`backend/`):** FastAPI + SQLAlchemy + Pydantic service handling auth guard, alias resolution, Gemini structured extraction, PostgreSQL persistence, and Google Calendar API calls.
* **Database (`PostgreSQL`):** Local database running via Docker Compose or native install, storing players, aliases, and sessions.
* **External APIs:**
  * **Google Gemini API (Free Tier):** Structured JSON extraction of schedule details and player mentions.
  * **Google Calendar API:** Creates (`events().insert`), updates (`events().patch`), and cancels (`events().delete`) calendar events with `sendUpdates="all"`.

---

## 3. Database Schema (PostgreSQL)

### `players`
* `id` (UUID / PK)
* `display_name` (VARCHAR, not null)
* `email` (VARCHAR, unique, not null)
* `timezone` (VARCHAR, default `'Asia/Manila'`)
* `created_at` (TIMESTAMPTZ, default `now()`)

### `player_aliases`
* `id` (SERIAL / PK)
* `player_id` (UUID / FK -> `players.id`, `ON DELETE CASCADE`)
* `alias` (VARCHAR, unique case-insensitive, not null)

### `sessions`
* `id` (UUID / PK)
* `title` (VARCHAR, not null)
* `venue` (VARCHAR, default `""`)
* `court_label` (VARCHAR, default `""`)
* `start_at` (TIMESTAMPTZ, not null)
* `end_at` (TIMESTAMPTZ, not null)
* `attendee_emails` (JSONB, list of resolved email strings)
* `status` (VARCHAR: `'confirmed'` | `'cancelled'`, default `'confirmed'`)
* `google_event_id` (VARCHAR, nullable — used for idempotent updates/cancellations)
* `created_at` (TIMESTAMPTZ, default `now()`)
* `updated_at` (TIMESTAMPTZ, default `now()`)

---

## 4. Project Directory Structure

```text
pickleball-sync/
├── docker-compose.yml
├── plan.md
├── backend/
│   ├── pyproject.toml
│   ├── .env.example
│   ├── app/
│   │   ├── main.py
│   │   ├── config.py
│   │   ├── db.py
│   │   ├── models.py
│   │   ├── schemas.py
│   │   ├── auth.py
│   │   ├── services/
│   │   │   ├── chat_parser.py
│   │   │   └── google_calendar.py
│   │   └── routers/
│   │       ├── auth.py
│   │       ├── players.py
│   │       └── sessions.py
│   └── tests/
└── frontend/
    ├── package.json
    ├── .env.example
    └── src/
        ├── api/client.ts
        ├── components/
        │   ├── ChatImporter.tsx
        │   ├── DraftSessionCard.tsx
        │   ├── UnresolvedMentionResolver.tsx
        │   ├── RosterManager.tsx
        │   └── SessionList.tsx
        ├── pages/
        │   └── DashboardPage.tsx
        └── App.tsx
```

---

## 5. API Endpoints (FastAPI)

* `GET /api/auth/google/login` & `GET /api/auth/google/callback` — Completes Google OAuth flow and sets a session cookie only if the authenticated email matches `ALLOWED_EMAIL`.
* `GET /api/auth/me` — Returns current authenticated admin status.
* `GET / POST / DELETE /api/players` — Lists, creates, or removes players and their associated aliases.
* `POST /api/sessions/parse` — Accepts `{"raw_text": "...", "reference_iso": "..."}`, loads known aliases, calls Gemini structured output, resolves matched players, and flags unmatched mentions.
* `POST /api/sessions` — Saves a confirmed session to PostgreSQL and creates the Google Calendar event (`sendUpdates="all"`), storing `google_event_id`.
* `PATCH /api/sessions/{session_id}` — Updates session details/attendees in PostgreSQL and patches the existing Google Calendar event.
* `DELETE /api/sessions/{session_id}` — Marks session `'cancelled'` (or deletes) and removes/cancels the Google Calendar event (`sendUpdates="all"`).

---

## 6. Unknown Alias Decision Tree

1. **Exact / case-insensitive match in `player_aliases`:** Automatically attach the linked `Player` (`display_name` + `email`) to the draft session.
2. **Close / fuzzy match in `players.display_name` or `player_aliases.alias`:** Surface as a suggested match in `DraftSessionCard.tsx` so you can confirm with one click (and optionally save the alias) or reject it.
3. **Unresolved mention:** Display in `UnresolvedMentionResolver.tsx` with three actions:
   * **Link existing player:** Select a player from the roster and optionally save the mention as a new alias.
   * **Quick-add new player:** Enter `display_name` and `email`, create the player + alias, and attach to the draft.
   * **Skip / headcount only:** Leave off the Google Calendar `attendees` list so the session can still be saved without blocking.

---

## 7. Build Phases & Milestones

1. **Foundation & Auth:** Set up `docker-compose.yml` (PostgreSQL), SQLAlchemy models, Pydantic schemas, and single-user `ALLOWED_EMAIL` auth guard.
2. **Roster & Aliases:** Build `/api/players` endpoints and `RosterManager.tsx` to add/edit players and nicknames.
3. **AI Chat Parser + Alias Fallback:** Implement `chat_parser.py` with Gemini structured JSON output, HTTP `429` handling, and `ChatImporter.tsx` / `DraftSessionCard.tsx` / `UnresolvedMentionResolver.tsx`.
4. **Google Calendar Sync:** Implement `google_calendar.py` (`insert`, `patch`, `delete` with `sendUpdates="all"`) and wire it to session create, edit, and cancel actions.
5. **Testing & Polish:** Add `pytest` tests for alias resolution and session CRUD/sync logic, document setup in `README.md`, and verify end-to-end flow locally.