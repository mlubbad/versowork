// Desktop app → General (P1-9): LIVE controls for the desktop shell — the OS-global
// summon hotkey, close-to-tray, launch at login, and auto-update. In a plain browser
// the switches render disabled with a note (there is no shell to obey them); the
// Computer-use section stays locked like the other not-in-this-build pages.

import { useEffect, useState } from "react";

import {
  type ComputerUseStatus,
  emergencyStopComputerUse,
  getComputerUseStatus,
  installComputerUseDriver,
  requestComputerUsePermissions,
  updateComputerUsePolicy,
} from "../../api/client";
import {
  checkForUpdate,
  getAppVersion,
  installUpdate,
  isLaunchAtLogin,
  isTauri,
  setLaunchAtLogin,
  type UpdateCheck,
} from "../../platform";
import { type DesktopPrefs, loadDesktopPrefs, saveDesktopPrefs } from "../../state/desktopPrefs";
import { IS_MAC } from "../../state/shortcuts";
import { LockedButton, Row, Section, Toggle } from "./controls";

const DEFAULT_CU: ComputerUseStatus = {
  enabled: false,
  require_approval: true,
  denied_apps: ["1Password", "Bitwarden", "Keychain Access", "Credential Manager"],
  platform: IS_MAC ? "darwin-arm64" : "windows-x86_64",
  driver_installed: false,
  driver_source: "missing",
  driver_path: null,
  driver_version: null,
  pinned_release_version: "0.73.7",
  pinned_asset: null,
  pinned_sha256: null,
  accessibility: "unknown",
  screen_recording: "unknown",
  permission_detail: "",
};

