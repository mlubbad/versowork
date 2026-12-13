import React from "react";
import { createRoot } from "react-dom/client";

import App from "./App";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { initMacWindowChrome } from "./platform";
import { applyUiPrefs } from "./state/uiPrefs";
import "./styles.css";

applyUiPrefs(); // chat font + motion, before first paint
initMacWindowChrome(); // macOS overlay titlebar safe-area + fullscreen tracking

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </React.StrictMode>,
);
