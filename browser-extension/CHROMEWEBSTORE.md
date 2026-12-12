# Chrome Web Store Listing & Compliance: VersoWork Browser Companion

- **Extension Name:** VersoWork Browser Companion
- **Version:** `0.2.0`
- **Last Updated:** `2026-12-12`
- **Category:** Productivity / Developer Tools
- **Repository:** `https://github.com/mlubbad/versowork`

## Short Description (under 132 characters)
Connect live browser tabs to your local VersoWork desktop app to capture page context, extract tables, and run approved actions.

## Detailed Store Description
VersoWork Browser Companion connects your web browser directly to your local VersoWork desktop workspace on macOS, Windows, and Linux.

Key benefits:
- Send clean page text, highlighted selections, and HTML tables directly into your active VersoWork conversation in one click or from the right-click menu.
- Open the companion side panel alongside any webpage to ask your configured model (Anthropic Claude, Google Gemini, OpenAI, OpenRouter, or local Ollama models) questions about what you are reading.
- Run user-approved in-tab form filling, clicking, and navigation tasks without leaving your signed-in browser session, with an on-page Stop button and password/payment field protection.
- Keep your data local: all communication stays strictly on your own computer (`127.0.0.1`) protected by a 6-digit pairing code stored in your operating system keychain.

## Permissions Justification

| Permission | Plain-English Review Justification |
|---|---|
| `storage` | Saves the local 6-digit pairing token, local port number, and user language preference so the browser stays paired across browser restarts. |
| `tabs` | Reads the active tab title and URL to enforce user-configured Allowed Sites and Blocked Sites lists and to prevent actions on restricted browser pages. |
| `scripting` | Injects the on-demand page reader and element mapper into the active tab only when the user captures context or approves an automated tab action. |
| `sidePanel` | Displays the VersoWork companion panel beside the active webpage when the user clicks the toolbar icon. |
| `alarms` | Keeps the local loopback connection health indicator accurate when the browser suspends idle background workers. |
| `contextMenus` | Adds "Send selection to VersoWork" and "Send page context to VersoWork" to the right-click menu for quick capture. |
| `http://127.0.0.1/*`, `http://localhost/*` | Connects strictly to the user's own local VersoWork desktop application running on the same machine. |
| `https://*/*`, `http://*/*` | Allows the user to capture page text, extract tables, and run approved actions from the side panel on whichever websites they visit and permit. |

## Privacy & Data Use Disclosure
- **Remote servers:** This extension transmits zero telemetry, analytics, or browsing data to any third-party or developer-operated server.
- **Local-only transport:** All captured page text and tab metadata travel exclusively over loopback (`127.0.0.1`) to the VersoWork desktop app installed on the user's own device.
- **Sensitive fields:** Password inputs (`type="password"`), credit-card autocomplete fields (`cc-*`), and payment checkout frames are excluded from page snapshots and blocked from automated interaction.

## Version History
- **`0.2.0` (2026-12-12):** Initial release of VersoWork Browser Companion (Chromium Manifest V3 + Firefox Manifest V3) with 6-digit Keychain pairing, bilingual English/Arabic Side Panel, context inbox capture, and HITL-gated tab actions.
