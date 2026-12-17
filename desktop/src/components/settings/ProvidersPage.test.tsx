// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { MODEL_CHIP_CAP, MODEL_SEARCH_MIN, ProvidersPage } from "./ProvidersPage";

const OLLAMA = {
  id: "ollama", label: "Ollama", is_local: true, requires_key: false, has_key: false,
  default_model: "llama3.1", models: ["llama3.1", "llama3.2"], docs: "", is_default: false,
};
const stored: { custom_models: Record<string, string[]>; hidden_models: Record<string, string[]>; visible_models: Record<string, string[]> } = {
  custom_models: {}, hidden_models: {}, visible_models: {},
};
const saveSpy = vi.fn(async (patch: object) => ({ ...patch }));
const available: { ok: boolean; models: string[]; detail?: string } = { ok: true, models: [] };

vi.mock("../../api/client", () => ({
  providers: {
    list: vi.fn(async () => [{ ...OLLAMA }]),
    test: vi.fn(),
    setKey: vi.fn(),
    deleteKey: vi.fn(async () => ({ id: "vertex", has_key: false })),
    availableModels: vi.fn(async () => ({ id: "ollama", ...available })),
    startOAuth: vi.fn(),
    pollOAuth: vi.fn(),
    completeOAuth: vi.fn(),
    importLocalOAuth: vi.fn(),
    disconnectOAuth: vi.fn(),
  },
  settings: { get: vi.fn(async () => ({ ...stored })), save: (p: object) => saveSpy(p) },
}));

vi.mock("../../platform", () => ({
  openExternal: vi.fn(async () => true),
}));

const noop = () => {};
const active = { provider: "ollama", model: "llama3.1" };

