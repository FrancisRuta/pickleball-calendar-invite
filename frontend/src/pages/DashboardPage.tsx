import { useCallback, useEffect, useRef, useState } from "react";

import * as api from "../api/client";
import { toApiError } from "../api/client";
import type {
  Player,
  PlayerUpdate,
  Session,
  SessionUpdate,
} from "../api/types";
import ChatImporter from "../components/ChatImporter";
import DraftSessionCard from "../components/DraftSessionCard";
import RosterManager from "../components/RosterManager";
import SessionList from "../components/SessionList";
import { nowReferenceIso } from "../lib/datetime";
import {
  draftToPayload,
  toEditableDraft,
  validateDraft,
  type EditableAttendee,
  type EditableDraft,
} from "../lib/draft";

export interface DashboardPageProps {
  /** Email of the signed-in admin (from `GET /api/auth/me`). */
  email: string | null;
  onLogout: () => void;
  loggingOut: boolean;
  /** Error from a failed logout attempt. */
  logoutError: string | null;
}

/** Root of the authenticated app: owns all state and the four flows. */
export default function DashboardPage({
  email,
  onLogout,
  loggingOut,
  logoutError,
}: DashboardPageProps) {
  const [players, setPlayers] = useState<Player[]>([]);
  const [sessions, setSessions] = useState<Session[]>([]);
  const [loadingPlayers, setLoadingPlayers] = useState(true);
  const [loadingSessions, setLoadingSessions] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [drafts, setDrafts] = useState<EditableDraft[]>([]);
  const [parsing, setParsing] = useState(false);
  const [parseError, setParseError] = useState<string | null>(null);
  const [parseNotice, setParseNotice] = useState<string | null>(null);
  const [degradedWarning, setDegradedWarning] = useState<string | null>(null);

  const [savingDraftId, setSavingDraftId] = useState<string | null>(null);
  const [draftErrors, setDraftErrors] = useState<Record<string, string | null>>(
    {},
  );

  const [rosterBusyKey, setRosterBusyKey] = useState<string | null>(null);
  const [rosterError, setRosterError] = useState<string | null>(null);

  const [sessionBusyId, setSessionBusyId] = useState<string | null>(null);
  const [sessionError, setSessionError] = useState<string | null>(null);

  const [notice, setNotice] = useState<string | null>(null);

  const noticeTimerRef = useRef<number | null>(null);
  const warningTimerRef = useRef<number | null>(null);

  const bootstrap = useCallback(async (): Promise<void> => {
    setLoadingPlayers(true);
    setLoadingSessions(true);
    setLoadError(null);
    try {
      const [playerList, sessionList] = await Promise.all([
        api.listPlayers(),
        api.listSessions(),
      ]);
      setPlayers(playerList);
      setSessions(sessionList);
    } catch (cause) {
      setLoadError(toApiError(cause).detail);
    } finally {
      setLoadingPlayers(false);
      setLoadingSessions(false);
    }
  }, []);

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  useEffect(() => {
    if (noticeTimerRef.current !== null) {
      window.clearTimeout(noticeTimerRef.current);
      noticeTimerRef.current = null;
    }

    if (!notice) {
      return;
    }

    noticeTimerRef.current = window.setTimeout(() => {
      setNotice(null);
      noticeTimerRef.current = null;
    }, 5000); // 5 seconds

    return () => {
      if (noticeTimerRef.current !== null) {
        window.clearTimeout(noticeTimerRef.current);
        noticeTimerRef.current = null;
      }
    };
  }, [notice]);

  useEffect(() => {
    if (warningTimerRef.current !== null) {
      window.clearTimeout(warningTimerRef.current);
      warningTimerRef.current = null;
    }

    if (!degradedWarning) {
      return;
    }

    warningTimerRef.current = window.setTimeout(() => {
      setDegradedWarning(null);
      warningTimerRef.current = null;
    }, 15000); // 15 seconds

    return () => {
      if (warningTimerRef.current !== null) {
        window.clearTimeout(warningTimerRef.current);
        warningTimerRef.current = null;
      }
    };
  }, [degradedWarning]);

  async function refreshPlayersQuietly(): Promise<void> {
    try {
      setPlayers(await api.listPlayers());
    } catch {
      // Roster refresh is best-effort; the mutation already reported its own error.
    }
  }

  async function refreshSessionsQuietly(): Promise<void> {
    try {
      setSessions(await api.listSessions());
    } catch {
      // Best-effort; the local optimistic copy remains.
    }
  }

  function setDraftError(draftId: string, message: string | null): void {
    setDraftErrors((current) => ({ ...current, [draftId]: message }));
  }

  function updateDraft(draftId: string, patch: Partial<EditableDraft>): void {
    setDrafts((current) =>
      current.map((draft) =>
        draft.id === draftId ? { ...draft, ...patch } : draft,
      ),
    );
  }

  function updateAttendee(
    draftId: string,
    attendeeKey: string,
    patch: Partial<EditableAttendee>,
  ): void {
    setDrafts((current) =>
      current.map((draft) =>
        draft.id === draftId
          ? {
              ...draft,
              attendees: draft.attendees.map((attendee) =>
                attendee.key === attendeeKey
                  ? { ...attendee, ...patch }
                  : attendee,
              ),
            }
          : draft,
      ),
    );
  }

  /** (a) paste → parse → editable drafts */
  async function handleParse(rawText: string): Promise<void> {
    setParsing(true);
    setParseError(null);
    setParseNotice(null);
    setDegradedWarning(null);
    try {
      const response = await api.parseSessions({
        raw_text: rawText,
        reference_iso: nowReferenceIso(),
      });
      const stamp = Date.now();
      const nextDrafts = response.drafts.map((draft, index) =>
        toEditableDraft({ ...draft, id: `draft-${stamp}-${index}` }),
      );
      setDrafts((current) => [...current, ...nextDrafts]);
      if (response.degraded) {
        setDegradedWarning(
          response.warning !== null && response.warning.trim().length > 0
            ? response.warning
            : "The AI parser was unavailable, so drafts came from the fallback parser. Review every field before saving.",
        );
      }
      if (nextDrafts.length === 0) {
        setParseNotice(
          "No sessions were detected in that text. Try adding a date and time.",
        );
      } else {
        setParseNotice(
          `Parsed ${nextDrafts.length} draft session${nextDrafts.length === 1 ? "" : "s"}.`,
        );
      }
    } catch (cause) {
      setParseError(toApiError(cause).detail);
    } finally {
      setParsing(false);
    }
  }

  /** (b1) link an existing player to an unresolved mention */
  async function handleLinkExisting(
    draftId: string,
    attendeeKey: string,
    playerId: string,
    saveAlias: boolean,
  ): Promise<void> {
    const player = players.find((candidate) => candidate.id === playerId);
    if (!player) {
      updateAttendee(draftId, attendeeKey, {
        error: "That player is no longer in the roster.",
      });
      return;
    }

    updateAttendee(draftId, attendeeKey, { busy: true, error: null });
    updateAttendee(draftId, attendeeKey, {
      player,
      matchType: "exact",
      confidence: 1,
      skipped: false,
      confirmed: true,
      saveAlias,
      busy: false,
      error: null,
    });
  }

  /** (b2) quick-add a brand new player (+ optional alias that is saved on save) */
  async function handleQuickAdd(
    draftId: string,
    attendeeKey: string,
    displayName: string,
    playerEmail: string,
    saveAlias: boolean,
  ): Promise<void> {
    updateAttendee(draftId, attendeeKey, { busy: true, error: null });
    try {
      const created = await api.createPlayer({
        display_name: displayName,
        email: playerEmail,
      });
      updateAttendee(draftId, attendeeKey, {
        player: created,
        matchType: "exact",
        confidence: 1,
        skipped: false,
        confirmed: true,
        saveAlias,
        busy: false,
        error: null,
      });
      await refreshPlayersQuietly();
    } catch (cause) {
      updateAttendee(draftId, attendeeKey, {
        busy: false,
        error: toApiError(cause).detail,
      });
    }
  }

  function handleSkipAttendee(draftId: string, attendeeKey: string): void {
    updateAttendee(draftId, attendeeKey, {
      skipped: true,
      busy: false,
      error: null,
    });
  }

  function handleUnskipAttendee(draftId: string, attendeeKey: string): void {
    updateAttendee(draftId, attendeeKey, { skipped: false });
  }

  function handleRemoveAttendee(draftId: string, attendeeKey: string): void {
    setDrafts((current) =>
      current.map((draft) =>
        draft.id === draftId
          ? {
              ...draft,
              attendees: draft.attendees.filter(
                (attendee) => attendee.key !== attendeeKey,
              ),
            }
          : draft,
      ),
    );
  }

  function handleAcceptSuggestion(
    draftId: string,
    attendeeKey: string,
    player: Player,
  ): void {
    updateAttendee(draftId, attendeeKey, {
      player,
      confirmed: true,
      skipped: false,
      error: null,
    });
  }

  /** (b3) save a reviewed draft, then persist any requested aliases. */
  async function handleSaveDraft(draftId: string): Promise<void> {
    const draft = drafts.find((candidate) => candidate.id === draftId);
    if (!draft) {
      return;
    }

    const validationError = validateDraft(draft);
    if (validationError !== null) {
      setDraftError(draftId, validationError);
      return;
    }

    setSavingDraftId(draftId);
    setDraftError(draftId, null);
    setNotice(null);
    try {
      const saved = await api.createSession(draftToPayload(draft));

      const aliasNotes: string[] = [];
      for (const attendee of draft.attendees) {
        if (
          !attendee.saveAlias ||
          attendee.player === null ||
          attendee.skipped
        ) {
          continue;
        }
        try {
          await api.addAlias(attendee.player.id, attendee.mention);
        } catch (cause) {
          const error = toApiError(cause);
          aliasNotes.push(
            error.status === 409
              ? `alias "${attendee.mention}" was already taken`
              : `alias "${attendee.mention}" failed (${error.detail})`,
          );
        }
      }

      setDrafts((current) =>
        current.filter((candidate) => candidate.id !== draftId),
      );
      setSessions((current) => [saved, ...current]);
      setNotice(
        `Saved "${saved.title}". The Google Calendar invite was created for ${saved.attendee_emails.length} attendee(s).`,
      );
      if (aliasNotes.length > 0) {
        setNotice(`Saved "${saved.title}", but ${aliasNotes.join("; ")}.`);
      }

      await refreshPlayersQuietly();
      await refreshSessionsQuietly();
    } catch (cause) {
      setDraftError(draftId, toApiError(cause).detail);
    } finally {
      setSavingDraftId(null);
    }
  }

  function handleDismissDraft(draftId: string): void {
    setDrafts((current) =>
      current.filter((candidate) => candidate.id !== draftId),
    );
    setDraftErrors((current) => {
      const next = { ...current };
      delete next[draftId];
      return next;
    });
  }

  /** (c) roster CRUD */
  async function handleCreatePlayer(
    displayName: string,
    playerEmail: string,
    timezone: string,
  ): Promise<boolean> {
    setRosterBusyKey("create");
    setRosterError(null);
    try {
      await api.createPlayer({
        display_name: displayName,
        email: playerEmail,
        timezone,
      });
      setNotice(`Added ${displayName} to the roster.`);
      await refreshPlayersQuietly();
      return true;
    } catch (cause) {
      setRosterError(toApiError(cause).detail);
      return false;
    } finally {
      setRosterBusyKey(null);
    }
  }

  async function handleUpdatePlayer(
    playerId: string,
    patch: PlayerUpdate,
  ): Promise<boolean> {
    setRosterBusyKey(`update:${playerId}`);
    setRosterError(null);
    try {
      const updated = await api.updatePlayer(playerId, patch);
      setPlayers((current) =>
        current.map((player) => (player.id === playerId ? updated : player)),
      );
      setNotice(`Updated ${updated.display_name}.`);
      return true;
    } catch (cause) {
      setRosterError(toApiError(cause).detail);
      return false;
    } finally {
      setRosterBusyKey(null);
    }
  }

  async function handleDeletePlayer(playerId: string): Promise<boolean> {
    setRosterBusyKey(`delete:${playerId}`);
    setRosterError(null);
    try {
      await api.deletePlayer(playerId);
      setPlayers((current) =>
        current.filter((player) => player.id !== playerId),
      );
      setNotice("Player deleted.");
      await refreshSessionsQuietly();
      return true;
    } catch (cause) {
      setRosterError(toApiError(cause).detail);
      return false;
    } finally {
      setRosterBusyKey(null);
    }
  }

  async function handleAddAlias(
    playerId: string,
    alias: string,
  ): Promise<boolean> {
    setRosterBusyKey(`alias:${playerId}`);
    setRosterError(null);
    try {
      const updated = await api.addAlias(playerId, alias);
      setPlayers((current) =>
        current.map((player) => (player.id === playerId ? updated : player)),
      );
      setNotice(`Saved alias "${alias}".`);
      return true;
    } catch (cause) {
      setRosterError(toApiError(cause).detail);
      return false;
    } finally {
      setRosterBusyKey(null);
    }
  }

  async function handleRemoveAlias(
    playerId: string,
    alias: string,
  ): Promise<boolean> {
    setRosterBusyKey(`alias:${playerId}`);
    setRosterError(null);
    try {
      const updated = await api.removeAlias(playerId, alias);
      setPlayers((current) =>
        current.map((player) => (player.id === playerId ? updated : player)),
      );
      setNotice(`Removed alias "${alias}".`);
      return true;
    } catch (cause) {
      setRosterError(toApiError(cause).detail);
      return false;
    } finally {
      setRosterBusyKey(null);
    }
  }

  /** (d) saved-session edit / cancel */
  async function handleUpdateSession(
    sessionId: string,
    patch: SessionUpdate,
  ): Promise<boolean> {
    setSessionBusyId(sessionId);
    setSessionError(null);
    try {
      const updated = await api.updateSession(sessionId, patch);
      setSessions((current) =>
        current.map((session) =>
          session.id === sessionId ? updated : session,
        ),
      );
      setNotice(`Updated "${updated.title}" and patched the calendar event.`);
      return true;
    } catch (cause) {
      setSessionError(toApiError(cause).detail);
      return false;
    } finally {
      setSessionBusyId(null);
    }
  }

  async function handleCancelSession(sessionId: string): Promise<boolean> {
    setSessionBusyId(sessionId);
    setSessionError(null);
    try {
      const updated = await api.cancelSession(sessionId);
      setSessions((current) =>
        current.map((session) =>
          session.id === sessionId ? updated : session,
        ),
      );
      setNotice(`Cancelled "${updated.title}" and removed the calendar event.`);
      return true;
    } catch (cause) {
      setSessionError(toApiError(cause).detail);
      return false;
    } finally {
      setSessionBusyId(null);
    }
  }

  return (
    <div className="app">
      <header className="app-header">
        <div className="brand">
          <h1>Pickleball Sync</h1>
          <p className="muted small">
            Chat → sessions → Google Calendar invites
          </p>
        </div>
        <div className="header-actions">
          <span className="muted small">{email ?? "signed in"}</span>
          <button
            type="button"
            className="button button-secondary button-small"
            onClick={onLogout}
            disabled={loggingOut}
          >
            {loggingOut ? "Signing out…" : "Sign out"}
          </button>
        </div>
      </header>

      {logoutError !== null ? (
        <p className="error-banner" role="alert">
          {logoutError}
        </p>
      ) : null}

      {loadError !== null ? (
        <div className="error-banner" role="alert">
          <span>{loadError}</span>
          <button
            type="button"
            className="button button-secondary button-small"
            onClick={() => {
              void bootstrap();
            }}
          >
            Retry
          </button>
        </div>
      ) : null}

      {notice !== null ? (
        <p className="success-banner" role="status">
          {notice}
          <button
            type="button"
            className="banner-dismiss"
            onClick={() => setNotice(null)}
            aria-label="Dismiss message"
          >
            ×
          </button>
        </p>
      ) : null}

      {degradedWarning !== null ? (
        <p className="warning-banner" role="alert">
          <strong>Parser running in fallback mode.</strong> {degradedWarning}
          <button
            type="button"
            className="banner-dismiss"
            onClick={() => setDegradedWarning(null)}
            aria-label="Dismiss warning"
          >
            ×
          </button>
        </p>
      ) : null}

      <main className="layout">
        <div className="column">
          <ChatImporter
            onParse={(rawText) => void handleParse(rawText)}
            pending={parsing}
            error={parseError}
          />

          {parseNotice !== null ? (
            <p className="muted small" role="status">
              {parseNotice}
            </p>
          ) : null}

          {drafts.length > 0 ? (
            <section className="drafts" aria-labelledby="drafts-heading">
              <h2 id="drafts-heading">Drafts to review</h2>
              {drafts.map((draft) => (
                <DraftSessionCard
                  key={draft.id}
                  draft={draft}
                  players={players}
                  saving={savingDraftId === draft.id}
                  error={draftErrors[draft.id] ?? null}
                  onChange={(patch) => updateDraft(draft.id, patch)}
                  onAttendeeChange={(attendeeKey, patch) =>
                    updateAttendee(draft.id, attendeeKey, patch)
                  }
                  onAcceptSuggestion={(attendeeKey, player) =>
                    handleAcceptSuggestion(draft.id, attendeeKey, player)
                  }
                  onLinkExisting={(attendeeKey, playerId, saveAlias) =>
                    handleLinkExisting(
                      draft.id,
                      attendeeKey,
                      playerId,
                      saveAlias,
                    )
                  }
                  onQuickAdd={(
                    attendeeKey,
                    displayName,
                    playerEmail,
                    saveAlias,
                  ) =>
                    handleQuickAdd(
                      draft.id,
                      attendeeKey,
                      displayName,
                      playerEmail,
                      saveAlias,
                    )
                  }
                  onSkip={(attendeeKey) =>
                    handleSkipAttendee(draft.id, attendeeKey)
                  }
                  onUnskip={(attendeeKey) =>
                    handleUnskipAttendee(draft.id, attendeeKey)
                  }
                  onRemoveAttendee={(attendeeKey) =>
                    handleRemoveAttendee(draft.id, attendeeKey)
                  }
                  onSave={() => void handleSaveDraft(draft.id)}
                  onDismiss={() => handleDismissDraft(draft.id)}
                />
              ))}
            </section>
          ) : null}

          <SessionList
            sessions={sessions}
            loading={loadingSessions}
            busyId={sessionBusyId}
            error={sessionError}
            onUpdate={handleUpdateSession}
            onCancel={handleCancelSession}
          />
        </div>

        <div className="column">
          <RosterManager
            players={players}
            loading={loadingPlayers}
            busyKey={rosterBusyKey}
            error={rosterError}
            onCreate={handleCreatePlayer}
            onUpdate={handleUpdatePlayer}
            onDelete={handleDeletePlayer}
            onAddAlias={handleAddAlias}
            onRemoveAlias={handleRemoveAlias}
          />
        </div>
      </main>
    </div>
  );
}
