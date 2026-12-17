// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  CompareSolutionsView,
  ParallelAgentsInboxView,
  WorktreeGitDrawer,
} from "./CodePhase2Views";
import { makeMockController } from "./CodeWorkspace.test";

afterEach(() => cleanup());

describe("VersoWork Code Phase 2 — Agents Window Parity & Sovereign Views (SKY-1178)", () => {
  it("renders WorktreeGitDrawer with 4-gate preflight, BiDi branch isolation, and hook-safe commit", () => {
    const commitMock = vi.fn().mockResolvedValue({ ok: true, status: "committed" });
    const integrateMock = vi.fn().mockResolvedValue({ ok: true, mode: "merge" });
    const wt = {
      id: "wt_123456",
      parent_workspace_id: "ws_1",
      parent_root: "/tmp/demo",
      worktree_root: "/tmp/wt_123456",
      worktree_workspace_id: "ws_wt1",
      branch: "vw/arabic-fix-123456",
      base_branch: "main",
      base_commit: "abc1234",
      port: 29410,
      label: "arabic-fix",
      status: "active",
      dirty_count: 1,
      ahead_commits: 1,
      created_at: 1000,
    };

    const ctrl = makeMockController({
      worktrees: [wt],
      activeWorktree: wt,
      worktreePreflights: {
        wt_123456: {
          worktree_id: "wt_123456",
          exists: true,
          gate1_clean: false,
          dirty_files: ["src/محلل_النصوص.py"],
          gate2_vault_files: [".env.local"],
          gate3_merged: false,
          unmerged_commits: 1,
          gate4_conflict_free: true,
          conflict_files: [],
          safe_to_remove: false,
        },
      },
      commitSessionWorktree: commitMock,
      integrateSessionWorktree: integrateMock,
    });

    render(<WorktreeGitDrawer ctrl={ctrl} onClose={() => {}} />);
    expect(screen.getByTestId("worktree-preflight-gates").textContent).toContain("1 dirty");
    expect(screen.getByTestId("worktree-preflight-gates").textContent).toContain("conflict-free");

    fireEvent.change(screen.getByLabelText("Hook-safe commit message"), {
      target: { value: "feat: normalize Arabic tatweel" },
    });
    fireEvent.click(screen.getByTestId("worktree-commit-btn"));
    expect(commitMock).toHaveBeenCalledWith("wt_123456", "feat: normalize Arabic tatweel");

    fireEvent.click(screen.getByTestId("worktree-merge-btn"));
    expect(integrateMock).toHaveBeenCalledWith("wt_123456", "merge", { title: "" });
  });

  it("enforces Merit-Only Podium Rule in CompareSolutionsView (never crowning 0-edit or failing contenders)", () => {
    const adoptMock = vi.fn().mockResolvedValue(null);
    const ctrlNoWinner = makeMockController({
      activeArena: {
        id: "arena_001",
        workspace_id: "ws_1",
        goal: "Fix negative discount bug",
        test_command: "pytest",
        status: "completed",
        winner_id: null,
        verdict: "awaiting_qualified_solution",
        adopted_proposal_id: null,
        started_at: 100,
        finished_at: 102,
        contenders: [
          {
            id: "c1",
            kind: "model",
            label: "Alpha Failing Model",
            model: "alpha",
            effort: "Low",
            status: "succeeded",
            answer: "Edited file",
            error: null,
            stats: { changed_files: 1, added_lines: 2, deleted_lines: 1, total_delta_lines: 3 },
            edited_paths: ["src/calc.py"],
            test_passed: false,
            test_exit_code: 1,
            test_output: "FAILED",
            duration_ms: 210,
            merit_qualified: false,
            rank: null,
          },
          {
            id: "c2",
            kind: "external_cli",
            label: "Beta Zero-Edit CLI",
            model: "",
            effort: "Low",
            harness_id: "claude",
            status: "succeeded",
            answer: "",
            error: null,
            stats: { changed_files: 0, added_lines: 0, deleted_lines: 0, total_delta_lines: 0 },
            edited_paths: [],
            test_passed: false,
            test_exit_code: null,
            test_output: "No edits",
            duration_ms: 190,
            merit_qualified: false,
            rank: null,
          },
        ],
      },
      adoptArenaSolution: adoptMock,
    });

    const { rerender } = render(
      <CompareSolutionsView ctrl={ctrlNoWinner} defaultProvider="vllm" defaultModel="loopback-v1" />,
    );
    expect(screen.getByTestId("arena-awaiting-verdict").textContent).toContain(
      "Awaiting a verified solution",
    );
    expect(screen.queryByText("Verified #1")).toBeNull();

    // Now test verified merit leader #1
    const ctrlWithWinner = makeMockController({
      adoptArenaSolution: adoptMock,
      activeArena: {
        ...ctrlNoWinner.activeArena!,
        winner_id: "c1",
        verdict: "merit_winner_selected",
        contenders: [
          {
            ...ctrlNoWinner.activeArena!.contenders[0],
            label: "Surgical Local Model",
            test_passed: true,
            test_exit_code: 0,
            merit_qualified: true,
            rank: 1,
          },
          ctrlNoWinner.activeArena!.contenders[1],
        ],
      },
    });
    rerender(
      <CompareSolutionsView ctrl={ctrlWithWinner} defaultProvider="vllm" defaultModel="loopback-v1" />,
    );
    expect(screen.getByText("Verified #1")).toBeTruthy();
    fireEvent.click(screen.getByTestId("adopt-contender-c1"));
    expect(adoptMock).toHaveBeenCalledWith("arena_001", "c1");
  });

  it("renders ParallelAgentsInboxView 2-pane split grid and dispatches external CLI runs", () => {
    const startCliMock = vi.fn().mockResolvedValue(null);
    const ctrl = makeMockController({
      startExternalCli: startCliMock,
      proposals: [
        {
          id: "prop_1",
          workspace_id: "ws_1",
          workspace_root: "/tmp/demo",
          turn_id: "t1",
          summary: "Guard negative discount",
          status: "pending",
          has_stale: false,
          created_at: 100,
          files: [
            {
              file_id: "f1",
              op: "modify",
              path: "src/calc.py",
              protected: false,
              stale: false,
              base_sha256: "sha123",
              base_content: "a",
              proposed_content: "b",
              hunks: [],
            },
          ],
        },
      ],
      externalRuns: [
        {
          id: "ext_1",
          workspace_id: "ws_1",
          harness_id: "claude",
          harness_label: "Claude Code CLI",
          goal: "Add unit tests for Arabic parser",
          worktree_id: "wt_9",
          port: 30112,
          status: "running",
          exit_code: null,
          output: "Inspecting src/محلل_النصوص.py...",
          proposal_id: null,
          proposal: null,
          stats: { changed_files: 0, added_lines: 0, deleted_lines: 0, total_delta_lines: 0 },
          ignored_protected_files: [],
          started_at: 200,
          finished_at: null,
          duration_ms: null,
        },
      ],
    });

    render(<ParallelAgentsInboxView ctrl={ctrl} />);
    const grid = screen.getByTestId("agents-monitor-grid");
    expect(grid.className).toContain("two-col");
    expect(screen.getByText("Pane A")).toBeTruthy();
    expect(screen.getByText("Pane B")).toBeTruthy();

    // Dispatch a sandboxed External CLI task
    fireEvent.change(screen.getByLabelText("Parallel agent runner"), {
      target: { value: "cli:claude" },
    });
    fireEvent.change(screen.getByLabelText("Parallel agent goal"), {
      target: { value: "Refactor Arabic tokenizer" },
    });
    fireEvent.click(screen.getByTestId("dispatch-parallel-agent-btn"));
    expect(startCliMock).toHaveBeenCalledWith("claude", "Refactor Arabic tokenizer");
  });
});
