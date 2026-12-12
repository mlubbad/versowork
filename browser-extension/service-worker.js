/* VersoWork Browser Companion — Manifest V3 Ephemeral-Safe Service Worker (SKY-1151).
 *
 * Addresses r/ClaudeCode (1ri8i6c) silent disconnects:
 * - Zero reliance on brittle OS Native Messaging manifests.
 * - Persistent configuration in chrome.storage.local and transient lock states in
 *   chrome.storage.session so 30s MV3 service-worker suspension never loses pairing.
 * - chrome.alarms heartbeat (every 24s) re-opens the loopback WebSocket automatically
 *   if Chrome suspended the worker or the user restarted VersoWork Desktop.
 */

const DEFAULT_PORT = 18410;
const HEARTBEAT_ALARM = "versowork-bridge-heartbeat";

// Runtime socket handle (re-hydrated automatically from chrome.storage.local on wake).
let bridgeSocket = null;
let socketConnecting = false;

function detectBrowserFamily() {
  const ua = (self.navigator && self.navigator.userAgent) || "";
  if (ua.includes("Firefox/")) return "firefox";
  if (ua.includes("Edg/")) return "edge";
  if (ua.includes("OPR/")) return "opera";
  return "chromium";
}

async function getConfig() {
  const stored = await chrome.storage.local.get([
    "bridgeToken",
    "bridgePort",
    "bridgePairedAt",
    "bridgeLang",
  ]);
  return {
    token: stored.bridgeToken || "",
    port: Number(stored.bridgePort) || DEFAULT_PORT,
    pairedAt: stored.bridgePairedAt || null,
    lang: stored.bridgeLang || "en",
  };
}

async function setConnectionState(patch) {
  const prev = (await chrome.storage.session.get("connState")).connState || {};
  const next = { ...prev, ...patch, updatedAt: Date.now() };
  await chrome.storage.session.set({ connState: next });
  const badgeText = next.connected ? "ON" : "";
  await chrome.action.setBadgeText({ text: badgeText });
  if (next.connected) {
    await chrome.action.setBadgeBackgroundColor({ color: "#2E6F4E" });
  }
  // Notify open side panel if listening
  try {
    await chrome.runtime.sendMessage({ type: "bridge_state_changed", state: next });
  } catch (_) {
    // Side panel is closed; safe to ignore.
  }
}

function isRestrictedUrl(url) {
  if (!url || typeof url !== "string") return true;
  const lower = url.trim().toLowerCase();
  if (!lower.startsWith("http://") && !lower.startsWith("https://")) return true;
  try {
    const u = new URL(url);
    const forbidden = [
      "chromewebstore.google.com",
      "chrome.google.com",
      "addons.mozilla.org",
      "microsoftedge.microsoft.com",
    ];
    return forbidden.includes(u.hostname.toLowerCase());
  } catch (_) {
    return true;
  }
}

async function ensureContentScript(tabId) {
  await chrome.scripting.executeScript({
    target: { tabId },
    files: ["content/agent-dom.js"],
  });
}

async function sendTabCommand(tabId, payload) {
  await ensureContentScript(tabId);
  return await chrome.tabs.sendMessage(tabId, {
    source: "versowork-sw",
    ...payload,
  });
}

async function resolveTargetTab(explicitTabId) {
  if (typeof explicitTabId === "number") {
    const tab = await chrome.tabs.get(explicitTabId);
    return tab;
  }
  const [active] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (active) return active;
  const [fallback] = await chrome.tabs.query({ active: true });
  return fallback || null;
}

async function captureVisibleTabLocked(windowId) {
  // Rule #16: explicit state locking in chrome.storage.session prevents concurrent capture collisions.
  const { captureLock = "idle" } = await chrome.storage.session.get("captureLock");
  if (captureLock === "capturing") {
    throw new Error("A tab screenshot capture is already in progress.");
  }
  await chrome.storage.session.set({ captureLock: "capturing" });
  try {
    const dataUrl = await chrome.tabs.captureVisibleTab(windowId, { format: "png" });
    return dataUrl;
  } finally {
    await chrome.storage.session.set({ captureLock: "idle" });
  }
}

