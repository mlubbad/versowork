// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";

import { api, formatApiError, isNetworkLoadError } from "./client";

describe("Tauri shell reload-safe API token hydration", () => {
  afterEach(() => {
    delete (window as unknown as { __OCD_API_TOKEN__?: string }).__OCD_API_TOKEN__;
    delete (window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
    vi.restoreAllMocks();
  });

  it("hydrates X-OCD-Token via Tauri IPC get_api_token when window.__OCD_API_TOKEN__ was cleared by reload", async () => {
    const invoke = vi.fn().mockResolvedValue("ipc_hydrated_token_64hex");
    (window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__ = { invoke };

    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    const out = await api.get<{ ok: boolean }>("/settings");
    expect(out.ok).toBe(true);
    expect(invoke).toHaveBeenCalledWith("get_api_token");
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const headers = (fetchSpy.mock.calls[0]?.[1]?.headers ?? {}) as Record<string, string>;
    expect(headers["X-OCD-Token"]).toBe("ipc_hydrated_token_64hex");
    expect((window as unknown as { __OCD_API_TOKEN__?: string }).__OCD_API_TOKEN__).toBe(
      "ipc_hydrated_token_64hex",
    );
  });

  it("translates WebKit TypeError: Load failed into human-clear reconnection copy", () => {
    const err = new TypeError("Load failed");
    expect(isNetworkLoadError(err)).toBe(true);
    const formatted = formatApiError(err);
    expect(formatted).not.toContain("TypeError");
    expect(formatted).toContain("reconnecting");
  });
});
