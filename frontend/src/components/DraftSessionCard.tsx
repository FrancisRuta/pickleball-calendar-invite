import type { ChangeEvent, ReactNode } from "react";

import type { Player } from "../api/types";
import {
  attendeesToEmails,
  hasBlockingAttendees,
  pendingAttendees,
  type EditableAttendee,
  type EditableDraft,
} from "../lib/draft";
import { browserTimezone, isLocalInputValid } from "../lib/datetime";
import UnresolvedMentionResolver from "./UnresolvedMentionResolver";

export interface DraftSessionCardProps {
  draft: EditableDraft;
  /** Full roster, passed through to the resolver. */
  players: Player[];
  /** A `POST /api/sessions` call is in flight for this draft. */
  saving: boolean;
  /** Save error text from the last attempt. */
  error: string | null;
  onChange: (patch: Partial<EditableDraft>) => void;
  onAttendeeChange: (attendeeKey: string, patch: Partial<EditableAttendee>) => void;
  onAcceptSuggestion: (attendeeKey: string, player: Player) => void;
  onLinkExisting: (attendeeKey: string, playerId: string, saveAlias: boolean) => Promise<void>;
  onQuickAdd: (
    attendeeKey: string,
    displayName: string,
    email: string,
    saveAlias: boolean,
  ) => Promise<void>;
  onSkip: (attendeeKey: string) => void;
  onUnskip: (attendeeKey: string) => void;
  onRemoveAttendee: (attendeeKey: string) => void;
  onSave: () => void;
  onDismiss: () => void;
}

const MATCH_LABELS: Record<EditableAttendee["matchType"], string> = {
  exact: "matched",
  suggested: "suggested",
  unresolved: "unresolved",
  skipped: "skipped",
};

function attendeeBadgeClass(attendee: EditableAttendee): string {
  if (attendee.skipped) {
    return "badge badge-muted";
  }
  if (attendee.player !== null) {
    return "badge badge-ok";
  }
  if (attendee.matchType === "suggested") {
    return "badge badge-warn";
  }
  return "badge badge-danger";
}

