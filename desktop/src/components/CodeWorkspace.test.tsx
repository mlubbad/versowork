// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { PatchProposal } from "../api/events";
import {
  canonicalWorkspaceUriString,
  monacoLanguageForPath,
} from "../editor/monacoRuntime";
import { offlineCodingCapabilities } from "../state/modelMeta";
import { applyEvent, initialState, startTurn } from "../state/transcript";
import {
  CONTEXT_BUDGET_WARN_CHARS,
  formatPromptWithAttachedContext,
  previewFileWithAcceptedHunks,
} from "../state/useCodeWorkspace";
import { CodeContextRail, CodeWorkspace, type CodeWorkspaceController } from "./CodeWorkspace";

export function makeMockController(overrides: Partial<CodeWorkspaceController> = {}): CodeWorkspaceController {
  return {
    recents: [],
    flatPaths: ["src/calc.py"],
    tree: [
      {
        name: "src",
        path: "src",
        type: "dir",
        children: [{ name: "calc.py", path: "src/calc.py", type: "file", children: [] }],
      },
      { name: ".env", path: ".env", type: "file", children: [] },
    ],
    buffers: [
      {
        path: "src/calc.py",
        content: "def add(a, b):\n  return a + b\n\ndef mul(a, b):\n  return a * b\n",
        savedContent: "def add(a, b):\n  return a + b\n\ndef mul(a, b):\n  return a * b\n",
        sha256: "abcdef1234567890",
        binary: false,
        protected: false,
        truncated: false,
        size: 62,
        selection: { startLine: 1, endLine: 2, selectedText: "def add(a, b):\n  return a + b" },
        revealLine: null,
        staleConflict: null,
      },
    ],
    activeBuffer: {
      path: "src/calc.py",
      content: "def add(a, b):\n  return a + b\n\ndef mul(a, b):\n  return a * b\n",
      savedContent: "def add(a, b):\n  return a + b\n\ndef mul(a, b):\n  return a * b\n",
      sha256: "abcdef1234567890",
      binary: false,
      protected: false,
      truncated: false,
      size: 62,
      selection: { startLine: 1, endLine: 2, selectedText: "def add(a, b):\n  return a + b" },
      revealLine: null,
      staleConflict: null,
    },
    activePath: "src/calc.py",
    openRepositoryPath: vi.fn().mockResolvedValue(true),
    detachCurrentWorkspace: vi.fn(),
    refreshWorkspace: vi.fn().mockResolvedValue(undefined),
    openFile: vi.fn().mockResolvedValue(undefined),
    closeBuffer: vi.fn(),
    reloadBufferFromDisk: vi.fn().mockResolvedValue(undefined),
    updateBufferContent: vi.fn(),
    updateBufferSelection: vi.fn(),
    saveActiveBuffer: vi.fn().mockResolvedValue(undefined),
    saving: false,
    attachedContexts: [],
    totalAttachedChars: 0,
    attachActiveSelection: vi.fn().mockResolvedValue(undefined),
    attachOutputAsContext: vi.fn(),
    attachFileByMention: vi.fn().mockResolvedValue(true),
    removeAttachedContext: vi.fn(),
    clearAttachedContext: vi.fn(),
    quickOpenVisible: false,
    setQuickOpenVisible: vi.fn(),
    searchQuery: "",
    setSearchQuery: vi.fn(),
    searchMatches: [],
    proposals: [],
    pendingProposalsCount: 0,
    activeProposal: null,
    setActiveProposalId: vi.fn(),
    reviewFilePath: null,
    setReviewFilePath: vi.fn(),
    acceptedHunks: {},
    toggleHunkDecision: vi.fn(),
    setFileHunksDecision: vi.fn(),
    refreshProposalStaleness: vi.fn().mockResolvedValue(undefined),
    applyActiveProposal: vi.fn().mockResolvedValue(undefined),
    applying: false,
    declineActiveProposal: vi.fn().mockResolvedValue(undefined),
    rewindProposalCheckpoint: vi.fn().mockResolvedValue(undefined),
    addHunkComment: vi.fn().mockResolvedValue(null),
    deleteHunkComment: vi.fn().mockResolvedValue(null),
    requestProposalRevisionPrompt: vi.fn().mockResolvedValue("<patch_review_feedback />"),
    centerMode: "editor",
    setCenterMode: vi.fn(),
    inlineDiff: false,
    setInlineDiff: vi.fn(),
    testDrawerOpen: false,
    setTestDrawerOpen: vi.fn(),
    workbenchTab: "tests",
    setWorkbenchTab: vi.fn(),
    workbenchProcesses: [],
    devServerPresets: [],
    activePreviewUrl: "",
    setActivePreviewUrl: vi.fn(),
    runWorkbenchCommand: vi.fn().mockResolvedValue(null),
    stopWorkbenchProcess: vi.fn().mockResolvedValue(null),
    trustAudit: null,
    refreshTrustAudit: vi.fn().mockResolvedValue(null),
    initOrSaveMemory: vi.fn().mockResolvedValue(null),
    generateHandoff: vi.fn().mockResolvedValue(null),
    handoffMarkdown: "",
    prStatus: null,
    refreshPrStatus: vi.fn().mockResolvedValue(null),
    btwOpen: false,
    setBtwOpen: vi.fn(),
    btwBusy: false,
    btwTurns: [],
    askBtwSideQuestion: vi.fn(),
    testCommand: "",
    setTestCommand: vi.fn(),
    testRun: null,
    startTestRun: vi.fn().mockResolvedValue(undefined),
    cancelActiveTestRun: vi.fn().mockResolvedValue(undefined),
    baseWorkspace: null,
    worktrees: [],
    activeWorktree: null,
    worktreePreflights: {},
    createIsolatedWorktree: vi.fn().mockResolvedValue(null),
    switchToWorktree: vi.fn().mockResolvedValue(undefined),
    returnToBaseWorkspace: vi.fn().mockResolvedValue(undefined),
    runWorktreePreflight: vi.fn().mockResolvedValue(null),
    commitSessionWorktree: vi.fn().mockResolvedValue(null),
    integrateSessionWorktree: vi.fn().mockResolvedValue(null),
    removeSessionWorktree: vi.fn().mockResolvedValue(true),
    externalHarnesses: [
      {
        id: "claude",
        label: "Claude Code CLI",
        binary: "claude",
        available: true,
        resolved_path: "/usr/local/bin/claude",
        description: "Claude Code CLI",
      },
    ],
    externalRuns: [],
    startExternalCli: vi.fn().mockResolvedValue(null),
    cancelExternalCli: vi.fn().mockResolvedValue(undefined),
    arenas: [],
    activeArena: null,
    setActiveArenaId: vi.fn(),
    startCompareArena: vi.fn().mockResolvedValue(null),
    adoptArenaSolution: vi.fn().mockResolvedValue(null),
    stageIncomingProposal: vi.fn(),
    modelCaps: {
      context_window: 200_000,
      max_output: 64_000,
      vision: true,
      tools: true,
      reasoning: true,
      chat: true,
      tool_calls: true,
      edit_review: true,
      inline_completion: false,
      embeddings: false,
    },
    liveStatus: { phase: "idle", label: "Ready" },
    notice: null,
    setNotice: vi.fn(),
    ...overrides,
  };
}

