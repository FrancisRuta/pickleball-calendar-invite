/**
 * Editable (client-side) draft model plus the conversions between it, the parse
 * response (`DraftSession` / `MentionMatch`, CONTRACT §4.4) and the create
 * payload (`SessionCreate`, CONTRACT §4.3).
 */

import type { DraftSession, MatchType, Player, SessionCreate } from "../api/types";
import { isAfter, isLocalInputValid, isoToLocalInput, localInputToIso } from "./datetime";

/** One attendee row of an editable draft. */
export interface EditableAttendee {
  /** Stable React key (draft id + index + mention). */
  key: string;
  /** Mention text exactly as it appeared in the chat. */
  mention: string;
  matchType: MatchType;
  /** Chosen player, or `null` while unresolved. */
  player: Player | null;
  suggestions: Player[];
  confidence: number;
  /** Whether the mention should be persisted as an alias on save. */
  saveAlias: boolean;
  /** Skip / headcount only — never sent in `attendee_emails`. */
  skipped: boolean;
  /** A `suggested` row the user explicitly confirmed. */
  confirmed: boolean;
  /** Alias save / quick-add in flight. */
  busy: boolean;
  /** Row-level error text from a failed resolution action. */
  error: string | null;
}

/** One editable draft session rendered by `DraftSessionCard`. */
export interface EditableDraft {
  id: string;
  title: string;
  venue: string;
  court_label: string;
  /** `datetime-local` value in the browser timezone. */
  startLocal: string;
  endLocal: string;
  notes: string | null;
  attendees: EditableAttendee[];
}

export function toEditableAttendee(
  mention: string,
  matchType: MatchType,
  player: Player | null,
  suggestions: Player[],
  confidence: number,
  saveAlias: boolean,
  index: number,
  draftId: string,
): EditableAttendee {
  return {
    key: `${draftId}::${index}::${mention}`,
    mention,
    matchType,
    player,
    suggestions,
    confidence,
    saveAlias,
    skipped: matchType === "skipped",
    confirmed: false,
    busy: false,
    error: null,
  };
}

/** `DraftSession` (parse response) → editable draft. */
export function toEditableDraft(draft: DraftSession): EditableDraft {
  return {
    id: draft.id,
    title: draft.title ?? "",
    venue: draft.venue ?? "",
    court_label: draft.court_label ?? "",
    startLocal: isoToLocalInput(draft.start_at),
    endLocal: isoToLocalInput(draft.end_at),
    notes: draft.notes,
    attendees: draft.attendees.map((attendee, index) =>
      toEditableAttendee(
        attendee.mention,
        attendee.match_type,
        attendee.player,
        attendee.suggestions ?? [],
        attendee.confidence,
        attendee.save_alias,
        index,
        draft.id,
      ),
    ),
  };
}

/**
 * Emails for the Google Calendar attendee list: resolved, non-skipped rows
 * only, de-duplicated case-insensitively and in row order.
 */
export function attendeesToEmails(attendees: EditableAttendee[]): string[] {
  const seen = new Set<string>();
  const emails: string[] = [];

  for (const attendee of attendees) {
    if (attendee.skipped || attendee.player === null) {
      continue;
    }
    const email = attendee.player.email.trim();
    if (email.length === 0) {
      continue;
    }
    const normalized = email.toLowerCase();
    if (seen.has(normalized)) {
      continue;
    }
    seen.add(normalized);
    emails.push(email);
  }

  return emails;
}

/** Rows that must be resolved (link / quick-add / skip) before saving. */
export function pendingAttendees(draft: EditableDraft): EditableAttendee[] {
  return draft.attendees.filter((attendee) => !attendee.skipped && attendee.player === null);
}

/** True while saving would be blocked by unresolved attendee rows. */
export function hasBlockingAttendees(draft: EditableDraft): boolean {
  return pendingAttendees(draft).length > 0;
}

/** Human-readable reason the draft cannot be saved yet, or `null` when valid. */
export function validateDraft(draft: EditableDraft): string | null {
  if (draft.title.trim().length === 0) {
    return "Title is required.";
  }
  if (!isLocalInputValid(draft.startLocal)) {
    return "Pick a valid start date and time.";
  }
  if (!isLocalInputValid(draft.endLocal)) {
    return "Pick a valid end date and time.";
  }

  const startIso = localInputToIso(draft.startLocal);
  const endIso = localInputToIso(draft.endLocal);
  if (!isAfter(endIso, startIso)) {
    return "End time must be after the start time.";
  }
  if (hasBlockingAttendees(draft)) {
    const names = pendingAttendees(draft)
      .map((attendee) => `"${attendee.mention}"`)
      .join(", ");
    return `Resolve or skip the remaining mention${pendingAttendees(draft).length > 1 ? "s" : ""}: ${names}.`;
  }

  return null;
}

/** Editable draft → `POST /api/sessions` payload (CONTRACT §4.3). */
export function draftToPayload(draft: EditableDraft): SessionCreate {
  const error = validateDraft(draft);
  if (error !== null) {
    throw new Error(error);
  }

  return {
    title: draft.title.trim(),
    venue: draft.venue.trim(),
    court_label: draft.court_label.trim(),
    start_at: localInputToIso(draft.startLocal),
    end_at: localInputToIso(draft.endLocal),
    attendee_emails: attendeesToEmails(draft.attendees),
  };
}
