import { useState, type ChangeEvent } from "react";

import type { Session, SessionUpdate } from "../api/types";
import {
  formatDate,
  formatTimeRange,
  isAfter,
  isLocalInputValid,
  isoToLocalInput,
  localInputToIso,
} from "../lib/datetime";

export interface SessionListProps {
  sessions: Session[];
  loading: boolean;
  /** Session id with an in-flight PATCH/DELETE. */
  busyId: string | null;
  /** Error text from the last session mutation. */
  error: string | null;
  /** Each handler resolves to `true` when the mutation succeeded. */
  onUpdate: (sessionId: string, patch: SessionUpdate) => Promise<boolean>;
  onCancel: (sessionId: string) => Promise<boolean>;
}

interface EditForm {
  title: string;
  venue: string;
  court_label: string;
  startLocal: string;
  endLocal: string;
  emails: string;
}

function toEditForm(session: Session): EditForm {
  return {
    title: session.title,
    venue: session.venue,
    court_label: session.court_label,
    startLocal: isoToLocalInput(session.start_at),
    endLocal: isoToLocalInput(session.end_at),
    emails: session.attendee_emails.join(", "),
  };
}

function parseEmails(text: string): string[] {
  const seen = new Set<string>();
  const emails: string[] = [];

  for (const part of text.split(/[,;\s]+/)) {
    const trimmed = part.trim();
    if (trimmed.length === 0) {
      continue;
    }
    const normalized = trimmed.toLowerCase();
    if (seen.has(normalized)) {
      continue;
    }
    seen.add(normalized);
    emails.push(trimmed);
  }

  return emails;
}

function sortNewestFirst(sessions: Session[]): Session[] {
  return [...sessions].sort(
    (left, right) => new Date(right.start_at).getTime() - new Date(left.start_at).getTime(),
  );
}