async function handleBridgeRpc(action, params) {
  if (action === "list_tabs") {
    const allTabs = await chrome.tabs.query({});
    const tabs = allTabs
      .filter((t) => t.url && !isRestrictedUrl(t.url))
      .map((t) => ({
        id: t.id,
        windowId: t.windowId,
        title: t.title || "Untitled",
        url: t.url || "",
        active: Boolean(t.active),
      }));
    return { ok: true, data: { tabs } };
  }

  if (action === "get_tab_meta") {
    const tab = await resolveTargetTab(params && params.tab_id);
    if (!tab) return { ok: false, error: "No active browser tab found." };
    return {
      ok: true,
      url: tab.url || "",
      title: tab.title || "",
      data: { id: tab.id, url: tab.url || "", title: tab.title || "" },
    };
  }

  if (action === "navigate") {
    const targetUrl = String((params && (params.url || params.value)) || "").trim();
    if (isRestrictedUrl(targetUrl)) {
      return { ok: false, error: "Navigation only supports non-restricted http/https URLs." };
    }
    const tab = await resolveTargetTab(params && params.tab_id);
    if (!tab || typeof tab.id !== "number") {
      return { ok: false, error: "No target tab available for navigation." };
    }
    const updated = await chrome.tabs.update(tab.id, { url: targetUrl });
    return {
      ok: true,
      data: {
        url: updated.url || targetUrl,
        title: updated.title || targetUrl,
        message: `Navigated tab ${tab.id} to ${targetUrl}`,
      },
    };
  }

  const tab = await resolveTargetTab(params && params.tab_id);
  if (!tab || typeof tab.id !== "number") {
    return { ok: false, error: "No active browser tab available." };
  }
  if (isRestrictedUrl(tab.url)) {
    return { ok: false, error: "This browser tab uses a restricted scheme or store page." };
  }

  if (action === "capture_tab") {
    const dataUrl = await captureVisibleTabLocked(tab.windowId);
    return {
      ok: true,
      data: {
        url: tab.url || "",
        title: tab.title || "Untitled",
        data_url: dataUrl,
      },
    };
  }

  const domResult = await sendTabCommand(tab.id, { action, params: params || {} });
  if (!domResult || !domResult.ok) {
    return {
      ok: false,
      error: (domResult && domResult.error) || `DOM action '${action}' failed.`,
    };
  }
  return {
    ok: true,
    data: {
      url: tab.url || "",
      title: tab.title || "Untitled",
      ...(domResult.data || {}),
    },
  };
}

async function sendHeartbeatPing() {
  if (!bridgeSocket || bridgeSocket.readyState !== WebSocket.OPEN) return;
  let activeMeta = null;
  try {
    const tab = await resolveTargetTab();
    if (tab && tab.url && !isRestrictedUrl(tab.url)) {
      activeMeta = { id: tab.id, title: (tab.title || "").slice(0, 140), url: tab.url.slice(0, 500) };
    }
  } catch (_) {
    // Ignore tab query failure when no window is open.
  }
  bridgeSocket.send(
    JSON.stringify({
      type: "ping",
      ts: Date.now(),
      active_tab: activeMeta,
    })
  );
}

