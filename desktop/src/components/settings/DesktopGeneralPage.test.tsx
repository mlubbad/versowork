// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DesktopGeneralPage } from "./DesktopGeneralPage";

function withTauri(global: object) {
  (window as unknown as { __TAURI__?: object }).__TAURI__ = global;
}

beforeEach(() => localStorage.clear());
afterEach(() => {
  delete (window as unknown as { __TAURI__?: object }).__TAURI__;
});

describe("DesktopGeneralPage (web)", () => {
  it("renders the shell switches disabled with a pointer to the desktop app", () => {
    render(<DesktopGeneralPage />);
    expect(screen.getByText(/open the desktop app to change them/i)).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "System tray" })).toBeDisabled();
    expect(screen.getByRole("switch", { name: "Launch at login" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Check for updates" })).toBeDisabled();
  });
});

describe("DesktopGeneralPage (desktop shell)", () => {
  it("System tray toggle persists the pref and fires the change event", async () => {
    withTauri({});
    const seen = vi.fn();
    window.addEventListener("ocd:desktop-prefs", seen);
    render(<DesktopGeneralPage />);
    const tray = screen.getByRole("switch", { name: "System tray" });
    expect(tray).toBeEnabled();
    expect(tray).toHaveAttribute("aria-checked", "true"); // default ON
    fireEvent.click(tray);
    expect(tray).toHaveAttribute("aria-checked", "false");
    expect(JSON.parse(localStorage.getItem("ocd.desktopPrefs")!)).toMatchObject({ closeToTray: false });
    expect(seen).toHaveBeenCalled();
    window.removeEventListener("ocd:desktop-prefs", seen);
  });

  it("Launch at login reads the OS entry and enables it on toggle", async () => {
    const enable = vi.fn(async () => {});
    withTauri({ autostart: { enable, disable: vi.fn(), isEnabled: async () => false } });
    render(<DesktopGeneralPage />);
    const login = screen.getByRole("switch", { name: "Launch at login" });
    await waitFor(() => expect(login).toBeEnabled());
    fireEvent.click(login);
    await waitFor(() => expect(login).toHaveAttribute("aria-checked", "true"));
    expect(enable).toHaveBeenCalled();
  });

  it("Check for updates flips to an install button when one is available", async () => {
    withTauri({
      app: { getVersion: async () => "0.1.0" },
      updater: {
        check: async () => ({ version: "0.2.0", body: "bug fixes", downloadAndInstall: vi.fn() }),
      },
    });
    render(<DesktopGeneralPage />);
    fireEvent.click(screen.getByRole("button", { name: "Check for updates" }));
    expect(await screen.findByRole("button", { name: "Restart & install v0.2.0" })).toBeInTheDocument();
    expect(screen.getByText(/bug fixes/)).toBeInTheDocument();
  });

  it("Check for updates reports being current", async () => {
    withTauri({ updater: { check: async () => null } });
    render(<DesktopGeneralPage />);
    fireEvent.click(screen.getByRole("button", { name: "Check for updates" }));
    expect(await screen.findByText(/latest version/i)).toBeInTheDocument();
  });

  it("Computer use section toggles enablement, installs driver, and adds denied apps (SKY-1152)", async () => {
    const client = await import("../../api/client");
    vi.spyOn(client, "getComputerUseStatus").mockResolvedValue({
      enabled: false,
      require_approval: true,
      denied_apps: ["1Password"],
      platform: "windows-x86_64",
      driver_installed: false,
      driver_source: "missing",
      driver_path: null,
      driver_version: null,
      pinned_release_version: "0.73.7",
      pinned_asset: "cua-driver-rs-0.73.7-windows-x86_64-binary.zip",
      pinned_sha256: "6c631eabe1504c613d16567a2df245c441a7f37f11ca7818416e5085f9b2d8c3",
      accessibility: "driver_missing",
      screen_recording: "driver_missing",
      permission_detail: "",
    });
    const policySpy = vi.spyOn(client, "updateComputerUsePolicy").mockImplementation(async (patch) => ({
      enabled: patch.enabled ?? true,
      require_approval: patch.require_approval ?? true,
      denied_apps: patch.denied_apps ?? ["1Password"],
      platform: "windows-x86_64",
      driver_installed: true,
      driver_source: "managed",
      driver_path: "C:\\cua-driver.exe",
      driver_version: "0.73.7",
      pinned_release_version: "0.73.7",
      pinned_asset: null,
      pinned_sha256: null,
      accessibility: "granted",
      screen_recording: "granted",
      permission_detail: "",
    }));
    const installSpy = vi.spyOn(client, "installComputerUseDriver").mockResolvedValue({
      ok: true,
      status: {
        enabled: true,
        require_approval: true,
        denied_apps: ["1Password"],
        platform: "windows-x86_64",
        driver_installed: true,
        driver_source: "managed",
        driver_path: "C:\\cua-driver.exe",
        driver_version: "0.73.7",
        pinned_release_version: "0.73.7",
        pinned_asset: null,
        pinned_sha256: null,
        accessibility: "granted",
        screen_recording: "granted",
        permission_detail: "",
      },
    });

    withTauri({});
    render(<DesktopGeneralPage />);
    const installBtn = await screen.findByRole("button", { name: "Install driver" });
    fireEvent.click(installBtn);
    await waitFor(() => expect(installSpy).toHaveBeenCalledTimes(1));

    const cuToggle = screen.getByRole("switch", { name: "Enable computer use" });
    fireEvent.click(cuToggle);
    await waitFor(() => expect(policySpy).toHaveBeenCalled());

    fireEvent.change(screen.getByLabelText("Denied app name"), { target: { value: "Bitwarden" } });
    fireEvent.click(screen.getByRole("button", { name: "Add app" }));
    await waitFor(() =>
      expect(policySpy).toHaveBeenCalledWith({ denied_apps: ["1Password", "Bitwarden"] }),
    );
    vi.restoreAllMocks();
  });
});
