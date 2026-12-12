/* VersoWork Browser Companion: Side Panel Controller (SKY-1151).
 * Strict MV3 CSP compliance: zero eval, zero inline handlers, full EN/AR RTL switch.
 */

const COPY = {
  en: {
    dir: "ltr",
    toggleLabel: "العربية",
    notPaired: "Not paired",
    connected: "Connected to VersoWork",
    waiting: "Waiting for VersoWork Desktop",
    ping: "Ping",
    pairTitle: "Pair with VersoWork Desktop",
    pairDesc: "Open Settings and select Browser in Chrome inside VersoWork Desktop to generate a 6-digit pairing code.",
    codeLabel: "6-digit pairing code",
    portLabel: "Local sidecar port",
    connectBtn: "Connect browser",
    captureHeading: "Current tab context",
    sendPage: "Send page to chat",
    sendSelection: "Send selection",
    inspectDom: "Map elements",
    extractTables: "Extract tables",
    inspectorHeading: "Indexed elements",
    askHeading: "Ask active model about this tab",
    askPlaceholder: "Summarize key numbers or draft a reply",
    askBtn: "Ask",
    askingBtn: "Thinking…",
    unpairBtn: "Disconnect browser",
    sentPageOk: "Page context added to VersoWork inbox",
    sentSelOk: "Selection added to VersoWork inbox",
  },
  ar: {
    dir: "rtl",
    toggleLabel: "English",
    notPaired: "غير مقترن",
    connected: "متصل بتطبيق VersoWork",
    waiting: "بانتظار تشغيل VersoWork على سطح المكتب",
    ping: "فحص",
    pairTitle: "إقران المتصفح بتطبيق VersoWork",
    pairDesc: "افتح الإعدادات ثم قسم إضافة المتصفح داخل تطبيق VersoWork لتوليد رمز إقران مكوّن من 6 أرقام.",
    codeLabel: "رمز الإقران (6 أرقام)",
    portLabel: "منفذ الخادم المحلي",
    connectBtn: "ربط المتصفح",
    captureHeading: "سياق التبويب الحالي",
    sendPage: "إرسال الصفحة للمحادثة",
    sendSelection: "إرسال النص المحدد",
    inspectDom: "فهرسة العناصر",
    extractTables: "استخراج الجداول",
    inspectorHeading: "العناصر التفاعلية المفهرسة",
    askHeading: "اسأل النموذج النشط عن هذا التبويب",
    askPlaceholder: "لخّص أهم الأرقام في الصفحة أو صُغ ردّاً مختصراً",
    askBtn: "إرسال",
    askingBtn: "جاري التحليل…",
    unpairBtn: "فصل المتصفح",
    sentPageOk: "أُضيف سياق الصفحة إلى صندوق VersoWork",
    sentSelOk: "أُضيف النص المحدد إلى صندوق VersoWork",
  },
};

let currentLang = "en";
let currentPort = 18410;

function $(id) {
  return document.getElementById(id);
}

function applyLanguage(lang) {
  currentLang = COPY[lang] ? lang : "en";
  const t = COPY[currentLang];
  document.documentElement.lang = currentLang;
  document.documentElement.dir = t.dir;

  $("langToggle").textContent = t.toggleLabel;
  $("reconnectBtn").textContent = t.ping;
  $("pairTitle").textContent = t.pairTitle;
  $("pairDesc").textContent = t.pairDesc;
  $("codeLabel").textContent = t.codeLabel;
  $("portLabel").textContent = t.portLabel;
  $("pairSubmitBtn").textContent = t.connectBtn;
  $("captureHeading").textContent = t.captureHeading;
  $("sendPageLbl").textContent = t.sendPage;
  $("sendSelectionLbl").textContent = t.sendSelection;
  $("inspectDomLbl").textContent = t.inspectDom;
  $("extractTablesLbl").textContent = t.extractTables;
  $("inspectorHeading").textContent = t.inspectorHeading;
  $("askHeading").textContent = t.askHeading;
  $("askInput").placeholder = t.askPlaceholder;
  $("askSendBtn").textContent = t.askBtn;
  $("unpairBtn").textContent = t.unpairBtn;
}

function renderBridgeState(paired, state) {
  const t = COPY[currentLang];
  const dot = $("statusDot");
  const lbl = $("statusLabel");
  const sub = $("statusSub");

  $("pairView").hidden = Boolean(paired);
  $("connectedView").hidden = !paired;

  if (!paired) {
    dot.className = "status-dot offline";
    lbl.textContent = t.notPaired;
    sub.textContent = `127.0.0.1:${currentPort}`;
    return;
  }

  if (state && state.connected) {
    dot.className = "status-dot online";
    lbl.textContent = t.connected;
    const lat = typeof state.latencyMs === "number" ? ` · ${state.latencyMs} ms` : "";
    sub.textContent = `127.0.0.1:${currentPort}${lat}`;
  } else {
    dot.className = "status-dot offline";
    lbl.textContent = t.waiting;
    sub.textContent = `127.0.0.1:${currentPort}`;
  }
}

function showFeedback(elId, msg, isError = false) {
  const node = $(elId);
  node.hidden = false;
  node.className = isError ? "feedback-msg error" : "feedback-msg";
  node.textContent = msg;
}