async function connectWebSocket() {
  if (socketConnecting) return;
  if (bridgeSocket && (bridgeSocket.readyState === WebSocket.OPEN || bridgeSocket.readyState === WebSocket.CONNECTING)) {
    await sendHeartbeatPing();
    return;
  }
  const cfg = await getConfig();
  if (!cfg.token) {
    await setConnectionState({ connected: false, paired: false, detail: "Not paired" });
    return;
  }

  socketConnecting = true;
  const wsUrl = `ws://127.0.0.1:${cfg.port}/browser-bridge/ws`;
  try {
    const ws = new WebSocket(wsUrl);
    bridgeSocket = ws;

    ws.addEventListener("open", () => {
      socketConnecting = false;
      ws.send(
        JSON.stringify({
          type: "auth",
          token: cfg.token,
          client_name: "VersoWork Browser Companion",
          browser_family: detectBrowserFamily(),
        })
      );
    });

    ws.addEventListener("message", async (ev) => {
      let msg;
      try {
        msg = JSON.parse(String(ev.data || "{}"));
      } catch (_) {
        return;
      }

      if (msg.type === "auth_ok") {
        await setConnectionState({
          connected: true,
          paired: true,
          sessionId: msg.session_id,
          detail: "Connected to VersoWork Desktop",
        });
        await sendHeartbeatPing();
        return;
      }

      if (msg.type === "pong" && typeof msg.ts === "number") {
        const rtt = Math.max(0, Date.now() - msg.ts);
        await setConnectionState({ connected: true, paired: true, latencyMs: rtt });
        return;
      }

      if (msg.type === "rpc_request" && msg.id) {
        let reply;
        try {
          reply = await handleBridgeRpc(msg.action, msg.params || {});
        } catch (err) {
          reply = { ok: false, error: err && err.message ? err.message : String(err) };
        }
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(
            JSON.stringify({
              type: "rpc_response",
              id: msg.id,
              ...reply,
            })
          );
        }
      }
    });

    ws.addEventListener("close", async (ev) => {
      socketConnecting = false;
      if (bridgeSocket === ws) bridgeSocket = null;
      if (ev.code === 4001) {
        // Token revoked by desktop user — clear stored token cleanly.
        await chrome.storage.local.remove(["bridgeToken", "bridgePairedAt"]);
        await setConnectionState({
          connected: false,
          paired: false,
          detail: "Pairing revoked in VersoWork Desktop",
        });
      } else {
        await setConnectionState({
          connected: false,
          paired: true,
          detail: "Waiting for VersoWork Desktop on 127.0.0.1:" + cfg.port,
        });
      }
    });

    ws.addEventListener("error", () => {
      socketConnecting = false;
    });
  } catch (err) {
    socketConnecting = false;
    await setConnectionState({
      connected: false,
      paired: Boolean(cfg.token),
      detail: err && err.message ? err.message : "Connection failed",
    });
  }
}

async function pushContextToDesktop(kind, tab, extraSelection) {
  const cfg = await getConfig();
  if (!cfg.token) {
    throw new Error("Pair the extension with VersoWork Desktop first.");
  }
  if (!tab || typeof tab.id !== "number" || isRestrictedUrl(tab.url)) {
    throw new Error("Cannot capture a restricted browser page.");
  }
  const snap = await sendTabCommand(tab.id, { action: "snapshot", params: {} });
  const text = (snap && snap.ok && snap.data && snap.data.text) || "";
  const selection = extraSelection || (snap && snap.ok && snap.data && snap.data.selection) || "";

  const resp = await fetch(`http://127.0.0.1:${cfg.port}/browser-bridge/context`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Verso-Bridge-Token": cfg.token,
    },
    body: JSON.stringify({
      kind,
      url: tab.url || "",
      title: tab.title || "Browser Tab",
      content: text,
      selection,
    }),
  });
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.detail || `HTTP ${resp.status}`);
  }
  const out = await resp.json();
  // Rule #9: always show visible toast feedback on context capture.
  await sendTabCommand(tab.id, {
    action: "show_toast",
    params: {
      message:
        kind === "selection"
          ? "Selection sent to VersoWork Desktop"
          : "Page context sent to VersoWork Desktop",
    },
  }).catch(() => {});
  return out;
}

async function setupExtension() {
  // Rule #2: exact openPanelOnActionClick property name (never openPanelOnActionIconClick!).
  if (chrome.sidePanel && chrome.sidePanel.setPanelBehavior) {
    await chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true });
  }
  await chrome.alarms.create(HEARTBEAT_ALARM, { periodInMinutes: 0.4 });

  await chrome.contextMenus.removeAll();
  chrome.contextMenus.create({
    id: "versowork-send-selection",
    title: "Send selection to VersoWork",
    contexts: ["selection"],
  });
  chrome.contextMenus.create({
    id: "versowork-send-page",
    title: "Send page context to VersoWork",
    contexts: ["page"],
  });

  await connectWebSocket();
}

chrome.runtime.onInstalled.addListener(() => {
  void setupExtension();
});

chrome.runtime.onStartup.addListener(() => {
  void setupExtension();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === HEARTBEAT_ALARM) {
    void connectWebSocket();
  }
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  void (async () => {
    try {
      if (info.menuItemId === "versowork-send-selection") {
        await pushContextToDesktop("selection", tab, info.selectionText || "");
      } else if (info.menuItemId === "versowork-send-page") {
        await pushContextToDesktop("page", tab, "");
      }
    } catch (err) {
      if (tab && typeof tab.id === "number") {
        await sendTabCommand(tab.id, {
          action: "show_toast",
          params: { message: "VersoWork: " + (err && err.message ? err.message : "Failed"), isError: true },
        }).catch(() => {});
      }
    }
  })();
});