/** One parsed draft session, editable before saving. */
export default function DraftSessionCard({
  draft,
  players,
  saving,
  error,
  onChange,
  onAttendeeChange,
  onAcceptSuggestion,
  onLinkExisting,
  onQuickAdd,
  onSkip,
  onUnskip,
  onRemoveAttendee,
  onSave,
  onDismiss,
}: DraftSessionCardProps) {
  const attendees = draft.attendees;
  const unresolved = pendingAttendees(draft);
  const blocked = hasBlockingAttendees(draft);
  const emails = attendeesToEmails(attendees);
  const timesValid = isLocalInputValid(draft.startLocal) && isLocalInputValid(draft.endLocal);
  const canSave = !saving && !blocked && draft.title.trim().length > 0 && timesValid;

  return (
    <article className="card draft-card" aria-label={`Draft: ${draft.title || "untitled"}`}>
      <header className="card-header draft-header">
        <div>
          <h3>{draft.title.trim().length > 0 ? draft.title : "Untitled session"}</h3>
          <p className="muted">
            Draft <code>{draft.id}</code>
            {draft.notes !== null && draft.notes.trim().length > 0 ? ` · ${draft.notes}` : ""}
          </p>
        </div>
        <button
          type="button"
          className="button button-ghost button-small"
          onClick={onDismiss}
          disabled={saving}
          title="Discard this draft"
        >
          Discard
        </button>
      </header>

      <div className="grid-2">
        <label className="field">
          <span className="field-label">Title</span>
          <input
            className="input"
            value={draft.title}
            onChange={(event: ChangeEvent<HTMLInputElement>) =>
              onChange({ title: event.target.value })
            }
            disabled={saving}
          />
        </label>
        <label className="field">
          <span className="field-label">Venue</span>
          <input
            className="input"
            value={draft.venue}
            onChange={(event: ChangeEvent<HTMLInputElement>) =>
              onChange({ venue: event.target.value })
            }
            disabled={saving}
            placeholder="Paseo Verde Courts"
          />
        </label>
        <label className="field">
          <span className="field-label">Court label</span>
          <input
            className="input"
            value={draft.court_label}
            onChange={(event: ChangeEvent<HTMLInputElement>) =>
              onChange({ court_label: event.target.value })
            }
            disabled={saving}
            placeholder="Court 3"
          />
        </label>
        <div className="field-grid">
          <label className="field">
            <span className="field-label">Starts</span>
            <input
              className="input"
              type="datetime-local"
              value={draft.startLocal}
              onChange={(event: ChangeEvent<HTMLInputElement>) =>
                onChange({ startLocal: event.target.value })
              }
              disabled={saving}
            />
          </label>
          <label className="field">
            <span className="field-label">Ends</span>
            <input
              className="input"
              type="datetime-local"
              value={draft.endLocal}
              onChange={(event: ChangeEvent<HTMLInputElement>) =>
                onChange({ endLocal: event.target.value })
              }
              disabled={saving}
            />
          </label>
        </div>
      </div>

      <p className="hint">
        Times are sent as tz-aware ISO 8601 using the browser offset ({browserTimezone()}).
      </p>

      <section className="attendees" aria-labelledby={`attendees-${draft.id}`}>
        <h4 id={`attendees-${draft.id}`}>Attendees</h4>

        {attendees.length === 0 ? (
          <p className="muted">No attendees were found in this message.</p>
        ) : (
          <ul className="attendee-list">
            {attendees.map((attendee) => (
              <li key={attendee.key} className={attendee.skipped ? "attendee is-skipped" : "attendee"}>
                <div className="attendee-head">
                  <div className="attendee-who">
                    <code className="mention">{attendee.mention}</code>
                    <span className={attendeeBadgeClass(attendee)}>
                      {attendee.confirmed && attendee.matchType === "suggested"
                        ? "confirmed"
                        : MATCH_LABELS[attendee.matchType]}
                    </span>
                    {attendee.matchType === "suggested" && !attendee.confirmed ? (
                      <span className="confidence">
                        {Math.round(attendee.confidence * 100)}% match
                      </span>
                    ) : null}
                  </div>
                  <div className="attendee-actions">
                    {attendee.skipped ? (
                      <button
                        type="button"
                        className="button button-ghost button-small"
                        onClick={() => onUnskip(attendee.key)}
                        disabled={saving || attendee.busy}
                      >
                        Undo skip
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="button button-ghost button-small"
                      onClick={() => onRemoveAttendee(attendee.key)}
                      disabled={saving || attendee.busy}
                      title="Remove this attendee from the list"
                    >
                      Remove
                    </button>
                  </div>
                </div>

                {attendee.player !== null ? (
                  <div className="attendee-resolved">
                    <span className="player-name">{attendee.player.display_name}</span>
                    <span className="player-email">{attendee.player.email}</span>
                    <label className="checkbox">
                      <input
                        type="checkbox"
                        checked={attendee.saveAlias}
                        onChange={(event: ChangeEvent<HTMLInputElement>) =>
                          onAttendeeChange(attendee.key, { saveAlias: event.target.checked })
                        }
                        disabled={saving || attendee.busy}
                      />
                      <span>Save alias on save</span>
                    </label>
                  </div>
                ) : null}

                {attendee.matchType === "suggested" && attendee.player !== null ? (
                  <div className="suggestions">
                    <span className="field-label">Suggested matches</span>
                    <div className="row-actions">
                      {attendee.confirmed ? (
                        <span className="muted">Match confirmed</span>
                      ) : (
                        <button
                          type="button"
                          className="button button-small"
                          onClick={() => {
                            const player = attendee.player;
                            if (player !== null) {
                              onAcceptSuggestion(attendee.key, player);
                            }
                          }}
                          disabled={saving || attendee.busy}
                        >
                          Accept {attendee.player.display_name}
                        </button>
                      )}
                      {attendee.suggestions
                        .filter((candidate) => candidate.id !== attendee.player?.id)
                        .map((candidate) => (
                          <button
                            key={candidate.id}
                            type="button"
                            className="button button-ghost button-small"
                            onClick={() => onAcceptSuggestion(attendee.key, candidate)}
                            disabled={saving || attendee.busy}
                          >
                            Use {candidate.display_name}
                          </button>
                        ))}
                    </div>
                  </div>
                ) : null}

                {!attendee.skipped && attendee.player === null ? (
                  <UnresolvedMentionResolver
                    mention={attendee.mention}
                    players={players}
                    busy={attendee.busy || saving}
                    error={attendee.error}
                    onLinkExisting={(playerId, saveAlias) =>
                      onLinkExisting(attendee.key, playerId, saveAlias)
                    }
                    onQuickAdd={(displayName, email, saveAlias) =>
                      onQuickAdd(attendee.key, displayName, email, saveAlias)
                    }
                    onSkip={() => onSkip(attendee.key)}
                  />
                ) : null}
              </li>
            ))}
          </ul>
        )}

        {attendeeSummary(emails.length, unresolved.length)}
      </section>

      {error !== null ? (
        <p className="error-text" role="alert">
          {error}
        </p>
      ) : null}

      <div className="row-actions">
        <button
          type="button"
          className="button"
          onClick={onSave}
          disabled={!canSave}
          title={blocked ? "Resolve or skip every unresolved mention first" : undefined}
        >
          {saving ? "Saving…" : "Save session"}
        </button>
        <button
          type="button"
          className="button button-secondary"
          onClick={onDismiss}
          disabled={saving}
        >
          Discard draft
        </button>
      </div>
    </article>
  );
}

function attendeeSummary(emailCount: number, unresolvedCount: number): ReactNode {
  return (
    <p className="hint">
      {emailCount} email{emailCount === 1 ? "" : "s"} will be added to the Google Calendar invite.
      {unresolvedCount > 0
        ? ` ${unresolvedCount} mention${unresolvedCount === 1 ? "" : "s"} still need${
            unresolvedCount === 1 ? "s" : ""
          } resolving or skipping.`
        : ""}
    </p>
  );
}