describe("ProvidersPage — custom models", () => {
  beforeEach(() => {
    saveSpy.mockClear();
    stored.custom_models = {};
    stored.hidden_models = {};
    stored.visible_models = {};
    available.ok = true;
    available.models = [];
  });

  it("shows the built-in catalog chips", async () => {
    render(<ProvidersPage active={active} onPick={noop} />);
    expect(await screen.findByRole("button", { name: "llama3.1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "llama3.2" })).toBeInTheDocument();
  });

  it("shows a loading spinner until the providers resolve, then hides it", async () => {
    render(<ProvidersPage active={active} onPick={noop} />);
    expect(screen.getByText(/Loading providers/i)).toBeInTheDocument();
    await screen.findByRole("button", { name: "llama3.1" });
    expect(screen.queryByText(/Loading providers/i)).not.toBeInTheDocument();
  });

  it("adding a model persists it under custom_models", async () => {
    render(<ProvidersPage active={active} onPick={noop} />);
    const input = await screen.findByLabelText("Add a custom model to Ollama");
    fireEvent.change(input, { target: { value: "qwen2.5:14b" } });
    fireEvent.click(screen.getByRole("button", { name: "Add model to Ollama" }));
    await waitFor(() =>
      expect(saveSpy).toHaveBeenCalledWith(
        expect.objectContaining({ custom_models: { ollama: ["qwen2.5:14b"] } }),
      ));
    // It appears as a chip (custom-first), immediately usable.
    expect(await screen.findByRole("button", { name: "qwen2.5:14b" })).toBeInTheDocument();
  });

  it("removing a built-in model hides it (not deleted from the shipped catalog)", async () => {
    render(<ProvidersPage active={active} onPick={noop} />);
    await screen.findByRole("button", { name: "llama3.1" });
    fireEvent.click(screen.getByRole("button", { name: "Remove llama3.2 from Ollama" }));
    await waitFor(() =>
      expect(saveSpy).toHaveBeenCalledWith(
        expect.objectContaining({ hidden_models: { ollama: ["llama3.2"] } }),
      ));
  });

  it("removing a custom model deletes it from custom_models", async () => {
    stored.custom_models = { ollama: ["my-model"] };
    render(<ProvidersPage active={active} onPick={noop} />);
    fireEvent.click(await screen.findByRole("button", { name: "Remove my-model from Ollama" }));
    await waitFor(() =>
      expect(saveSpy).toHaveBeenCalledWith(
        expect.objectContaining({ custom_models: { ollama: [] } }),
      ));
  });

  it("does not add a blank model name", async () => {
    render(<ProvidersPage active={active} onPick={noop} />);
    const addBtn = await screen.findByRole("button", { name: "Add model to Ollama" });
    expect(addBtn).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Add a custom model to Ollama"), { target: { value: "   " } });
    expect(addBtn).toBeDisabled();
  });

  it("Load models merges the provider's live catalog into custom_models", async () => {
    available.models = ["llama3.1", "brand-new-model"]; // one existing, one new
    render(<ProvidersPage active={active} onPick={noop} />);
    fireEvent.click(await screen.findByRole("button", { name: /Load models/i }));
    await waitFor(() =>
      expect(saveSpy).toHaveBeenCalledWith(
        expect.objectContaining({ custom_models: { ollama: ["brand-new-model"] } }),
      ));
    // Only the genuinely new id is added; the existing built-in isn't duplicated.
    expect(await screen.findByRole("button", { name: "brand-new-model" })).toBeInTheDocument();
  });
});

// Key-OPTIONAL providers (Vertex AI): usable without a key via cloud auth (ADC),
// with the key box repurposed as an optional short-lived-token override.
describe("ProvidersPage — key-optional providers", () => {
  const VERTEX = {
    id: "vertex", label: "Vertex AI", is_local: false, requires_key: false,
    key_optional: true, key_hint: "Uses Google Cloud ADC; pasting a token overrides it.",
    has_key: false, default_model: "google/gemini-3.5-flash",
    models: ["google/gemini-3.5-flash"], docs: "", is_default: false,
  };

  beforeEach(async () => {
    stored.custom_models = {};
    stored.hidden_models = {};
    stored.visible_models = {};
    const { providers } = await import("../../api/client");
    vi.mocked(providers.list).mockResolvedValue([{ ...VERTEX }]);
    vi.mocked(providers.deleteKey).mockClear();
  });

  it("renders the optional token box, setup hint, and cloud-auth badge", async () => {
    render(<ProvidersPage active={active} onPick={noop} />);
    expect(
      await screen.findByLabelText("Vertex AI access token (optional)"),
    ).toBeInTheDocument();
    expect(screen.getByText(/Uses Google Cloud ADC/)).toBeInTheDocument();
    expect(screen.getByText("cloud auth")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Clear/ })).not.toBeInTheDocument();
    // Usable without a key: Test / Load models / model picks are all enabled.
    expect(screen.getByRole("button", { name: "Test" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "google/gemini-3.5-flash" })).toBeEnabled();
  });

  it("with a stored token shows 'token set' and Clear returns to ADC", async () => {
    const { providers } = await import("../../api/client");
    vi.mocked(providers.list).mockResolvedValue([{ ...VERTEX, has_key: true }]);
    render(<ProvidersPage active={active} onPick={noop} />);
    expect(await screen.findByText("token set")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(providers.deleteKey).toHaveBeenCalledWith("vertex"));
  });
});

// Big catalogs ("Load models" can pull hundreds of ids): the chip list is capped with a
// "Show all" expander and gets a search box, so the page stays scannable without losing
// any chip feature (pick / eye / remove / add all operate on the full catalog).
describe("ProvidersPage — large catalogs (search + cap)", () => {
  const MANY = Array.from({ length: 30 }, (_, i) => `m-${String(i + 1).padStart(2, "0")}`);

  beforeEach(async () => {
    saveSpy.mockClear();
    stored.custom_models = {};
    stored.hidden_models = {};
    stored.visible_models = {};
    const { providers } = await import("../../api/client");
    vi.mocked(providers.list).mockResolvedValue([{ ...OLLAMA, models: [...MANY] }]);
  });

  it("caps the chips at MODEL_CHIP_CAP with a Show-all expander", async () => {
    const { container } = render(<ProvidersPage active={active} onPick={noop} />);
    await screen.findByRole("button", { name: "m-01" });
    expect(container.querySelectorAll(".model-chip").length).toBe(MODEL_CHIP_CAP);
    expect(screen.queryByRole("button", { name: "m-29" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: `Show all ${MANY.length} models` }));
    expect(container.querySelectorAll(".model-chip").length).toBe(MANY.length);
    expect(screen.getByRole("button", { name: "m-29" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show fewer" }));
    expect(container.querySelectorAll(".model-chip").length).toBe(MODEL_CHIP_CAP);
  });

  it("search filters the FULL catalog, past the cap", async () => {
    render(<ProvidersPage active={active} onPick={noop} />);
    const box = await screen.findByLabelText("Search Ollama models");
    fireEvent.change(box, { target: { value: "M-29" } }); // case-insensitive
    expect(screen.getByRole("button", { name: "m-29" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "m-01" })).not.toBeInTheDocument();
    expect(screen.getByText(`1 of ${MANY.length} match`)).toBeInTheDocument();
    fireEvent.change(box, { target: { value: "" } });
    expect(screen.getByRole("button", { name: "m-01" })).toBeInTheDocument();
  });

  it("says so when no model matches the search", async () => {
    render(<ProvidersPage active={active} onPick={noop} />);
    fireEvent.change(await screen.findByLabelText("Search Ollama models"), {
      target: { value: "zzz" },
    });
    expect(screen.getByText(/No models match/)).toBeInTheDocument();
  });

  it("chip actions still work from a filtered view", async () => {
    render(<ProvidersPage active={active} onPick={noop} />);
    fireEvent.change(await screen.findByLabelText("Search Ollama models"), {
      target: { value: "m-29" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Remove m-29 from Ollama" }));
    await waitFor(() =>
      expect(saveSpy).toHaveBeenCalledWith(
        expect.objectContaining({ hidden_models: { ollama: ["m-29"] } }),
      ));
  });

  it("small catalogs keep the plain chip row (no search, no expander)", async () => {
    const { providers } = await import("../../api/client");
    vi.mocked(providers.list).mockResolvedValue([{ ...OLLAMA }]); // 2 models
    render(<ProvidersPage active={active} onPick={noop} />);
    await screen.findByRole("button", { name: "llama3.1" });
    expect(OLLAMA.models.length).toBeLessThan(MODEL_SEARCH_MIN);
    expect(screen.queryByLabelText("Search Ollama models")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Show all/ })).not.toBeInTheDocument();
  });

  it("NVIDIA NIM Load models hides retired built-ins missing from live GET /models", async () => {
    const { providers } = await import("../../api/client");
    const NVIDIA = {
      id: "nvidia",
      label: "NVIDIA NIM",
      is_local: false,
      requires_key: true,
      has_key: true,
      default_model: "nvidia/nemotron-3.5-super-vl-120b-a12b",
      models: ["nvidia/nemotron-3.5-super-vl-120b-a12b", "retired/old-model"],
      docs: "",
      is_default: true,
    };
    vi.mocked(providers.list).mockResolvedValue([NVIDIA]);
    vi.mocked(providers.availableModels).mockResolvedValue({
      id: "nvidia",
      ok: true,
      models: ["nvidia/nemotron-3.5-super-vl-120b-a12b", "poolside/laguna-xs-2.1"],
    });
    const onPick = vi.fn();
    render(<ProvidersPage active={{ provider: "nvidia", model: "retired/old-model" }} onPick={onPick} />);
    fireEvent.click(await screen.findByRole("button", { name: /Load models/i }));
    await waitFor(() =>
      expect(saveSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          custom_models: { nvidia: ["poolside/laguna-xs-2.1"] },
          hidden_models: { nvidia: ["retired/old-model"] },
        }),
      ));
    expect(onPick).toHaveBeenCalledWith("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b");
    expect(screen.queryByRole("button", { name: "retired/old-model" })).not.toBeInTheDocument();
  });
});

describe("ProvidersPage — personal & team subscriptions (SKY-1182)", () => {
  const CLAUDE_SUB = {
    id: "claude-subscription",
    label: "Claude Subscription (Pro / Max / Team)",
    auth_mode: "subscription",
    subscription: {
      connected: false,
      local_import_available: true,
      local_import_source: "Claude Desktop / Claude Code Keychain",
    },
    is_local: false,
    requires_key: true,
    has_key: false,
    default_model: "claude-sonnet-4-6",
    models: ["claude-sonnet-4-6", "claude-opus-4-6"],
    docs: "https://claude.ai",
    is_default: false,
  };

  const CODEX_SUB = {
    id: "openai-codex",
    label: "ChatGPT / Codex Subscription (Plus / Pro / Team)",
    auth_mode: "subscription",
    subscription: {
      connected: true,
      email: "founder@sky-develop.net",
      plan: "ChatGPT Pro",
      source: "oauth_pkce",
      local_import_available: true,
      local_import_source: "~/.codex/auth.json",
    },
    is_local: false,
    requires_key: true,
    has_key: true,
    default_model: "gpt-5.4",
    models: ["gpt-5.4", "gpt-6-sol"],
    docs: "https://chatgpt.com",
    is_default: false,
  };

  it("renders subscription sign-in, 1-click local import, paste completion, device code, and disconnect", async () => {
    const { providers } = await import("../../api/client");
    const { openExternal } = await import("../../platform");
    vi.mocked(providers.list).mockResolvedValue([{ ...CLAUDE_SUB }, { ...CODEX_SUB }, { ...OLLAMA }]);
    vi.mocked(providers.startOAuth).mockResolvedValue({
      flow_id: "flow-1",
      provider_id: "claude-subscription",
      mode: "paste_code",
      auth_url: "https://claude.ai/oauth/authorize?client_id=test",
      instructions: "Approve in browser and paste code#state below.",
    });
    vi.mocked(providers.completeOAuth).mockResolvedValue({
      id: "claude-subscription",
      has_key: true,
      subscription: { connected: true, email: "dev@sky-develop.net", plan: "Claude Max" },
    });
    vi.mocked(providers.importLocalOAuth).mockResolvedValue({
      id: "claude-subscription",
      has_key: true,
      subscription: { connected: true, email: "dev@sky-develop.net", plan: "Claude Pro" },
    });
    vi.mocked(providers.disconnectOAuth).mockResolvedValue({
      id: "openai-codex",
      has_key: false,
      subscription: { connected: false },
    });

    render(<ProvidersPage active={active} onPick={noop} />);
    expect(await screen.findByTestId("subscriptions-section-heading")).toBeInTheDocument();
    expect(screen.getByTestId("sub-meta-openai-codex")).toHaveTextContent("founder@sky-develop.net · ChatGPT Pro");

    // 1-click local import shows detected keychain source
    const importBtn = screen.getByTestId("oauth-import-claude-subscription");
    expect(importBtn).toHaveTextContent("Import Claude Desktop / Claude Code Keychain");
    fireEvent.click(importBtn);
    await waitFor(() => expect(providers.importLocalOAuth).toHaveBeenCalledWith("claude-subscription"));

    // Sign in with browser opens system browser & exposes paste field
    fireEvent.click(screen.getByTestId("oauth-signin-claude-subscription"));
    await waitFor(() =>
      expect(openExternal).toHaveBeenCalledWith("https://claude.ai/oauth/authorize?client_id=test"),
    );
    const codeInput = await screen.findByTestId("oauth-code-input-claude-subscription");
    fireEvent.change(codeInput, { target: { value: "code99#state99" } });
    fireEvent.click(screen.getByTestId("oauth-complete-claude-subscription"));
    await waitFor(() =>
      expect(providers.completeOAuth).toHaveBeenCalledWith("claude-subscription", "code99#state99", "flow-1"),
    );

    // Disconnect connected Codex account
    fireEvent.click(screen.getByTestId("oauth-disconnect-openai-codex"));
    await waitFor(() => expect(providers.disconnectOAuth).toHaveBeenCalledWith("openai-codex"));
  });
});