// Rule #5: async message handler returns true synchronously to keep channel open.
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  (async () => {
    try {
      if (!message || typeof message !== "object") {
        sendResponse({ ok: false, error: "Invalid message" });
        return;
      }

      if (message.type === "get_state") {
        const cfg = await getConfig();
        const connState = (await chrome.storage.session.get("connState")).connState || {
          connected: false,
          paired: Boolean(cfg.token),
        };
        sendResponse({ ok: true, config: { port: cfg.port, paired: Boolean(cfg.token), lang: cfg.lang }, state: connState });
        return;
      }

      if (message.type === "pair_with_code") {
        const port = Number(message.port) || DEFAULT_PORT;
        const resp = await fetch(`http://127.0.0.1:${port}/browser-bridge/pair/exchange`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            code: String(message.code || ""),
            client_name: "VersoWork Browser Companion",
            browser_family: detectBrowserFamily(),
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.bridge_token) {
          sendResponse({ ok: false, error: data.detail || `Pairing failed (${resp.status})` });
          return;
        }
        await chrome.storage.local.set({
          bridgeToken: data.bridge_token,
          bridgePort: port,
          bridgePairedAt: data.paired_at || Math.floor(Date.now() / 1000),
        });
        if (bridgeSocket) {
          try {
            bridgeSocket.close();
          } catch (_) {}
          bridgeSocket = null;
        }
        await connectWebSocket();
        sendResponse({ ok: true, pairedAt: data.paired_at });
        return;
      }

      if (message.type === "unpair_local") {
        await chrome.storage.local.remove(["bridgeToken", "bridgePairedAt"]);
        if (bridgeSocket) {
          try {
            bridgeSocket.close();
          } catch (_) {}
          bridgeSocket = null;
        }
        await setConnectionState({ connected: false, paired: false, detail: "Disconnected" });
        sendResponse({ ok: true });
        return;
      }

      if (message.type === "reconnect_now") {
        await connectWebSocket();
        const connState = (await chrome.storage.session.get("connState")).connState || {};
        sendResponse({ ok: true, state: connState });
        return;
      }

      if (message.type === "capture_to_desktop") {
        const tab = await resolveTargetTab();
        const kind = message.kind || "page";
        const out = await pushContextToDesktop(kind, tab, "");
        sendResponse({ ok: true, item: out.item });
        return;
      }

      if (message.type === "inspect_active_tab") {
        const res = await handleBridgeRpc(message.action || "snapshot", {});
        sendResponse(res);
        return;
      }

      if (message.type === "quick_ask") {
        const cfg = await getConfig();
        if (!cfg.token) {
          sendResponse({ ok: false, error: "Pair with VersoWork Desktop first." });
          return;
        }
        const tab = await resolveTargetTab();
        let pageCtx = "";
        let tabUrl = "";
        let tabTitle = "";
        if (tab && typeof tab.id === "number" && !isRestrictedUrl(tab.url)) {
          tabUrl = tab.url || "";
          tabTitle = tab.title || "";
          const snap = await sendTabCommand(tab.id, { action: "snapshot", params: {} }).catch(() => null);
          if (snap && snap.ok && snap.data) {
            pageCtx = snap.data.selection
              ? `Selected text:\n${snap.data.selection}\n\nPage text:\n${snap.data.text || ""}`
              : snap.data.text || "";
          }
        }
        const resp = await fetch(`http://127.0.0.1:${cfg.port}/browser-bridge/quick-ask`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Verso-Bridge-Token": cfg.token,
          },
          body: JSON.stringify({
            prompt: String(message.prompt || ""),
            url: tabUrl,
            title: tabTitle,
            page_context: pageCtx.slice(0, 24000),
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          sendResponse({ ok: false, error: data.detail || `HTTP ${resp.status}` });
          return;
        }
        sendResponse({ ok: true, answer: data.answer, model: data.model, provider: data.provider });
        return;
      }

      sendResponse({ ok: false, error: `Unknown message type '${message.type}'` });
    } catch (err) {
      sendResponse({ ok: false, error: err && err.message ? err.message : String(err) });
    }
  })();
  return true;
});

void connectWebSocket();
