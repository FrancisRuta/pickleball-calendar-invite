import { useCallback, useEffect, useState } from "react";

import { getMe, googleLoginUrl, logout, toApiError } from "./api/client";
import DashboardPage from "./pages/DashboardPage";

type Gate =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "signed-out" }
  | { status: "signed-in"; email: string | null };

/**
 * Auth gate — CONTRACT §6: unauthenticated users get a "Connect Google"
 * screen, authenticated users get the dashboard.
 */
export default function App() {
  const [gate, setGate] = useState<Gate>({ status: "loading" });
  const [loggingOut, setLoggingOut] = useState(false);
  const [logoutError, setLogoutError] = useState<string | null>(null);

  const checkAuth = useCallback(async (): Promise<void> => {
    setGate({ status: "loading" });
    try {
      const me = await getMe();
      setGate(
        me.authenticated
          ? { status: "signed-in", email: me.email }
          : { status: "signed-out" },
      );
    } catch (cause) {
      setGate({ status: "error", message: toApiError(cause).detail });
    }
  }, []);

  useEffect(() => {
    void checkAuth();
  }, [checkAuth]);

  const handleLogout = useCallback(async (): Promise<void> => {
    setLoggingOut(true);
    setLogoutError(null);
    try {
      await logout();
      setGate({ status: "signed-out" });
    } catch (cause) {
      setLogoutError(toApiError(cause).detail);
    } finally {
      setLoggingOut(false);
    }
  }, []);

  if (gate.status === "loading") {
    return (
      <div className="centered-screen">
        <p className="muted" role="status">
          Checking your session…
        </p>
      </div>
    );
  }

  if (gate.status === "error") {
    return (
      <div className="centered-screen">
        <div className="card gate-card">
          <h1>Pickleball Sync</h1>
          <p className="error-text" role="alert">
            {gate.message}
          </p>
          <button
            type="button"
            className="button"
            onClick={() => {
              void checkAuth();
            }}
          >
            Retry
          </button>
        </div>
      </div>
    );
  }

  if (gate.status === "signed-out") {
    return (
      <div className="centered-screen">
        <div className="card gate-card">
          <h1>Pickleball Sync</h1>
          <p className="muted">
            Sign in with the single admin Google account to review chat-parsed sessions and send
            calendar invites.
          </p>
          <a className="button button-link" href={googleLoginUrl()}>
            Connect Google
          </a>
        </div>
      </div>
    );
  }

  return (
    <DashboardPage
      email={gate.email}
      onLogout={() => {
        void handleLogout();
      }}
      loggingOut={loggingOut}
      logoutError={logoutError}
    />
  );
}
