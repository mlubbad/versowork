// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import * as client from "../../api/client";
import { ChromePage } from "./ChromePage";

const baseStatus: client.BrowserBridgeStatus = {
  paired: false,
  connected: false,
  sessions: [],
  paired_client: null,
  paired_browser: null,
  paired_at: null,
  pairing_active: false,
  pairing_expires_in_sec: 0,
  site_policy: "ask",
  allowed_sites: ["github.com"],
  blocked_sites: ["1password.com"],
  inbox_count: 0,
  extension_dir: "/tmp/versowork/browser-extension",
};

beforeEach(() => {
  vi.restoreAllMocks();
});

describe("ChromePage (SKY-1151)", () => {
  it("loads bridge status, generates a 6-digit pairing code, and updates site policy", async () => {
    vi.spyOn(client, "getBrowserBridgeStatus").mockResolvedValue(baseStatus);
    const pairSpy = vi.spyOn(client, "initBrowserBridgePairing").mockResolvedValue({
      code: "482910",
      formatted: "482-910",
      expires_in_sec: 300,
    });
    const policySpy = vi.spyOn(client, "updateBrowserBridgePolicy").mockImplementation(async (patch) => ({
      ...baseStatus,
      site_policy: patch.site_policy ?? baseStatus.site_policy,
      allowed_sites: patch.allowed_sites ?? baseStatus.allowed_sites,
      blocked_sites: patch.blocked_sites ?? baseStatus.blocked_sites,
    }));

    render(<ChromePage />);
    await waitFor(() => expect(screen.getByText(/github\.com/)).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Generate pairing code" }));
    expect(await screen.findByText("482-910")).toBeInTheDocument();
    expect(pairSpy).toHaveBeenCalledTimes(1);

    fireEvent.change(screen.getByLabelText("Allowed site domain"), {
      target: { value: "docs.python.org" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add website" }));
    await waitFor(() =>
      expect(policySpy).toHaveBeenCalledWith({
        allowed_sites: ["github.com", "docs.python.org"],
      }),
    );
  });

  it("masks personal home username in the unpacked extension path with ~/", async () => {
    vi.spyOn(client, "getBrowserBridgeStatus").mockResolvedValue({
      ...baseStatus,
      extension_dir: "/Users/alice/Library/Application Support/dev.versowork.app/browser-extension",
    });
    render(<ChromePage />);
    expect(
      await screen.findByText("~/Library/Application Support/dev.versowork.app/browser-extension"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\/Users\/alice\//)).toBeNull();
  });
});