afterEach(() => cleanup());

describe("VersoWork Code — Monaco URI & 5D model capabilities", () => {
  it("builds distinct canonical URIs per workspace and Unicode file path", () => {
    const u1 = canonicalWorkspaceUriString("ws_alpha", "src/محلل_النصوص.py");
    const u2 = canonicalWorkspaceUriString("ws_beta", "src/محلل_النصوص.py");
    expect(u1).not.toBe(u2);
    expect(u1.startsWith("inmemory://versowork/ws_alpha/")).toBe(true);
    expect(monacoLanguageForPath("src/محلل_النصوص.py")).toBe("python");
    expect(monacoLanguageForPath("src/math.ts")).toBe("typescript");
  });

  it("reports honest 5D capabilities without overpromising inline completion or embeddings", () => {
    const sonnet = offlineCodingCapabilities("claude-sonnet-5");
    expect(sonnet).toEqual({
      chat: true,
      tool_calls: true,
      edit_review: true,
      inline_completion: false,
      embeddings: false,
    });

    const codestral = offlineCodingCapabilities("codestral-latest");
    expect(codestral.inline_completion).toBe(true);
    expect(codestral.embeddings).toBe(false);

    const embed = offlineCodingCapabilities("text-embedding-3-small");
    expect(embed.embeddings).toBe(true);
    expect(embed.chat).toBe(false);
    expect(embed.tool_calls).toBe(false);
  });
});

