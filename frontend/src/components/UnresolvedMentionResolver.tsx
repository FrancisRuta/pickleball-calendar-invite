import { useState } from "react";

import type { Player } from "../api/types";

export interface UnresolvedMentionResolverProps {
  /** The mention text that could not be matched. */
  mention: string;
  /** Roster used for "link existing player". */
  players: Player[];
  /** A resolution action is in flight for this row. */
  busy: boolean;
  /** Row-level error from the last resolution attempt. */
  error: string | null;
  onLinkExisting: (playerId: string, saveAlias: boolean) => Promise<void>;
  onQuickAdd: (displayName: string, email: string, saveAlias: boolean) => Promise<void>;
  onSkip: () => void;
}

type Mode = "link" | "new";

/**
 * Three-action resolver for an unresolved mention — plan.md §6:
 * link an existing player, quick-add a new player, or skip (headcount only).
 */
export default function UnresolvedMentionResolver({
  mention,
  players,
  busy,
  error,
  onLinkExisting,
  onQuickAdd,
  onSkip,
}: UnresolvedMentionResolverProps) {
  const [mode, setMode] = useState<Mode>("link");
  const [playerId, setPlayerId] = useState<string>("");
  const [displayName, setDisplayName] = useState<string>(mention);
  const [email, setEmail] = useState<string>("");
  const [saveAlias, setSaveAlias] = useState(true);

  const noRoster = players.length === 0;
  const effectiveMode: Mode = noRoster ? "new" : mode;

  async function handleLink(): Promise<void> {
    if (busy || playerId.length === 0) {
      return;
    }
    await onLinkExisting(playerId, saveAlias);
  }

  async function handleQuickAdd(): Promise<void> {
    if (busy || displayName.trim().length === 0 || email.trim().length === 0) {
      return;
    }
    await onQuickAdd(displayName.trim(), email.trim(), saveAlias);
  }

  return (
    <div className="resolver" role="group" aria-label={`Resolve mention ${mention}`}>
      <div className="resolver-tabs">
        <button
          type="button"
          className={`tab${effectiveMode === "link" ? " tab-active" : ""}`}
          onClick={() => setMode("link")}
          disabled={busy || noRoster}
          aria-pressed={effectiveMode === "link"}
        >
          Link existing player
        </button>
        <button
          type="button"
          className={`tab${effectiveMode === "new" ? " tab-active" : ""}`}
          onClick={() => setMode("new")}
          disabled={busy}
          aria-pressed={effectiveMode === "new"}
        >
          Quick-add player
        </button>
      </div>

      {effectiveMode === "link" ? (
        <div className="resolver-body">
          <label className="field">
            <span className="field-label">Player</span>
            <select
              className="input"
              value={playerId}
              onChange={(event) => setPlayerId(event.target.value)}
              disabled={busy}
            >
              <option value="">Select a player…</option>
              {players.map((player) => (
                <option key={player.id} value={player.id}>
                  {player.display_name} — {player.email}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="button button-small"
            onClick={() => {
              void handleLink();
            }}
            disabled={busy || playerId.length === 0}
          >
            {busy ? "Linking…" : "Link player"}
          </button>
        </div>
      ) : (
        <div className="resolver-body">
          <label className="field">
            <span className="field-label">Display name</span>
            <input
              className="input"
              value={displayName}
              onChange={(event) => setDisplayName(event.target.value)}
              disabled={busy}
              placeholder="Lina Reyes"
            />
          </label>
          <label className="field">
            <span className="field-label">Email</span>
            <input
              className="input"
              type="email"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              disabled={busy}
              placeholder="lina@example.com"
            />
          </label>
          <button
            type="button"
            className="button button-small"
            onClick={() => {
              void handleQuickAdd();
            }}
            disabled={busy || displayName.trim().length === 0 || email.trim().length === 0}
          >
            {busy ? "Adding…" : "Add player"}
          </button>
        </div>
      )}

      <label className="checkbox">
        <input
          type="checkbox"
          checked={saveAlias}
          onChange={(event) => setSaveAlias(event.target.checked)}
          disabled={busy}
        />
        <span>
          Save <code>{mention}</code> as an alias
        </span>
      </label>

      {error !== null ? (
        <p className="error-text" role="alert">
          {error}
        </p>
      ) : null}

      <div className="row-actions">
        <button type="button" className="button button-ghost button-small" onClick={onSkip} disabled={busy}>
          Skip (headcount only)
        </button>
      </div>
    </div>
  );
}
