/**
 * TypeScript mirrors of the JSON contract in `docs/CONTRACT.md` §4.1–§4.4.
 * Field names must stay identical to the backend payloads — do not rename.
 */

/** `"confirmed" | "cancelled"` — CONTRACT §4.2. */
export type SessionStatus = "confirmed" | "cancelled";

/** How a chat mention was matched against the roster — CONTRACT §4.4. */
export type MatchType = "exact" | "suggested" | "unresolved" | "skipped";

/** CONTRACT §4.1 `Player`. */
export interface Player {
  id: string;
  display_name: string;
  email: string;
  timezone: string;
  /** Display forms as the user typed them, sorted. */
  aliases: string[];
  created_at: string;
}

/** CONTRACT §4.4 attendee entry of a draft. */
export interface MentionMatch {
  /** Exactly as it appeared in the chat text. */
  mention: string;
  match_type: MatchType;
  /** Set for `exact` (always) and `suggested` (best guess). */
  player: Player | null;
  /** Up to 3 candidates; `[]` unless `match_type === "suggested"`. */
  suggestions: Player[];
  /** 0..1; 0.0 for unresolved/skipped. */
  confidence: number;
  /** Hint only — the UI decides whether the alias is persisted. */
  save_alias: boolean;
}

/** CONTRACT §4.2 `Session`. */
export interface Session {
  id: string;
  title: string;
  venue: string;
  court_label: string;
  /** tz-aware ISO 8601, always. */
  start_at: string;
  end_at: string;
  attendee_emails: string[];
  /** Resolved from the roster; `[]` when an email is unknown. */
  attendees: Player[];
  status: SessionStatus;
  google_event_id: string | null;
  created_at: string;
  updated_at: string;
}

/** CONTRACT §4.4 draft session produced by `POST /api/sessions/parse`. */
export interface DraftSession {
  /** Stable per-response id, used as a React key. */
  id: string;
  title: string;
  venue: string;
  court_label: string;
  start_at: string;
  end_at: string;
  notes: string | null;
  attendees: MentionMatch[];
}

/** CONTRACT §4.4 `ParseResponse`. */
export interface ParseResponse {
  drafts: DraftSession[];
  degraded: boolean;
  warning: string | null;
}

/** CONTRACT §4.3 `GET /api/auth/me` — never 401. */
export interface AuthMe {
  authenticated: boolean;
  email: string | null;
}

/** CONTRACT §4.3 `SessionCreate`. */
export interface SessionCreate {
  title: string;
  venue: string;
  court_label: string;
  start_at: string;
  end_at: string;
  attendee_emails: string[];
}

/** CONTRACT §4.3 `SessionUpdate` — absent field means "leave unchanged". */
export interface SessionUpdate {
  title?: string;
  venue?: string;
  court_label?: string;
  start_at?: string;
  end_at?: string;
  attendee_emails?: string[];
  status?: SessionStatus;
}

/** CONTRACT §4.3 `POST /api/players`. */
export interface PlayerCreate {
  display_name: string;
  email: string;
  timezone?: string;
}

/** CONTRACT §4.3 `PATCH /api/players/{player_id}`. */
export interface PlayerUpdate {
  display_name?: string;
  email?: string;
  timezone?: string;
}

/** CONTRACT §4.3 `POST /api/sessions/parse` body. */
export interface ParseRequest {
  raw_text: string;
  reference_iso: string;
}

/** Envelopes returned by the list endpoints — CONTRACT §4.3. */
export interface PlayersResponse {
  players: Player[];
}

export interface SessionsResponse {
  sessions: Session[];
}
