import { useState, type ChangeEvent } from "react";

import type { Player, PlayerUpdate } from "../api/types";

export interface RosterManagerProps {
  players: Player[];
  loading: boolean;
  /** Busy key: "create", `update:<id>`, `delete:<id>` or `alias:<id>`. */
  busyKey: string | null;
  /** Error text from the last roster mutation. */
  error: string | null;
  /** Each handler resolves to `true` when the mutation succeeded. */
  onCreate: (displayName: string, email: string, timezone: string) => Promise<boolean>;
  onUpdate: (playerId: string, patch: PlayerUpdate) => Promise<boolean>;
  onDelete: (playerId: string) => Promise<boolean>;
  onAddAlias: (playerId: string, alias: string) => Promise<boolean>;
  onRemoveAlias: (playerId: string, alias: string) => Promise<boolean>;
}

const DEFAULT_TIMEZONE = "Asia/Manila";

/** Player + alias roster CRUD. */
export default function RosterManager({
  players,
  loading,
  busyKey,
  error,
  onCreate,
  onUpdate,
  onDelete,
  onAddAlias,
  onRemoveAlias,
}: RosterManagerProps) {
  const [newName, setNewName] = useState("");
  const [newEmail, setNewEmail] = useState("");
  const [newTimezone, setNewTimezone] = useState(DEFAULT_TIMEZONE);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editName, setEditName] = useState("");
  const [editEmail, setEditEmail] = useState("");
  const [editTimezone, setEditTimezone] = useState("");
  const [aliasDrafts, setAliasDrafts] = useState<Record<string, string>>({});

  const creating = busyKey === "create";
  const canCreate = !creating && newName.trim().length > 0 && newEmail.trim().length > 0;

  async function handleCreate(): Promise<void> {
    if (!canCreate) {
      return;
    }
    const created = await onCreate(
      newName.trim(),
      newEmail.trim(),
      newTimezone.trim() || DEFAULT_TIMEZONE,
    );
    if (created) {
      setNewName("");
      setNewEmail("");
      setNewTimezone(DEFAULT_TIMEZONE);
    }
  }

  function startEdit(player: Player): void {
    setEditingId(player.id);
    setEditName(player.display_name);
    setEditEmail(player.email);
    setEditTimezone(player.timezone);
  }

  async function handleSaveEdit(playerId: string): Promise<void> {
    const patch: PlayerUpdate = {};
    if (editName.trim().length > 0) {
      patch.display_name = editName.trim();
    }
    if (editEmail.trim().length > 0) {
      patch.email = editEmail.trim();
    }
    if (editTimezone.trim().length > 0) {
      patch.timezone = editTimezone.trim();
    }
    const saved = await onUpdate(playerId, patch);
    if (saved) {
      setEditingId(null);
    }
  }

  async function handleAddAlias(playerId: string): Promise<void> {
    const value = (aliasDrafts[playerId] ?? "").trim();
    if (value.length === 0) {
      return;
    }
    const added = await onAddAlias(playerId, value);
    if (added) {
      setAliasDrafts((current) => ({ ...current, [playerId]: "" }));
    }
  }

  function handleDelete(player: Player): void {
    const confirmed = window.confirm(
      `Delete ${player.display_name} (${player.email}) and all of their aliases?`,
    );
    if (confirmed) {
      void onDelete(player.id);
    }
  }

  return (
    <section className="card" aria-labelledby="roster-heading">
      <header className="card-header">
        <h2 id="roster-heading">Roster</h2>
        <p className="muted">
          Players and nicknames used to resolve chat mentions into calendar attendees.
        </p>
      </header>

      {error !== null ? (
        <p className="error-text" role="alert">
          {error}
        </p>
      ) : null}

      <form
        className="roster-create"
        onSubmit={(event) => {
          event.preventDefault();
          void handleCreate();
        }}
      >
        <div className="grid-3">
          <label className="field">
            <span className="field-label">Display name</span>
            <input
              className="input"
              value={newName}
              onChange={(event: ChangeEvent<HTMLInputElement>) => setNewName(event.target.value)}
              disabled={creating}
              placeholder="Lina Reyes"
            />
          </label>
          <label className="field">
            <span className="field-label">Email</span>
            <input
              className="input"
              type="email"
              value={newEmail}
              onChange={(event: ChangeEvent<HTMLInputElement>) => setNewEmail(event.target.value)}
              disabled={creating}
              placeholder="lina@example.com"
            />
          </label>
          <label className="field">
            <span className="field-label">Timezone</span>
            <input
              className="input"
              value={newTimezone}
              onChange={(event: ChangeEvent<HTMLInputElement>) =>
                setNewTimezone(event.target.value)
              }
              disabled={creating}
              placeholder={DEFAULT_TIMEZONE}
            />
          </label>
        </div>
        <div className="row-actions">
          <button type="submit" className="button" disabled={!canCreate}>
            {creating ? "Adding…" : "Add player"}
          </button>
        </div>
      </form>

      {loading ? (
        <p className="muted">Loading roster…</p>
      ) : players.length === 0 ? (
        <p className="muted">No players yet. Add one above, or quick-add while reviewing a draft.</p>
      ) : (
        <ul className="roster-list">
          {players.map((player) => {
            const editing = editingId === player.id;
            const busy = busyKey === `update:${player.id}`;
            const deleting = busyKey === `delete:${player.id}`;
            const aliasBusy = busyKey === `alias:${player.id}`;
            const aliasDraft = aliasDrafts[player.id] ?? "";

            return (
              <li key={player.id} className="roster-row">
                {editing ? (
                  <div className="stack">
                    <div className="grid-3">
                      <label className="field">
                        <span className="field-label">Display name</span>
                        <input
                          className="input"
                          value={editName}
                          onChange={(event: ChangeEvent<HTMLInputElement>) =>
                            setEditName(event.target.value)
                          }
                          disabled={busy}
                        />
                      </label>
                      <label className="field">
                        <span className="field-label">Email</span>
                        <input
                          className="input"
                          type="email"
                          value={editEmail}
                          onChange={(event: ChangeEvent<HTMLInputElement>) =>
                            setEditEmail(event.target.value)
                          }
                          disabled={busy}
                        />
                      </label>
                      <label className="field">
                        <span className="field-label">Timezone</span>
                        <input
                          className="input"
                          value={editTimezone}
                          onChange={(event: ChangeEvent<HTMLInputElement>) =>
                            setEditTimezone(event.target.value)
                          }
                          disabled={busy}
                        />
                      </label>
                    </div>
                    <div className="row-actions">
                      <button
                        type="button"
                        className="button button-small"
                        onClick={() => {
                          void handleSaveEdit(player.id);
                        }}
                        disabled={busy}
                      >
                        {busy ? "Saving…" : "Save"}
                      </button>
                      <button
                        type="button"
                        className="button button-secondary button-small"
                        onClick={() => setEditingId(null)}
                        disabled={busy}
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                ) : (
                  <div className="roster-row-head">
                    <div>
                      <span className="player-name">{player.display_name}</span>
                      <span className="player-email">{player.email}</span>
                      <span className="muted small"> · {player.timezone}</span>
                    </div>
                    <div className="row-actions">
                      <button
                        type="button"
                        className="button button-ghost button-small"
                        onClick={() => startEdit(player)}
                        disabled={deleting}
                      >
                        Edit
                      </button>
                      <button
                        type="button"
                        className="button button-ghost button-small danger"
                        onClick={() => handleDelete(player)}
                        disabled={deleting}
                      >
                        {deleting ? "Deleting…" : "Delete"}
                      </button>
                    </div>
                  </div>
                )}

                <div className="alias-block">
                  <span className="field-label">Aliases</span>
                  {player.aliases.length === 0 ? (
                    <span className="muted small">none yet</span>
                  ) : (
                    <ul className="alias-chips">
                      {player.aliases.map((alias) => (
                        <li key={`${player.id}-${alias}`} className="alias-chip">
                          <span>{alias}</span>
                          <button
                            type="button"
                            className="chip-remove"
                            onClick={() => {
                              void onRemoveAlias(player.id, alias);
                            }}
                            disabled={aliasBusy}
                            aria-label={`Remove alias ${alias} from ${player.display_name}`}
                            title={`Remove alias "${alias}"`}
                          >
                            ×
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}

                  <form
                    className="alias-form"
                    onSubmit={(event) => {
                      event.preventDefault();
                      void handleAddAlias(player.id);
                    }}
                  >
                    <input
                      className="input input-small"
                      value={aliasDraft}
                      onChange={(event: ChangeEvent<HTMLInputElement>) => {
                        const value = event.target.value;
                        setAliasDrafts((current) => ({ ...current, [player.id]: value }));
                      }}
                      placeholder="add alias…"
                      disabled={aliasBusy}
                      aria-label={`New alias for ${player.display_name}`}
                    />
                    <button
                      type="submit"
                      className="button button-secondary button-small"
                      disabled={aliasBusy || aliasDraft.trim().length === 0}
                    >
                      {aliasBusy ? "Adding…" : "Add alias"}
                    </button>
                  </form>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