/** Saved sessions with inline edit (PATCH) and cancel (DELETE). */
export default function SessionList({
  sessions,
  loading,
  busyId,
  error,
  onUpdate,
  onCancel,
}: SessionListProps) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [form, setForm] = useState<EditForm | null>(null);
  const [formError, setFormError] = useState<string | null>(null);

  function startEdit(session: Session): void {
    setEditingId(session.id);
    setForm(toEditForm(session));
    setFormError(null);
  }

  function cancelEdit(): void {
    setEditingId(null);
    setForm(null);
    setFormError(null);
  }

  function patchForm(patch: Partial<EditForm>): void {
    setForm((current) => (current === null ? current : { ...current, ...patch }));
  }

  async function handleSave(sessionId: string): Promise<void> {
    if (form === null) {
      return;
    }
    if (form.title.trim().length === 0) {
      setFormError("Title is required.");
      return;
    }
    if (!isLocalInputValid(form.startLocal) || !isLocalInputValid(form.endLocal)) {
      setFormError("Both a start and an end date/time are required.");
      return;
    }

    const startIso = localInputToIso(form.startLocal);
    const endIso = localInputToIso(form.endLocal);
    if (!isAfter(endIso, startIso)) {
      setFormError("End time must be after the start time.");
      return;
    }

    setFormError(null);
    const saved = await onUpdate(sessionId, {
      title: form.title.trim(),
      venue: form.venue.trim(),
      court_label: form.court_label.trim(),
      start_at: startIso,
      end_at: endIso,
      attendee_emails: parseEmails(form.emails),
    });
    if (saved) {
      cancelEdit();
    }
  }

  function handleCancel(session: Session): void {
    const confirmed = window.confirm(
      `Cancel "${session.title}"? The Google Calendar event will be removed and attendees notified.`,
    );
    if (confirmed) {
      void onCancel(session.id);
    }
  }

  const ordered = sortNewestFirst(sessions);

  return (
    <section className="card" aria-labelledby="sessions-heading">
      <header className="card-header">
        <h2 id="sessions-heading">Saved sessions</h2>
        <p className="muted">Newest start time first. Edits patch the existing calendar event.</p>
      </header>

      {error !== null ? (
        <p className="error-text" role="alert">
          {error}
        </p>
      ) : null}

      {loading ? (
        <p className="muted">Loading sessions…</p>
      ) : ordered.length === 0 ? (
        <p className="muted">No sessions saved yet. Parse some chat text to create one.</p>
      ) : (
        <ul className="session-list">
          {ordered.map((session) => {
            const cancelled = session.status === "cancelled";
            const busy = busyId === session.id;
            const editing = editingId === session.id && form !== null;

            return (
              <li
                key={session.id}
                className={`session-row${cancelled ? " is-cancelled" : ""}`}
                aria-label={`${session.title} (${session.status})`}
              >
                <div className="session-head">
                  <div>
                    <h3 className="session-title">
                      {session.title}
                      <span className={cancelled ? "badge badge-muted" : "badge badge-ok"}>
                        {session.status}
                      </span>
                      {session.google_event_id !== null ? (
                        <span className="badge badge-info" title={session.google_event_id}>
                          synced
                        </span>
                      ) : (
                        <span className="badge badge-warn">not synced</span>
                      )}
                    </h3>
                    <p className="session-meta">
                      <strong>{formatDate(session.start_at)}</strong> ·{" "}
                      {formatTimeRange(session.start_at, session.end_at)}
                    </p>
                    <p className="session-meta">
                      {session.venue.trim().length > 0 ? session.venue : "Venue TBD"}
                      {session.court_label.trim().length > 0 ? ` — ${session.court_label}` : ""}
                    </p>
                    <p className="session-meta muted small">
                      {session.attendee_emails.length === 0
                        ? "No attendees"
                        : `${session.attendee_emails.length} attendee${
                            session.attendee_emails.length === 1 ? "" : "s"
                          }: ${session.attendee_emails.join(", ")}`}
                    </p>
                  </div>

                  <div className="row-actions">
                    {editing ? (
                      <button
                        type="button"
                        className="button button-ghost button-small"
                        onClick={cancelEdit}
                        disabled={busy}
                      >
                        Close
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="button button-ghost button-small"
                        onClick={() => startEdit(session)}
                        disabled={busy || cancelled}
                      >
                        Edit
                      </button>
                    )}
                    <button
                      type="button"
                      className="button button-ghost button-small danger"
                      onClick={() => handleCancel(session)}
                      disabled={busy || cancelled}
                    >
                      {busy ? "Working…" : cancelled ? "Cancelled" : "Cancel session"}
                    </button>
                  </div>
                </div>

                {editing && form !== null ? (
                  <div className="session-edit stack">
                    <div className="grid-2">
                      <label className="field">
                        <span className="field-label">Title</span>
                        <input
                          className="input"
                          value={form.title}
                          onChange={(event: ChangeEvent<HTMLInputElement>) =>
                            patchForm({ title: event.target.value })
                          }
                          disabled={busy}
                        />
                      </label>
                      <label className="field">
                        <span className="field-label">Venue</span>
                        <input
                          className="input"
                          value={form.venue}
                          onChange={(event: ChangeEvent<HTMLInputElement>) =>
                            patchForm({ venue: event.target.value })
                          }
                          disabled={busy}
                        />
                      </label>
                      <label className="field">
                        <span className="field-label">Court label</span>
                        <input
                          className="input"
                          value={form.court_label}
                          onChange={(event: ChangeEvent<HTMLInputElement>) =>
                            patchForm({ court_label: event.target.value })
                          }
                          disabled={busy}
                        />
                      </label>
                      <div className="field-grid">
                        <label className="field">
                          <span className="field-label">Starts</span>
                          <input
                            className="input"
                            type="datetime-local"
                            value={form.startLocal}
                            onChange={(event: ChangeEvent<HTMLInputElement>) =>
                              patchForm({ startLocal: event.target.value })
                            }
                            disabled={busy}
                          />
                        </label>
                        <label className="field">
                          <span className="field-label">Ends</span>
                          <input
                            className="input"
                            type="datetime-local"
                            value={form.endLocal}
                            onChange={(event: ChangeEvent<HTMLInputElement>) =>
                              patchForm({ endLocal: event.target.value })
                            }
                            disabled={busy}
                          />
                        </label>
                      </div>
                    </div>

                    <label className="field">
                      <span className="field-label">Attendee emails</span>
                      <input
                        className="input"
                        value={form.emails}
                        onChange={(event: ChangeEvent<HTMLInputElement>) =>
                          patchForm({ emails: event.target.value })
                        }
                        placeholder="comma-separated emails"
                        disabled={busy}
                      />
                    </label>

                    {formError !== null ? (
                      <p className="error-text" role="alert">
                        {formError}
                      </p>
                    ) : null}

                    <div className="row-actions">
                      <button
                        type="button"
                        className="button button-small"
                        onClick={() => {
                          void handleSave(session.id);
                        }}
                        disabled={busy}
                      >
                        {busy ? "Saving…" : "Save changes"}
                      </button>
                      <button
                        type="button"
                        className="button button-secondary button-small"
                        onClick={cancelEdit}
                        disabled={busy}
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
