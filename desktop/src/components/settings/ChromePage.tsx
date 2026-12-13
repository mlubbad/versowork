// Settings -> VersoWork in Chrome (SKY-1151 / SKY-1158): LIVE control center for the
// VersoWork Browser Companion extension (Chrome, Edge, Brave, Arc, Firefox MV3).

import { useEffect, useState } from "react";

import {
  type BrowserBridgeStatus,
  formatApiError,
  getBrowserBridgeStatus,
  initBrowserBridgePairing,
  revokeBrowserBridge,
  updateBrowserBridgePolicy,
} from "../../api/client";
import { BACKEND_ONLINE_EVENT } from "../../state/useBackendHealth";
import { InlineSelect, Row, Section } from "./controls";

// Collapse personal OS home prefixes (`/Users/<name>/` or `/home/<name>/` or `C:\Users\<name>\`)
// to `~/` in the rendered UI so screen shares and screenshots never expose local usernames,
// while Copy path still copies the full underlying path for `chrome://extensions`.
function formatDisplayPath(rawPath: string): string {
  return rawPath
    .replace(/^\/Users\/[^/]+\//, "~/")
    .replace(/^\/home\/[^/]+\//, "~/")
    .replace(/^[A-Za-z]:\\Users\\[^\\]+\\/, "~\\");
}

const DEFAULT_STATUS: BrowserBridgeStatus = {
  paired: false,
  connected: false,
  sessions: [],
  paired_client: null,
  paired_browser: null,
  paired_at: null,
  pairing_active: false,
  pairing_expires_in_sec: 0,
  site_policy: "ask",
  allowed_sites: [],
  blocked_sites: ["1password.com", "vault.bitwarden.com"],
  inbox_count: 0,
  extension_dir: "browser-extension",
};

export function ChromePage() {
  const [status, setStatus] = useState<BrowserBridgeStatus>(DEFAULT_STATUS);
  const [pairCode, setPairCode] = useState<{ formatted: string; expires_in_sec: number } | null>(null);
  const [allowDraft, setAllowDraft] = useState("");
  const [blockDraft, setBlockDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [copiedPath, setCopiedPath] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const load = async () => {
    try {
      const next = await getBrowserBridgeStatus();
      setStatus(next);
      setErr(null);
    } catch (e) {
      setErr(formatApiError(e, "Could not load browser bridge status."));
    }
  };

  useEffect(() => {
    void load();
    if (typeof window === "undefined") return;
    const onOnline = () => void load();
    window.addEventListener(BACKEND_ONLINE_EVENT, onOnline);
    return () => window.removeEventListener(BACKEND_ONLINE_EVENT, onOnline);
  }, []);

  const onGenerateCode = async () => {
    setBusy(true);
    setErr(null);
    try {
      const res = await initBrowserBridgePairing();
      setPairCode({ formatted: res.formatted, expires_in_sec: res.expires_in_sec });
      await load();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to generate pairing code.");
    } finally {
      setBusy(false);
    }
  };

  const onRevoke = async () => {
    setBusy(true);
    setErr(null);
    try {
      await revokeBrowserBridge();
      setPairCode(null);
      await load();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to revoke browser pairing.");
    } finally {
      setBusy(false);
    }
  };

  const onPolicyChange = async (nextPolicy: "ask" | "allow" | "read_only") => {
    try {
      const next = await updateBrowserBridgePolicy({ site_policy: nextPolicy });
      setStatus(next);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to update site policy.");
    }
  };

  const onAddAllowed = async () => {
    const dom = allowDraft.trim().toLowerCase();
    if (!dom) return;
    setAllowDraft("");
    try {
      const next = await updateBrowserBridgePolicy({
        allowed_sites: [...status.allowed_sites, dom],
      });
      setStatus(next);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to add allowed site.");
    }
  };

  const onRemoveAllowed = async (dom: string) => {
    try {
      const next = await updateBrowserBridgePolicy({
        allowed_sites: status.allowed_sites.filter((x) => x !== dom),
      });
      setStatus(next);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to remove site.");
    }
  };

  const onAddBlocked = async () => {
    const dom = blockDraft.trim().toLowerCase();
    if (!dom) return;
    setBlockDraft("");
    try {
      const next = await updateBrowserBridgePolicy({
        blocked_sites: [...status.blocked_sites, dom],
      });
      setStatus(next);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to add blocked site.");
    }
  };

  const onRemoveBlocked = async (dom: string) => {
    try {
      const next = await updateBrowserBridgePolicy({
        blocked_sites: status.blocked_sites.filter((x) => x !== dom),
      });
      setStatus(next);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to remove blocked site.");
    }
  };

  const activeSession = status.sessions[0] ?? null;
  const connSummary = status.connected
    ? `Connected (${activeSession?.browser_family ?? "browser"}${
        typeof activeSession?.latency_ms === "number" ? ` · ${activeSession.latency_ms} ms` : ""
      })`
    : status.paired
      ? "Paired: open your browser to reconnect automatically"
      : "Not paired yet";

  const onCopyPath = () => {
    void navigator.clipboard?.writeText(status.extension_dir).then(() => {
      setCopiedPath(true);
      window.setTimeout(() => setCopiedPath(false), 1800);
    });
  };

  return (
    <>
      {err && <div className="settings-err">{err}</div>}
      <p className="settings-hint set-page-note">
        Connect Chrome, Edge, Brave, Arc, or Firefox to capture live tab context, extract
        tables, and run approved browser actions with any configured model.
      </p>

      <Section title="Browser pairing">
        <Row
          label="Connection status"
          desc={
            <>
              <span>{connSummary}</span>
              <span className="set-path-row">
                <span className="set-muted">Unpacked extension folder:</span>
                <code className="set-path-pill" title="Local browser extension folder">
                  {formatDisplayPath(status.extension_dir)}
                </code>
                <button
                  type="button"
                  className="set-path-copy"
                  onClick={onCopyPath}
                  aria-label="Copy unpacked extension folder path"
                >
                  {copiedPath ? "Copied" : "Copy path"}
                </button>
              </span>
            </>
          }
        >
          <div className="set-btn-row" style={{ marginTop: 0 }}>
            <button className="set-btn primary" disabled={busy} onClick={() => void onGenerateCode()}>
              {pairCode ? "New pairing code" : "Generate pairing code"}
            </button>
            {status.paired && (
              <button className="set-btn danger" disabled={busy} onClick={() => void onRevoke()}>
                Disconnect
              </button>
            )}
          </div>
        </Row>

        {pairCode && (
          <Row
            label="One-time 6-digit code"
            desc={`Enter this code in the VersoWork Browser Side Panel (valid for ${Math.round(
              pairCode.expires_in_sec / 60,
            )} min).`}
          >
            <code style={{ fontSize: 16, fontWeight: 600, letterSpacing: "0.06em" }}>
              {pairCode.formatted}
            </code>
          </Row>
        )}
      </Section>

      <Section title="Browser permissions">
        <Row
          label="Site permissions"
          desc="Choose whether VersoWork asks before clicking or filling forms on websites."
        >
          <InlineSelect
            label="Site permissions"
            value={status.site_policy}
            onChange={(v) => void onPolicyChange(v as "ask" | "allow" | "read_only")}
            options={[
              { value: "ask", label: "Default is to ask" },
              { value: "allow", label: "Allow actions on non-blocked sites" },
              { value: "read_only", label: "Read-only (context & tables only)" },
            ]}
          />
        </Row>

        <Row
          label="Allowed sites"
          desc="Trusted domains where in-tab actions can run without an extra confirmation prompt."
          stacked
        >
          <div className="site-input-row">
            <input
              className="set-input"
              placeholder="e.g. github.com"
              aria-label="Allowed site domain"
              value={allowDraft}
              onChange={(e) => setAllowDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void onAddAllowed();
              }}
            />
            <button className="set-btn" onClick={() => void onAddAllowed()}>
              Add website
            </button>
          </div>
          {status.allowed_sites.length > 0 && (
            <div className="site-chips">
              {status.allowed_sites.map((dom) => (
                <button
                  key={dom}
                  type="button"
                  className="site-chip"
                  title={`Remove ${dom}`}
                  aria-label={`Remove allowed site ${dom}`}
                  onClick={() => void onRemoveAllowed(dom)}
                >
                  <span>{dom}</span>
                  <span className="site-chip-x" aria-hidden="true">✕</span>
                </button>
              ))}
            </div>
          )}
        </Row>

        <Row
          label="Blocked sites"
          desc="VersoWork Browser Companion cannot read or interact with these domains."
          stacked
        >
          <div className="site-input-row">
            <input
              className="set-input"
              placeholder="e.g. bank.example.com"
              aria-label="Blocked site domain"
              value={blockDraft}
              onChange={(e) => setBlockDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void onAddBlocked();
              }}
            />
            <button className="set-btn" onClick={() => void onAddBlocked()}>
              Block site
            </button>
          </div>
          {status.blocked_sites.length === 0 ? (
            <span className="set-muted" style={{ marginTop: 4, display: "inline-block" }}>
              No blocked sites configured
            </span>
          ) : (
            <div className="site-chips">
              {status.blocked_sites.map((dom) => (
                <button
                  key={dom}
                  type="button"
                  className="site-chip"
                  title={`Unblock ${dom}`}
                  aria-label={`Remove blocked site ${dom}`}
                  onClick={() => void onRemoveBlocked(dom)}
                >
                  <span>{dom}</span>
                  <span className="site-chip-x" aria-hidden="true">✕</span>
                </button>
              ))}
            </div>
          )}
        </Row>
      </Section>
    </>
  );
}
