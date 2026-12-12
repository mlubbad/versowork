/* VersoWork Browser Companion — On-Demand Semantic DOM Content Script (SKY-1151).
 *
 * Security & Performance guarantees:
 * - Idempotent registration (safe across repeated executeScript calls).
 * - Never touches password inputs, credit-card autocomplete inputs, or payment iframes.
 * - Semantic @e1..@eN element indexing (avoids brittle raw pixel clicking).
 * - requestAnimationFrame batching for visual outlines (Rule #6).
 * - Shadow-DOM floating "VersoWork Active · Stop" pill during agent actions.
 */

if (!window.__VERSOWORK_DOM_AGENT__) {
  window.__VERSOWORK_DOM_AGENT__ = true;

  const refToElement = new Map();
  let agentHalted = false;
  let overlayHost = null;
  let pillTimeout = null;

  const SENSITIVE_AUTOCOMPLETE = [
    "current-password",
    "new-password",
    "one-time-code",
    "cc-name",
    "cc-given-name",
    "cc-family-name",
    "cc-number",
    "cc-exp",
    "cc-exp-month",
    "cc-exp-year",
    "cc-csc",
    "cc-type",
  ];

  const PAYMENT_HOST_PATTERNS = [
    "js.stripe.com",
    "checkout.stripe.com",
    "hooks.stripe.com",
    "paypal.com",
    "braintreegateway.com",
    "adyen.com",
  ];

  function isPaymentFrame() {
    const h = (location.hostname || "").toLowerCase();
    return PAYMENT_HOST_PATTERNS.some((p) => h === p || h.endsWith("." + p));
  }

  function isSensitiveField(el) {
    if (!el || el.nodeType !== 1) return false;
    const tag = el.tagName.toLowerCase();
    const type = String(el.getAttribute("type") || "").toLowerCase();
    if (tag === "input" && type === "password") return true;
    const ac = String(el.getAttribute("autocomplete") || "").toLowerCase();
    if (ac && SENSITIVE_AUTOCOMPLETE.some((s) => ac.includes(s))) return true;
    const nameId = (
      String(el.getAttribute("name") || "") +
      " " +
      String(el.getAttribute("id") || "") +
      " " +
      String(el.getAttribute("aria-label") || "")
    ).toLowerCase();
    if (/\b(password|passwd|cvv|cvc|card[-_ ]?number|passcode)\b/.test(nameId)) {
      return true;
    }
    return false;
  }

  function isVisible(el) {
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    const style = window.getComputedStyle(el);
    if (style.visibility === "hidden" || style.display === "none" || Number(style.opacity) === 0) {
      return false;
    }
    return true;
  }

  function computeLabel(el) {
    const aria = el.getAttribute("aria-label");
    if (aria && aria.trim()) return aria.trim();
    const id = el.getAttribute("id");
    if (id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
      if (lbl && lbl.innerText && lbl.innerText.trim()) return lbl.innerText.trim();
    }
    const parentLabel = el.closest("label");
    if (parentLabel && parentLabel.innerText && parentLabel.innerText.trim()) {
      return parentLabel.innerText.trim();
    }
    const placeholder = el.getAttribute("placeholder");
    if (placeholder && placeholder.trim()) return placeholder.trim();
    const title = el.getAttribute("title");
    if (title && title.trim()) return title.trim();
    const txt = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
    if (txt) return txt.slice(0, 120);
    const val = el.value && typeof el.value === "string" ? el.value.trim() : "";
    return val.slice(0, 80);
  }

  function ensureShadowRoot() {
    if (overlayHost && document.documentElement.contains(overlayHost)) {
      return overlayHost.shadowRoot;
    }
    overlayHost = document.createElement("div");
    overlayHost.setAttribute("data-versowork-ui", "1");
    const shadow = overlayHost.attachShadow({ mode: "open" });
    const style = document.createElement("style");
    style.textContent = `
      .vw-pill {
        position: fixed;
        inset-block-end: 16px;
        inset-inline-end: 16px;
        z-index: 2147483646;
        display: flex;
        align-items: center;
        gap: 10px;
        padding: 8px 12px;
        border-radius: 10px;
        background: #18181A;
        color: #F4F3EF;
        border: 1px solid rgba(255, 255, 255, 0.12);
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.24);
        font: 500 12.5px/1.3 -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
      }
      .vw-dot {
        width: 8px;
        height: 8px;
        border-radius: 4px;
        background: #C6613F;
        flex-shrink: 0;
      }
      .vw-stop {
        appearance: none;
        border: 1px solid rgba(255, 255, 255, 0.18);
        background: #27272A;
        color: #F4F3EF;
        border-radius: 6px;
        padding: 4px 8px;
        font: 500 11.5px/1.2 inherit;
        cursor: pointer;
      }
      .vw-stop:hover {
        background: #991B1B;
        border-color: #DC2626;
      }
      .vw-toast {
        position: fixed;
        inset-block-start: 16px;
        inset-inline-end: 16px;
        z-index: 2147483647;
        padding: 10px 14px;
        border-radius: 10px;
        background: #18181A;
        color: #F4F3EF;
        border: 1px solid rgba(255, 255, 255, 0.12);
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.22);
        font: 500 12.5px/1.35 -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
      }
      .vw-toast.err {
        background: #7F1D1D;
        border-color: rgba(252, 165, 165, 0.35);
      }
    `;
    shadow.appendChild(style);
    document.documentElement.appendChild(overlayHost);
    return shadow;
  }

  function showToast(message, isError = false) {
    const shadow = ensureShadowRoot();
    const existing = shadow.querySelector(".vw-toast");
    if (existing) existing.remove();
    const el = document.createElement("div");
    el.className = isError ? "vw-toast err" : "vw-toast";
    el.textContent = message;
    shadow.appendChild(el);
    window.setTimeout(() => {
      el.remove();
    }, 3200);
  }

  function showActivePill(statusText) {
    const shadow = ensureShadowRoot();
    let pill = shadow.querySelector(".vw-pill");
    if (!pill) {
      pill = document.createElement("div");
      pill.className = "vw-pill";
      const dot = document.createElement("span");
      dot.className = "vw-dot";
      const txt = document.createElement("span");
      txt.className = "vw-status";
      const btn = document.createElement("button");
      btn.className = "vw-stop";
      btn.type = "button";
      btn.textContent = "Stop";
      btn.addEventListener("click", () => {
        agentHalted = true;
        pill.remove();
        showToast("VersoWork automation paused on this tab", true);
      });
      pill.append(dot, txt, btn);
      shadow.appendChild(pill);
    }
    const statusNode = pill.querySelector(".vw-status");
    if (statusNode) statusNode.textContent = statusText;
    if (pillTimeout) window.clearTimeout(pillTimeout);
    pillTimeout = window.setTimeout(() => {
      pill.remove();
    }, 6000);
  }

  async function flashElement(el) {
    // Rule #6: modify styles inside requestAnimationFrame without layout thrashing.
    const prevOutline = el.style.outline;
    const prevOffset = el.style.outlineOffset;
    await new Promise((resolve) =>
      window.requestAnimationFrame(() => {
        el.style.outline = "2px solid #C6613F";
        el.style.outlineOffset = "2px";
        resolve();
      })
    );
    window.setTimeout(() => {
      window.requestAnimationFrame(() => {
        el.style.outline = prevOutline;
        el.style.outlineOffset = prevOffset;
      });
    }, 900);
  }

  function buildSnapshot() {
    if (isPaymentFrame()) {
      throw new Error("Payment checkout frames are blocked for security.");
    }
    refToElement.clear();
    const selector = [
      "a[href]",
      "button",
      "input:not([type='hidden'])",
      "textarea",
      "select",
      "[role='button']",
      "[role='link']",
      "[role='tab']",
      "[role='menuitem']",
      "[role='checkbox']",
      "[role='switch']",
      "[role='combobox']",
      "[contenteditable='true']",
    ].join(",");

    const candidates = Array.from(document.querySelectorAll(selector));
    const elements = [];
    let idx = 1;

    for (const el of candidates) {
      if (idx > 160) break;
      if (el.disabled || el.getAttribute("aria-disabled") === "true") continue;
      if (isSensitiveField(el)) continue;
      if (!isVisible(el)) continue;

      const ref = `@e${idx++}`;
      refToElement.set(ref, el);
      const tag = el.tagName.toLowerCase();
      const type = String(el.getAttribute("type") || "").toLowerCase();
      const role = String(el.getAttribute("role") || type || "").toLowerCase();
      const label = computeLabel(el);
      let val = "";
      if (tag === "input" || tag === "textarea" || tag === "select") {
        if (type === "checkbox" || type === "radio") {
          val = el.checked ? "checked" : "unchecked";
        } else if (typeof el.value === "string") {
          val = el.value.slice(0, 80);
        }
      }
      elements.push({ ref, tag, role, label, value: val });
    }

    const selection = String(window.getSelection ? window.getSelection().toString() : "").trim();
    const mainRoot = document.querySelector("main, article, [role='main']") || document.body;
    const rawText = (mainRoot && mainRoot.innerText ? mainRoot.innerText : "")
      .replace(/\n{3,}/g, "\n\n")
      .trim()
      .slice(0, 20000);

    return {
      elements,
      text: rawText,
      selection: selection.slice(0, 8000),
    };
  }

  function extractTables() {
    const tables = Array.from(document.querySelectorAll("table")).slice(0, 10);
    return tables.map((tbl, idx) => {
      const rows = Array.from(tbl.querySelectorAll("tr"))
        .slice(0, 100)
        .map((tr) =>
          Array.from(tr.querySelectorAll("th, td")).map((cell) =>
            (cell.innerText || cell.textContent || "").replace(/\s+/g, " ").trim()
          )
        )
        .filter((r) => r.length > 0);
      const caption = tbl.querySelector("caption");
      return {
        index: idx + 1,
        caption: caption ? caption.innerText.trim() : "",
        headers: rows[0] || [],
        rows: rows.slice(1),
      };
    });
  }

  function resolveElementOrThrow(ref) {
    if (agentHalted) {
      throw new Error("User clicked Stop on this tab. Reload or re-enable from the Side Panel.");
    }
    if (isPaymentFrame()) {
      throw new Error("Actions on payment frames are blocked.");
    }
    const key = String(ref || "").trim();
    const el = refToElement.get(key);
    if (!el || !document.documentElement.contains(el)) {
      throw new Error(
        `Element ref '${key}' is stale or missing. Call browser_tab(action='snapshot') first to refresh refs.`
      );
    }
    if (isSensitiveField(el)) {
      throw new Error("Refusing to interact with password or payment card field.");
    }
    return el;
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg || msg.source !== "versowork-sw") return false;
    (async () => {
      try {
        const action = msg.action;
        const params = msg.params || {};

        if (action === "show_toast") {
          showToast(String(params.message || "VersoWork"), Boolean(params.isError));
          sendResponse({ ok: true, data: {} });
          return;
        }

        if (action === "reset_halt") {
          agentHalted = false;
          sendResponse({ ok: true, data: { halted: false } });
          return;
        }

        if (action === "snapshot") {
          const snap = buildSnapshot();
          sendResponse({ ok: true, data: snap });
          return;
        }

        if (action === "extract_table") {
          const tables = extractTables();
          sendResponse({ ok: true, data: { tables } });
          return;
        }

        if (action === "click") {
          const el = resolveElementOrThrow(params.ref);
          showActivePill(`VersoWork · Clicking ${params.ref}`);
          el.scrollIntoView({ block: "center", behavior: "instant" });
          await flashElement(el);
          el.click();
          sendResponse({
            ok: true,
            data: { message: `Clicked ${params.ref} (${computeLabel(el) || el.tagName.toLowerCase()})` },
          });
          return;
        }

        if (action === "fill") {
          const el = resolveElementOrThrow(params.ref);
          const val = String(params.value ?? "");
          showActivePill(`VersoWork · Filling ${params.ref}`);
          el.scrollIntoView({ block: "center", behavior: "instant" });
          await flashElement(el);
          el.focus();
          if (el.isContentEditable) {
            el.textContent = val;
          } else {
            const proto =
              el.tagName.toLowerCase() === "textarea"
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
            if (setter) setter.call(el, val);
            else el.value = val;
          }
          el.dispatchEvent(new Event("input", { bubbles: true }));
          el.dispatchEvent(new Event("change", { bubbles: true }));
          sendResponse({
            ok: true,
            data: { message: `Filled ${params.ref} (${computeLabel(el) || "field"})` },
          });
          return;
        }

        if (action === "select") {
          const el = resolveElementOrThrow(params.ref);
          if (el.tagName.toLowerCase() !== "select") {
            throw new Error(`Element ${params.ref} is not a <select> control.`);
          }
          const target = String(params.value ?? "").trim();
          const opt = Array.from(el.options).find(
            (o) => o.value === target || o.text.trim().toLowerCase() === target.toLowerCase()
          );
          if (!opt) {
            throw new Error(`Option '${target}' not found on ${params.ref}.`);
          }
          showActivePill(`VersoWork · Selecting ${params.ref}`);
          await flashElement(el);
          el.value = opt.value;
          el.dispatchEvent(new Event("input", { bubbles: true }));
          el.dispatchEvent(new Event("change", { bubbles: true }));
          sendResponse({
            ok: true,
            data: { message: `Selected '${opt.text.trim()}' on ${params.ref}` },
          });
          return;
        }

        if (action === "scroll") {
          if (agentHalted) {
            throw new Error("User clicked Stop on this tab.");
          }
          const dir = String(params.value || "down").toLowerCase();
          showActivePill(`VersoWork · Scrolling ${dir}`);
          const step = Math.round(window.innerHeight * 0.75);
          if (dir === "top") window.scrollTo({ top: 0, behavior: "instant" });
          else if (dir === "bottom") window.scrollTo({ top: document.documentElement.scrollHeight, behavior: "instant" });
          else if (dir === "up") window.scrollBy({ top: -step, behavior: "instant" });
          else window.scrollBy({ top: step, behavior: "instant" });
          sendResponse({ ok: true, data: { message: `Scrolled ${dir}` } });
          return;
        }

        sendResponse({ ok: false, error: `Unsupported DOM action '${action}'` });
      } catch (err) {
        sendResponse({ ok: false, error: err && err.message ? err.message : String(err) });
      }
    })();
    return true;
  });
}
