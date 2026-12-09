/**
 * Date/time helpers.
 *
 * The API always speaks tz-aware ISO 8601 (`2024-11-12T19:00:00+08:00`), while
 * `<input type="datetime-local">` speaks a naive `YYYY-MM-DDTHH:mm` wall clock in
 * the *browser's* timezone. These helpers convert between the two using the
 * browser offset, as required by the frontend contract.
 */

const pad = (value: number): string => String(value).padStart(2, "0");

/** Serialize a `Date` as ISO 8601 carrying the browser's UTC offset. */
export function dateToOffsetIso(date: Date): string {
  const offsetMinutes = -date.getTimezoneOffset();
  const sign = offsetMinutes >= 0 ? "+" : "-";
  const absolute = Math.abs(offsetMinutes);
  const offset = `${sign}${pad(Math.floor(absolute / 60))}:${pad(absolute % 60)}`;

  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}${offset}`
  );
}

/** Current instant as a tz-aware ISO string, suitable for `reference_iso`. */
export function nowReferenceIso(): string {
  return dateToOffsetIso(new Date());
}

/** tz-aware ISO 8601 → `datetime-local` value in the browser timezone. */
export function isoToLocalInput(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return "";
  }

  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}`
  );
}

/** `datetime-local` value (browser-local wall clock) → tz-aware ISO 8601. */
export function localInputToIso(value: string): string {
  const date = new Date(value);
  if (value.trim().length === 0 || Number.isNaN(date.getTime())) {
    throw new Error(`Invalid date/time value: "${value}"`);
  }

  return dateToOffsetIso(date);
}

/** True when a `datetime-local` value can be converted to an ISO timestamp. */
export function isLocalInputValid(value: string): boolean {
  return value.trim().length > 0 && !Number.isNaN(new Date(value).getTime());
}

const dateTimeFormatter = new Intl.DateTimeFormat(undefined, {
  weekday: "short",
  year: "numeric",
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
});

const timeFormatter = new Intl.DateTimeFormat(undefined, {
  hour: "numeric",
  minute: "2-digit",
});

const dateFormatter = new Intl.DateTimeFormat(undefined, {
  weekday: "short",
  year: "numeric",
  month: "short",
  day: "numeric",
});

/** Human-readable absolute timestamp; falls back to the raw string if unparsable. */
export function formatDateTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }

  return dateTimeFormatter.format(date);
}

/** Human-readable date only. */
export function formatDate(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }

  return dateFormatter.format(date);
}

/** Human-readable time only. */
export function formatTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }

  return timeFormatter.format(date);
}

/** Compact range label: same day → "… 7:00 PM – 9:00 PM", else both full stamps. */
export function formatTimeRange(startIso: string, endIso: string): string {
  const start = new Date(startIso);
  const end = new Date(endIso);
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) {
    return `${startIso} – ${endIso}`;
  }

  const sameDay =
    start.getFullYear() === end.getFullYear() &&
    start.getMonth() === end.getMonth() &&
    start.getDate() === end.getDate();

  return sameDay
    ? `${formatDateTime(startIso)} – ${formatTime(endIso)}`
    : `${formatDateTime(startIso)} – ${formatDateTime(endIso)}`;
}

/** True when `endIso` is strictly after `startIso`. */
export function isAfter(endIso: string, startIso: string): boolean {
  const end = new Date(endIso).getTime();
  const start = new Date(startIso).getTime();

  return Number.isFinite(end) && Number.isFinite(start) && end > start;
}

/** Browser timezone label, shown as a hint next to time inputs. */
export function browserTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "local time";
  } catch {
    return "local time";
  }
}