describe("VersoWork Code — Editor-first UI, selection attachment & budget warning", () => {
  it("renders open-repository stage immediately at zero messages before any chat turn", () => {
    const ctrl = makeMockController();
    render(<CodeWorkspace ctrl={ctrl} workspace={null} dark={false} modelLabel="claude-sonnet-5" />);
    expect(screen.getByText("Open a local repository")).toBeInTheDocument();
    const input = screen.getByLabelText("Repository folder path");
    fireEvent.change(input, { target: { value: "/tmp/demo-repo" } });
    fireEvent.click(screen.getByText("Open folder"));
    expect(ctrl.openRepositoryPath).toHaveBeenCalledWith("/tmp/demo-repo");
  });

  it("keeps ordinary editor usable while provider is streaming and attaches visible line range", () => {
    const ctrl = makeMockController({
      liveStatus: { phase: "provider", label: "Waiting on model provider" },
    });
    render(
      <CodeWorkspace
        ctrl={ctrl}
        workspace={{ id: "ws1", root: "/tmp/py-repo" }}
        dark={true}
        modelLabel="claude-sonnet-5"
      />,
    );

    expect(screen.getByTestId("code-live-status")).toHaveTextContent("Waiting on model provider");
    const editor = screen.getByTestId("monaco-fallback-editor");
    expect(editor).not.toHaveAttribute("readonly");
    fireEvent.change(editor, { target: { value: "def add(a, b):\n  return a + b + 1\n" } });
    expect(ctrl.updateBufferContent).toHaveBeenCalledWith(
      "src/calc.py",
      "def add(a, b):\n  return a + b + 1\n",
    );

    const attachBtn = screen.getByTestId("attach-selection-btn");
    expect(attachBtn).toHaveTextContent("Attach L1-L2");
    fireEvent.click(attachBtn);
    expect(ctrl.attachActiveSelection).toHaveBeenCalledTimes(1);
  });

  it("displays exact attached lines and warns on oversized context without losing draft", () => {
    const bigSnippet = "x".repeat(CONTEXT_BUDGET_WARN_CHARS + 500);
    const items = [
      {
        id: "ws1:src/calc.py:1-20",
        workspaceId: "ws1",
        path: "src/calc.py",
        start_line: 1,
        end_line: 20,
        total_lines: 40,
        sha256: "abcdef1234567890",
        snippet: bigSnippet,
      },
    ];
    const onRemove = vi.fn();
    render(
      <CodeContextRail
        items={items}
        totalChars={bigSnippet.length}
        onRemove={onRemove}
        onClear={vi.fn()}
      />,
    );
    expect(screen.getByText("src/calc.py:L1-L20")).toBeInTheDocument();
    expect(screen.getByText(/Large selection/)).toBeInTheDocument();
    expect(formatPromptWithAttachedContext("Refactor this", items)).toContain(
      '<code_selection path="src/calc.py" lines="1-20"',
    );
  });
});