export function DesktopGeneralPage() {
  const desktop = isTauri();
  const [prefs, setPrefs] = useState<DesktopPrefs>(loadDesktopPrefs);
  // Launch-at-login reads the OS autostart entry itself; null = unknown/unavailable.
  const [login, setLogin] = useState<boolean | null>(null);
  const [version, setVersion] = useState<string | null>(null);
  const [update, setUpdate] = useState<UpdateCheck | null>(null); // null = not checked
  const [busy, setBusy] = useState(false);
  const [cu, setCu] = useState<ComputerUseStatus>(DEFAULT_CU);
  const [cuBusy, setCuBusy] = useState(false);
  const [cuErr, setCuErr] = useState<string | null>(null);
  const [deniedDraft, setDeniedDraft] = useState("");

  useEffect(() => {
    void isLaunchAtLogin().then(setLogin);
    void getAppVersion().then(setVersion);
    if (desktop) {
      void getComputerUseStatus()
        .then(setCu)
        .catch(() => {});
    }
  }, [desktop]);

  const toggleCuEnabled = async (on: boolean) => {
    setCuErr(null);
    try {
      const next = await updateComputerUsePolicy({ enabled: on });
      setCu((prev) => ({ ...prev, ...next }));
    } catch (e) {
      setCuErr(e instanceof Error ? e.message : "Failed to update Computer Use.");
    }
  };

  const toggleCuApproval = async (on: boolean) => {
    setCuErr(null);
    try {
      const next = await updateComputerUsePolicy({ require_approval: on });
      setCu((prev) => ({ ...prev, ...next }));
    } catch (e) {
      setCuErr(e instanceof Error ? e.message : "Failed to update approval policy.");
    }
  };

  const onInstallDriver = async () => {
    setCuBusy(true);
    setCuErr(null);
    try {
      const res = await installComputerUseDriver();
      setCu(res.status);
    } catch (e) {
      setCuErr(e instanceof Error ? e.message : "Driver installation failed.");
    } finally {
      setCuBusy(false);
    }
  };

  const onGrantPerms = async () => {
    setCuBusy(true);
    setCuErr(null);
    try {
      const res = await requestComputerUsePermissions();
      setCu((prev) => ({ ...prev, ...res.status }));
      const refreshed = await getComputerUseStatus();
      setCu(refreshed);
    } catch (e) {
      setCuErr(e instanceof Error ? e.message : "Permission check failed.");
    } finally {
      setCuBusy(false);
    }
  };

  const onEmergencyStop = async () => {
    setCuBusy(true);
    setCuErr(null);
    try {
      const res = await emergencyStopComputerUse();
      setCu((prev) => ({ ...prev, ...res.status }));
    } catch (e) {
      setCuErr(e instanceof Error ? e.message : "Emergency stop failed.");
    } finally {
      setCuBusy(false);
    }
  };

  const onAddDeniedApp = async () => {
    const app = deniedDraft.trim();
    if (!app) return;
    setDeniedDraft("");
    try {
      const next = await updateComputerUsePolicy({
        denied_apps: [...cu.denied_apps, app],
      });
      setCu((prev) => ({ ...prev, ...next }));
    } catch (e) {
      setCuErr(e instanceof Error ? e.message : "Failed to update denied apps.");
    }
  };

  const onRemoveDeniedApp = async (app: string) => {
    try {
      const next = await updateComputerUsePolicy({
        denied_apps: cu.denied_apps.filter((x) => x !== app),
      });
      setCu((prev) => ({ ...prev, ...next }));
    } catch (e) {
      setCuErr(e instanceof Error ? e.message : "Failed to remove app.");
    }
  };

  // Persisting fires the desktop-prefs change event; App applies the hotkey / tells
  // the shell about close-to-tray (single source of truth in state/desktopPrefs).
  const setPref = (patch: Partial<DesktopPrefs>) =>
    setPrefs((p) => {
      const next = { ...p, ...patch };
      saveDesktopPrefs(next);
      return next;
    });

  const toggleLogin = async (on: boolean) => {
    if (await setLaunchAtLogin(on)) setLogin(on);
  };

  const onCheck = async () => {
    setBusy(true);
    try {
      setUpdate(await checkForUpdate());
    } finally {
      setBusy(false);
    }
  };

  // A failed install keeps `update` (and platform.ts keeps the downloaded-update
  // handle), so the "Restart & install" button stays for a direct retry instead of
  // demoting the user back to "Check for updates" with a misleading message.
  const [installErr, setInstallErr] = useState<string | null>(null);
  const onInstall = async () => {
    setBusy(true);
    setInstallErr(null);
    if (!(await installUpdate())) {
      setInstallErr("Install failed — check your connection and try again, or download the release from GitHub.");
    }
    setBusy(false);
  };

  const updateDesc =
    update === null
      ? `${version ? `Version ${version} — u` : "U"}pdates install from the project's signed GitHub release feed.`
      : update.status === "current"
        ? "You're on the latest version."
        : update.status === "unavailable"
          ? "Auto-update isn't available in this run (web or dev build)."
          : update.status === "error"
            ? `Update check failed: ${update.message}`
            : update.notes
              ? `v${update.version} — ${update.notes}`
              : `v${update.version} is ready to install.`;

  return (
    <>
      {!desktop && (
        <p className="settings-hint set-page-note">
          These switches control the desktop shell — open the desktop app to change them.
        </p>
      )}
      <Section title="App">
        <Row
          label="Quickly open VersoWork from anywhere"
          desc={
            <>
              <kbd className="set-kbd">{IS_MAC ? "⌘⇧Space" : "Ctrl+Shift+Space"}</kbd> summons the app
              and starts a new chat.
            </>
          }
        >
          <Toggle
            label="Quickly open VersoWork from anywhere"
            on={prefs.summonHotkey}
            disabled={!desktop}
            onChange={(v) => setPref({ summonHotkey: v })}
          />
        </Row>
        <Row label="System tray" desc="Closing the window keeps VersoWork running in the system tray.">
          <Toggle
            label="System tray"
            on={prefs.closeToTray}
            disabled={!desktop}
            onChange={(v) => setPref({ closeToTray: v })}
          />
        </Row>
        <Row label="Launch at login" desc="Start VersoWork automatically when you sign in to this computer.">
          <Toggle
            label="Launch at login"
            on={login === true}
            disabled={!desktop || login === null}
            onChange={(v) => void toggleLogin(v)}
          />
        </Row>
        <Row
          label="Keep computer awake"
          desc="Prevent your computer from idle-sleeping while VersoWork is open so scheduled tasks can run."
          locked
        >
          <Toggle label="Keep computer awake" on={false} disabled />
        </Row>
      </Section>
      <Section title="Updates">
        <Row label="App updates" desc={updateDesc}>
          {update?.status === "available" ? (
            <button className="set-btn" disabled={busy} onClick={() => void onInstall()}>
              {busy ? "Installing…" : `Restart & install v${update.version}`}
            </button>
          ) : (
            <button
              className="set-btn"
              disabled={!desktop || busy}
              title={!desktop ? "Open the desktop app to update" : undefined}
              onClick={() => void onCheck()}
            >
              {busy ? "Checking…" : "Check for updates"}
            </button>
          )}
        </Row>
        {installErr && <p className="settings-err">{installErr}</p>}
      </Section>
      <Section title="Computer use">
        {cuErr && <p className="settings-err">{cuErr}</p>}
        <Row
          label="Enable computer use"
          badge="macOS & Windows"
          desc="Operate desktop apps via native Accessibility Trees (AXUIElement / Windows UIA) in the background without stealing your cursor."
        >
          <Toggle
            label="Enable computer use"
            on={cu.enabled}
            disabled={!desktop}
            onChange={(v) => void toggleCuEnabled(v)}
          />
        </Row>
        <Row
          label="Background driver"
          desc={
            cu.driver_installed
              ? `Installed (v${cu.driver_version ?? cu.pinned_release_version} · ${cu.driver_source})`
              : `On-demand SHA-256 verified MIT driver (v${cu.pinned_release_version} for ${cu.platform}).`
          }
        >
          <div className="set-btn-row">
            {!cu.driver_installed && (
              <button
                className="set-btn primary"
                disabled={!desktop || cuBusy}
                onClick={() => void onInstallDriver()}
              >
                {cuBusy ? "Installing…" : "Install driver"}
              </button>
            )}
            {cu.enabled && (
              <button
                className="set-btn danger"
                disabled={!desktop || cuBusy}
                onClick={() => void onEmergencyStop()}
              >
                Emergency stop
              </button>
            )}
          </div>
        </Row>
        <Row
          label="Require approval before actions"
          desc="Prompt for interactive confirmation before clicking, typing, or opening apps."
        >
          <Toggle
            label="Require approval before actions"
            on={cu.require_approval}
            disabled={!desktop}
            onChange={(v) => void toggleCuApproval(v)}
          />
        </Row>
        <Row
          label="Denied apps"
          desc="Any request to inspect or control these apps is automatically rejected."
          stacked={desktop}
        >
          {!desktop ? (
            <LockedButton>Add app</LockedButton>
          ) : (
            <>
              <div className="set-btn-row" style={{ marginTop: 6 }}>
                <input
                  className="set-input"
                  placeholder="e.g. Terminal"
                  aria-label="Denied app name"
                  value={deniedDraft}
                  onChange={(e) => setDeniedDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") void onAddDeniedApp();
                  }}
                />
                <button className="set-btn" onClick={() => void onAddDeniedApp()}>
                  Add app
                </button>
              </div>
              {cu.denied_apps.length > 0 && (
                <div className="filter-chips" style={{ marginTop: 8 }}>
                  {cu.denied_apps.map((app) => (
                    <button
                      key={app}
                      type="button"
                      className="filter-chip"
                      aria-label={`Remove denied app ${app}`}
                      onClick={() => void onRemoveDeniedApp(app)}
                    >
                      {app} ✕
                    </button>
                  ))}
                </div>
              )}
            </>
          )}
        </Row>
        <Row label="Accessibility">
          {cu.accessibility === "granted" ? (
            <span className="set-muted">Granted</span>
          ) : desktop && cu.driver_installed ? (
            <button className="set-btn" disabled={cuBusy} onClick={() => void onGrantPerms()}>
              Check / Grant
            </button>
          ) : (
            <span className="set-muted">{desktop ? cu.accessibility : "Open desktop app"}</span>
          )}
        </Row>
        <Row label="Screen recording">
          {cu.screen_recording === "granted" ? (
            <span className="set-muted">Granted</span>
          ) : desktop && cu.driver_installed ? (
            <button className="set-btn" disabled={cuBusy} onClick={() => void onGrantPerms()}>
              Check / Grant
            </button>
          ) : (
            <span className="set-muted">{desktop ? cu.screen_recording : "Open desktop app"}</span>
          )}
        </Row>
      </Section>
    </>
  );
}
