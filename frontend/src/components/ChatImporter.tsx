import { useState, type FormEvent } from "react";

export interface ChatImporterProps {
  /** Called with the pasted chat text; the parent performs the parse request. */
  onParse: (rawText: string) => void;
  /** A parse request is in flight. */
  pending: boolean;
  /** Error text from the last parse attempt. */
  error: string | null;
}

const PLACEHOLDER = `Paste the Messenger group chat here…

Example:
Tuesday night pickleball, 7-9pm @ Paseo Verde Courts, court 3.
In: Lina, Marco, + Ana and Paolo`;

/** Paste box for raw chat text — CONTRACT §6 flow step 1. */
export default function ChatImporter({ onParse, pending, error }: ChatImporterProps) {
  const [rawText, setRawText] = useState("");
  const empty = rawText.trim().length === 0;

  function handleSubmit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    if (empty || pending) {
      return;
    }
    onParse(rawText);
  }

  function handleClear(): void {
    setRawText("");
  }

  return (
    <section className="card" aria-labelledby="chat-importer-heading">
      <header className="card-header">
        <h2 id="chat-importer-heading">Import chat</h2>
        <p className="muted">
          Paste the group chat. Dates and times are resolved against today; you can fix anything
          before saving.
        </p>
      </header>

      <form onSubmit={handleSubmit} className="stack">
        <label className="field">
          <span className="field-label">Chat text</span>
          <textarea
            className="textarea"
            value={rawText}
            onChange={(event) => setRawText(event.target.value)}
            placeholder={PLACEHOLDER}
            rows={8}
            disabled={pending}
            spellCheck={false}
            aria-describedby="chat-importer-hint"
          />
        </label>

        <p id="chat-importer-hint" className="hint">
          {empty ? "Paste some chat text to enable parsing." : `${rawText.length} characters`}
        </p>

        {error !== null ? (
          <p className="error-text" role="alert">
            {error}
          </p>
        ) : null}

        <div className="row-actions">
          <button type="submit" className="button" disabled={empty || pending}>
            {pending ? "Parsing…" : "Parse chat"}
          </button>
          <button
            type="button"
            className="button button-secondary"
            onClick={handleClear}
            disabled={pending || empty}
          >
            Clear
          </button>
        </div>
      </form>
    </section>
  );
}