describe("VersoWork Code — Per-hunk review, stale protection, test cancel & session isolation", () => {
  const sampleProposal: PatchProposal = {
    id: "prop_1",
    workspace_id: "ws1",
    workspace_root: "/tmp/py-repo",
    turn_id: "turn_1",
    summary: "Two-hunk update",
    status: "pending",
    created_at: 1000,
    has_stale: false,
    files: [
      {
        file_id: "f1",
        op: "modify",
        path: "src/two.py",
        base_sha256: "111",
        base_content: "A = 1\nB = 2\nC = 3\nD = 4\n",
        proposed_content: "A = 10\nB = 2\nC = 3\nD = 40\n",
        hunks: [
          {
            id: "f1_h1",
            header: "@@ -1,1 +1,1 @@",
            old_start: 1,
            old_count: 1,
            new_start: 1,
            new_count: 1,
            old_lines: ["A = 1\n"],
            new_lines: ["A = 10\n"],
            diff_text: "@@ -1,1 +1,1 @@\n-A = 1\n+A = 10",
            stale: false,
          },
          {
            id: "f1_h2",
            header: "@@ -4,1 +4,1 @@",
            old_start: 4,
            old_count: 1,
            new_start: 4,
            new_count: 1,
            old_lines: ["D = 4\n"],
            new_lines: ["D = 40\n"],
            diff_text: "@@ -4,1 +4,1 @@\n-D = 4\n+D = 40",
            stale: false,
          },
        ],
      },
    ],
  };

  it("previews partial hunk selection accurately and triggers worktree test / apply / cancel", async () => {
    // Accepting ONLY hunk 2 leaves A = 1 untouched and updates D = 40
    const partial = previewFileWithAcceptedHunks(sampleProposal.files[0], new Set(["f1_h2"]));
    expect(partial).toBe("A = 1\nB = 2\nC = 3\nD = 40\n");

    const ctrl = makeMockController({
      centerMode: "review",
      proposals: [sampleProposal],
      pendingProposalsCount: 1,
      activeProposal: sampleProposal,
      reviewFilePath: "src/two.py",
      acceptedHunks: { f1_h1: false, f1_h2: true },
      testDrawerOpen: true,
      testRun: {
        run_id: "trun_1",
        workspace_id: "ws1",
        command: "pytest -q",
        mode: "worktree",
        status: "running",
        stdout: "collecting...",
        stderr: "",
        exit_code: null,
        duration_ms: 85,
      },
    });

    render(
      <CodeWorkspace
        ctrl={ctrl}
        workspace={{ id: "ws1", root: "/tmp/py-repo" }}
        dark={false}
        modelLabel="claude-sonnet-5"
      />,
    );

    expect(screen.getByTestId("apply-hunks-btn")).toHaveTextContent("Apply 1 hunk");
    expect(screen.getByTestId("diff-modified")).toHaveTextContent("A = 1");
    expect(screen.getByTestId("diff-modified")).toHaveTextContent("D = 40");

    fireEvent.click(screen.getByTestId("verify-worktree-btn"));
    expect(ctrl.startTestRun).toHaveBeenCalledWith({ forProposal: sampleProposal });

    fireEvent.click(screen.getByTestId("cancel-tests-btn"));
    await waitFor(() => expect(ctrl.cancelActiveTestRun).toHaveBeenCalledTimes(1));
  });

  it("isolates delayed patch_proposed and approval events per transcript session (no A/B bleed)", () => {
    let sessionA = startTurn(initialState(), "Edit repo A", undefined, "ws_repo_A");
    let sessionB = startTurn(initialState(), "Edit repo B", undefined, "ws_repo_B");

    // Delayed proposal and approval arrive on Session A while user is looking at Session B
    sessionA = applyEvent(sessionA, {
      type: "patch_proposed",
      proposal: { ...sampleProposal, id: "prop_A", workspace_id: "ws_repo_A" },
    });
    sessionA = applyEvent(sessionA, {
      type: "approval_required",
      turn_id: "turn_A",
      id: "call_A",
      name: "bash",
      input: '{"command":"pytest"}',
    });

    // Session B remains 100% isolated — zero leaked proposals, zero leaked approvals, own workspaceId
    const lastB = sessionB.messages[sessionB.messages.length - 1];
    expect(lastB.role).toBe("assistant");
    if (lastB.role === "assistant") {
      expect(lastB.workspaceId).toBe("ws_repo_B");
      expect(lastB.proposals).toBeUndefined();
    }
    expect(sessionB.pendingApproval).toBeNull();

    const lastA = sessionA.messages[sessionA.messages.length - 1];
    if (lastA.role === "assistant") {
      expect(lastA.workspaceId).toBe("ws_repo_A");
      expect(lastA.proposals?.[0]?.id).toBe("prop_A");
    }
    expect(sessionA.pendingApproval?.turnId).toBe("turn_A");
  });
});