async function refreshState() {
  const res = await chrome.runtime.sendMessage({ type: "get_state" });
  if (!res || !res.ok) return;
  currentPort = res.config.port || 18410;
  $("portInput").value = String(currentPort);
  if (res.config.lang && COPY[res.config.lang] && res.config.lang !== currentLang) {
    applyLanguage(res.config.lang);
  }
  renderBridgeState(res.config.paired, res.state);
}

function renderInspectorItems(items) {
  const card = $("inspectorCard");
  const list = $("inspectorList");
  list.textContent = "";
  card.hidden = false;
  $("inspectorCount").textContent = String(items.length);

  for (const item of items.slice(0, 40)) {
    const row = document.createElement("div");
    row.className = "inspector-row";

    const key = document.createElement("span");
    key.className = "ref-keycap";
    key.dir = "ltr";
    key.textContent = item.ref;

    const lbl = document.createElement("span");
    lbl.className = "inspector-lbl";
    lbl.textContent = `${item.tag}${item.label ? " · " + item.label : ""}`;

    row.append(key, lbl);
    list.appendChild(row);
  }
}

function appendChatBubble(role, text) {
  const log = $("chatLog");
  const div = document.createElement("div");
  div.className = `chat-msg ${role}`;
  div.dir = "auto";
  div.textContent = text;
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

document.addEventListener("DOMContentLoaded", () => {
  applyLanguage("en");
  void refreshState();

  $("langToggle").addEventListener("click", async () => {
    const next = currentLang === "en" ? "ar" : "en";
    applyLanguage(next);
    await chrome.storage.local.set({ bridgeLang: next });
    await refreshState();
  });

  $("reconnectBtn").addEventListener("click", async () => {
    await chrome.runtime.sendMessage({ type: "reconnect_now" });
    await refreshState();
  });

  $("pairSubmitBtn").addEventListener("click", async () => {
    const code = $("pairCodeInput").value.trim();
    const port = Number($("portInput").value) || 18410;
    if (code.replace(/[^0-9]/g, "").length !== 6) {
      showFeedback("pairError", "Enter the 6-digit pairing code shown in VersoWork Settings", true);
      return;
    }
    $("pairSubmitBtn").disabled = true;
    $("pairError").hidden = true;
    try {
      const res = await chrome.runtime.sendMessage({ type: "pair_with_code", code, port });
      if (!res || !res.ok) {
        showFeedback("pairError", (res && res.error) || "Pairing failed", true);
        return;
      }
      $("pairCodeInput").value = "";
      await refreshState();
    } finally {
      $("pairSubmitBtn").disabled = false;
    }
  });

  $("unpairBtn").addEventListener("click", async () => {
    await chrome.runtime.sendMessage({ type: "unpair_local" });
    await refreshState();
  });

  $("sendPageBtn").addEventListener("click", async () => {
    const res = await chrome.runtime.sendMessage({ type: "capture_to_desktop", kind: "page" });
    if (!res || !res.ok) {
      showFeedback("actionFeedback", (res && res.error) || "Capture failed", true);
      return;
    }
    showFeedback("actionFeedback", COPY[currentLang].sentPageOk, false);
  });

  $("sendSelectionBtn").addEventListener("click", async () => {
    const res = await chrome.runtime.sendMessage({ type: "capture_to_desktop", kind: "selection" });
    if (!res || !res.ok) {
      showFeedback("actionFeedback", (res && res.error) || "Capture failed", true);
      return;
    }
    showFeedback("actionFeedback", COPY[currentLang].sentSelOk, false);
  });

  $("inspectDomBtn").addEventListener("click", async () => {
    const res = await chrome.runtime.sendMessage({ type: "inspect_active_tab", action: "snapshot" });
    if (!res || !res.ok) {
      showFeedback("actionFeedback", (res && res.error) || "Inspection failed", true);
      return;
    }
    const elements = (res.data && res.data.elements) || [];
    renderInspectorItems(elements);
    showFeedback("actionFeedback", `Indexed ${elements.length} interactive elements`, false);
  });

  $("extractTablesBtn").addEventListener("click", async () => {
    const res = await chrome.runtime.sendMessage({ type: "inspect_active_tab", action: "extract_table" });
    if (!res || !res.ok) {
      showFeedback("actionFeedback", (res && res.error) || "Table extraction failed", true);
      return;
    }
    const tables = (res.data && res.data.tables) || [];
    if (tables.length === 0) {
      showFeedback("actionFeedback", "No HTML tables found on this page", true);
      return;
    }
    await chrome.runtime.sendMessage({ type: "capture_to_desktop", kind: "table" });
    showFeedback("actionFeedback", `Extracted ${tables.length} table(s) and sent to VersoWork`, false);
  });

  $("askSendBtn").addEventListener("click", async () => {
    const prompt = $("askInput").value.trim();
    if (!prompt) return;
    $("askInput").value = "";
    appendChatBubble("user", prompt);
    $("askSendBtn").disabled = true;
    $("askSendBtn").textContent = COPY[currentLang].askingBtn;
    try {
      const res = await chrome.runtime.sendMessage({ type: "quick_ask", prompt });
      if (!res || !res.ok) {
        appendChatBubble("assistant", "Error: " + ((res && res.error) || "Request failed"));
      } else {
        appendChatBubble("assistant", res.answer || "(Empty response)");
      }
    } finally {
      $("askSendBtn").disabled = false;
      $("askSendBtn").textContent = COPY[currentLang].askBtn;
    }
  });
});

chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "bridge_state_changed") {
    renderBridgeState(Boolean(msg.state && msg.state.paired), msg.state);
  }
});
