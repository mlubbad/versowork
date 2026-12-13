// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { SettingsModal } from "../SettingsModal";
import type { ConnectorControls, PluginControls, SkillControls } from "./types";

const skills: SkillControls = {
  list: [{ name: "x", imported: true }],
  busy: false,
  allowRemote: true,
  importFile: vi.fn(async () => null),
  importZip: vi.fn(async () => null),
  importFromRepo: vi.fn(async () => null),
  onRemove: vi.fn(),
};
const conn: ConnectorControls = {
  servers: [],
  enabled: [],
  err: null,
  onAdd: vi.fn(),
  onInstall: vi.fn(),
  onAddOAuth: vi.fn(),
  onAuthorize: vi.fn(),
  onRemove: vi.fn(),
  onToggle: vi.fn(),
  onRetry: vi.fn(),
  retrying: null,
  onToolToggle: vi.fn(),
  updates: {},
  updating: null,
  onCheckUpdate: vi.fn(),
  onUpdate: vi.fn(),
  updateNeeds: null,
};
const plug: PluginControls = {
  installed: [],
  market: [],
  sources: [],
  allowRemote: true,
  enabled: [],
  err: null,
  busy: null,
  onToggle: vi.fn(),
  onInstall: vi.fn(),
  onUninstall: vi.fn(),
  onAddSource: vi.fn(async () => null),
  onRemoveSource: vi.fn(),
};

function renderShell(page: React.ComponentProps<typeof SettingsModal>["page"], onPage = vi.fn()) {
  render(
    <SettingsModal
      page={page}
      onPage={onPage}
      onClose={vi.fn()}
      active={{ provider: "p", model: "m" }}
      onPick={vi.fn()}
      skills={skills}
      conn={conn}
      plug={plug}
      theme={{ pref: "system", set: vi.fn() }}
    />,
  );
  return { onPage };
}

describe("SettingsModal shell", () => {
  it("renders the three nav groups and routes clicks through onPage", () => {
    const { onPage } = renderShell("skills");
    expect(screen.getByText("Settings")).toBeInTheDocument();
    expect(screen.getByText("Desktop app")).toBeInTheDocument();
    expect(screen.getByText("Customize")).toBeInTheDocument();
    // Two "General" entries: Settings + Desktop app — both present.
    expect(screen.getAllByText("General")).toHaveLength(2);
    fireEvent.click(screen.getByText("Connectors"));
    expect(onPage).toHaveBeenCalledWith("connectors");
  });

  it("dispatches the active page into the body (skills -> SkillsPage)", () => {
    renderShell("skills");
    // SkillsPage renders the skill as a /name card — proof the split page mounted.
    expect(screen.getByText("/x")).toBeInTheDocument();
  });

  it("nav search filters items by label and keywords", () => {
    renderShell("general");
    fireEvent.change(screen.getByLabelText("Search settings"), { target: { value: "mcpb" } });
    // "mcpb" is an Extensions keyword — only that item survives.
    expect(screen.getByText("Extensions")).toBeInTheDocument();
    expect(screen.queryByText("Privacy")).toBeNull();
    expect(screen.queryByText("Billing")).toBeNull();
  });

  it("unimplemented pages render faithfully but disabled (Account)", () => {
    renderShell("account");
    const logout = screen.getByRole("button", { name: "Log out" });
    expect(logout).toBeDisabled();
    expect(logout).toHaveAttribute("title", expect.stringContaining("Not available"));
  });

  it("VersoWork in Chrome page renders live pairing and site-permission controls without legacy Claude branding", () => {
    renderShell("chrome");
    expect(screen.getAllByText("VersoWork in Chrome").length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText("Claude in Chrome")).toBeNull();
    expect(screen.getByText("VersoWork Code")).toBeInTheDocument();
    expect(screen.getByLabelText("Site permissions")).toBeEnabled();
    expect(screen.getByRole("button", { name: "Generate pairing code" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Add website" })).toBeEnabled();
  });

  // Every reference-faithful inert page mounts and its signature control is
  // actually disabled — the "faithful but locked" contract, page by page.
  it.each([
    ["privacy", () => screen.getByLabelText("Location metadata")],
    ["billing", () => screen.getByRole("button", { name: "Update" })],
    ["usage", () => screen.getByRole("button", { name: "Buy usage credits" })],
    ["claude-code", () => screen.getByLabelText("Branch prefix")],
    ["cowork", () => screen.getByLabelText("Dispatch")],
    ["desktop-general", () => screen.getByRole("button", { name: "Add app" })],
  ] as const)("locked page %s renders with its controls disabled", (page, control) => {
    renderShell(page);
    expect(control()).toBeDisabled();
  });
});
