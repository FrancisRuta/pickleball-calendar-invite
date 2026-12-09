/**
 * Typed API client — CONTRACT §4 and §6.
 *
 * Every request is sent with `credentials: "include"` (the `pbsession` cookie is
 * httpOnly), JSON in/out, and non-2xx responses are turned into an `ApiError`
 * carrying the HTTP `status` plus the FastAPI `detail` string so callers can
 * render it verbatim.
 */

import type {
  AuthMe,
  ParseRequest,
  ParseResponse,
  Player,
  PlayerCreate,
  PlayerUpdate,
  PlayersResponse,
  Session,
  SessionCreate,
  SessionUpdate,
  SessionsResponse,
} from "./types";

export const DEFAULT_API_BASE_URL = "http://localhost:8000";

/** Base URL of the backend, resolved once from `VITE_API_BASE_URL`. */
export const API_BASE_URL: string = resolveApiBaseUrl();

function resolveApiBaseUrl(): string {
  const raw = import.meta.env.VITE_API_BASE_URL as string | undefined;
  const trimmed = (raw ?? "").trim();
  const base = trimmed.length > 0 ? trimmed : DEFAULT_API_BASE_URL;
  return base.replace(/\/+$/, "");
}

/** Error raised for any non-2xx response (or an unreachable backend). */
export class ApiError extends Error {
  /** HTTP status code, or `0` when the request never reached the server. */
  readonly status: number;
  /** Human-readable message from FastAPI's `{"detail": ...}` envelope. */
  readonly detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

/** Normalize anything thrown by a request into an `ApiError`. */
export function toApiError(cause: unknown): ApiError {
  if (cause instanceof ApiError) {
    return cause;
  }
  if (cause instanceof Error) {
    return new ApiError(0, cause.message);
  }
  return new ApiError(0, "Unexpected error");
}

type HttpMethod = "GET" | "POST" | "PATCH" | "DELETE";

interface RequestOptions {
  method?: HttpMethod;
  body?: unknown;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function parseJson(text: string): unknown {
  if (text.length === 0) {
    return undefined;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return undefined;
  }
}

/** Extract a readable message from FastAPI's `{"detail": ...}` (string or 422 list). */
function extractDetail(payload: unknown, rawText: string, status: number): string {
  if (isRecord(payload)) {
    const detail = payload["detail"];
    if (typeof detail === "string" && detail.trim().length > 0) {
      return detail;
    }
    if (Array.isArray(detail)) {
      const messages = detail
        .map((entry) => {
          if (isRecord(entry) && typeof entry["msg"] === "string") {
            const location = entry["loc"];

            if (Array.isArray(location)) {
              const parts = location.map((part) => String(part));
              return `${parts.join(".")}: ${entry["msg"]}`;
            }
            return entry["msg"];
          }
          return typeof entry === "string" ? entry : "";
        })
        .filter((message) => message.length > 0);

      if (messages.length > 0) {
        return messages.join("; ");
      }
    }
    if (typeof payload["message"] === "string" && payload["message"].trim().length > 0) {
      return payload["message"];
    }
  }

  const trimmed = rawText.trim();
  if (trimmed.length > 0 && trimmed.length <= 300) {
    return trimmed;
  }
  return `Request failed with status ${status}`;
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method: HttpMethod = options.method ?? "GET";
  const headers: Record<string, string> = { Accept: "application/json" };
  const init: RequestInit = {
    method,
    credentials: "include",
    headers,
    cache: "no-store",
  };

  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }

  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, init);
  } catch {
    throw new ApiError(
      0,
      `Could not reach the backend at ${API_BASE_URL}. Is it running?`,
    );
  }

  if (response.status === 204) {
    return undefined as T;
  }

  const text = await response.text();
  const payload = parseJson(text);

  if (!response.ok) {
    throw new ApiError(response.status, extractDetail(payload, text, response.status));
  }

  return payload as T;
}

/** Absolute URL that starts the Google OAuth consent flow — CONTRACT §4.3. */
export function googleLoginUrl(): string {
  return `${API_BASE_URL}/api/auth/google/login`;
}

/** `GET /api/auth/me` — never rejects with 401. */
export function getMe(): Promise<AuthMe> {
  return request<AuthMe>("/api/auth/me");
}

/** `POST /api/auth/logout` — clears the session cookie. */
export function logout(): Promise<void> {
  return request<void>("/api/auth/logout", { method: "POST" });
}

/** `GET /api/players` */
export async function listPlayers(): Promise<Player[]> {
  const body = await request<PlayersResponse>("/api/players");
  return body.players ?? [];
}

/** `POST /api/players` — `409` on duplicate email. */
export function createPlayer(payload: PlayerCreate): Promise<Player> {
  return request<Player>("/api/players", { method: "POST", body: payload });
}

/** `PATCH /api/players/{player_id}` — `409` on duplicate email. */
export function updatePlayer(playerId: string, payload: PlayerUpdate): Promise<Player> {
  return request<Player>(`/api/players/${encodeURIComponent(playerId)}`, {
    method: "PATCH",
    body: payload,
  });
}

/** `DELETE /api/players/{player_id}` */
export function deletePlayer(playerId: string): Promise<void> {
  return request<void>(`/api/players/${encodeURIComponent(playerId)}`, { method: "DELETE" });
}

/** `POST /api/players/{player_id}/aliases` — `409` when the alias is taken. */
export function addAlias(playerId: string, alias: string): Promise<Player> {
  return request<Player>(`/api/players/${encodeURIComponent(playerId)}/aliases`, {
    method: "POST",
    body: { alias },
  });
}

/** `DELETE /api/players/{player_id}/aliases/{alias}` */
export function removeAlias(playerId: string, alias: string): Promise<Player> {
  return request<Player>(
    `/api/players/${encodeURIComponent(playerId)}/aliases/${encodeURIComponent(alias)}`,
    { method: "DELETE" },
  );
}

/** `POST /api/sessions/parse` */
export function parseSessions(payload: ParseRequest): Promise<ParseResponse> {
  return request<ParseResponse>("/api/sessions/parse", { method: "POST", body: payload });
}

/** `GET /api/sessions` — newest `start_at` first. */
export async function listSessions(): Promise<Session[]> {
  const body = await request<SessionsResponse>("/api/sessions");
  return body.sessions ?? [];
}

/** `POST /api/sessions` — `502` when calendar sync fails. */
export function createSession(payload: SessionCreate): Promise<Session> {
  return request<Session>("/api/sessions", { method: "POST", body: payload });
}

/** `PATCH /api/sessions/{session_id}` — `502` on calendar failure. */
export function updateSession(sessionId: string, payload: SessionUpdate): Promise<Session> {
  return request<Session>(`/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: "PATCH",
    body: payload,
  });
}

/** `DELETE /api/sessions/{session_id}` — returns the session with `status: "cancelled"`. */
export function cancelSession(sessionId: string): Promise<Session> {
  return request<Session>(`/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  });
}
