import { useState } from "react";

import { restartLocalBackend } from "../api/client";
import { BACKEND_ONLINE_EVENT, useBackendHealth } from "../state/useBackendHealth";

// A thin banner shown when the backend sidecar can't be reached, offering a 1-click
// in-place sidecar restart so a wedged worker never requires quitting the app.
export function BackendBanner() {
  const healthy = useBackendHealth();
  const [restarting, setRestarting] = useState(false);
  if (healthy) return null;

  async function handleRestart() {
    if (restarting) return;
    setRestarting(true);
    try {
      const ok = await restartLocalBackend();
      if (ok && typeof window !== "undefined") {
        window.dispatchEvent(new CustomEvent(BACKEND_ONLINE_EVENT));
      }
    } finally {
      setRestarting(false);
    }
  }

  return (
    <div className="backend-banner" role="alert">
      <span>Local backend is not responding — reconnecting automatically…</span>
      <button
        type="button"
        className="backend-banner-btn"
        disabled={restarting}
        onClick={() => void handleRestart()}
      >
        {restarting ? "Restarting…" : "Restart backend"}
      </button>
    </div>
  );
}
