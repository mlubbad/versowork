import { useEffect, useMemo, useRef, useState } from "react";

import type { WorkspaceInfo } from "../api/client";
import type { PatchProposalFile } from "../api/events";
import { MonacoCodeEditor, MonacoDiffSurface } from "../editor/MonacoSurface";
import type { EditorSelectionRange } from "../editor/monacoRuntime";
import type { TreeNode } from "../state/codeTree";
import {
  type AttachedCodeContext,
  CONTEXT_BUDGET_WARN_CHARS,
  previewFileWithAcceptedHunks,
  type useCodeWorkspace,
} from "../state/useCodeWorkspace";
import {
  CompareSolutionsView,
  type CoworkBridgeProps,
  ParallelAgentsInboxView,
  WorktreeGitDrawer,
} from "./CodePhase2Views";
import { BtwSideChatDrawer, CodeWorkbenchDock } from "./CodeWorkbenchDock";
import { Icon } from "./Icon";

export type CodeWorkspaceController = ReturnType<typeof useCodeWorkspace>;

function repoBaseName(root: string): string {
  const norm = root.replace(/\\/g, "/").replace(/\/+$/, "");
  return norm.split("/").pop() || root;
}

function renderBidiFilename(name: string) {
  const dot = name.lastIndexOf(".");
  if (dot > 0 && dot < name.length - 1) {
    return (
      <span className="vw-tree-name" dir="ltr">
        <bdi>{name.slice(0, dot)}</bdi>
        <bdi>{name.slice(dot)}</bdi>
      </span>
    );
  }
  return (
    <span className="vw-tree-name">
      <bdi>{name}</bdi>
    </span>
  );
}

export function CodeWorkspace({
  ctrl,
  workspace,
  dark,
  modelLabel,
  providerLabel = "",
  hasExternalSplit = false,
  cowork,
  onDispatchPrompt,
}: {
  ctrl: CodeWorkspaceController;
  workspace: { id: string; root: string } | null;
  dark: boolean;
  modelLabel: string;
  providerLabel?: string;
  hasExternalSplit?: boolean;
  cowork?: CoworkBridgeProps;
  onDispatchPrompt?: (prompt: string) => void;
}) {
  const [repoInput, setRepoInput] = useState("");
  const [treeFilter, setTreeFilter] = useState("");
  const [explorerOpen, setExplorerOpen] = useState(true);
  const [worktreeDrawerOpen, setWorktreeDrawerOpen] = useState(false);
  const [quickSel, setQuickSel] = useState(0);
  const [commentingHunkId, setCommentingHunkId] = useState<string | null>(null);
  const [commentDraft, setCommentDraft] = useState("");
  const quickModalRef = useRef<HTMLDivElement>(null);

  // Global Cmd/Ctrl+P & Cmd/Ctrl+J inside Code workspace + layered Escape dismissal
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "p" && workspace) {
        e.preventDefault();
        setQuickSel(0);
        ctrl.setQuickOpenVisible((v) => !v);
        return;
      }
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "j" && workspace) {
        e.preventDefault();
        ctrl.setTestDrawerOpen((v) => !v);
        return;
      }
      if (e.key === "Escape") {
        // Defer to top-tier global overlays (CommandPalette / Settings / Shortcuts) first.
        if (document.querySelector(".palette-overlay, .settings-overlay")) return;
        if (ctrl.quickOpenVisible) {
          e.stopPropagation();
          e.preventDefault();
          ctrl.setQuickOpenVisible(false);
          return;
        }
        if (ctrl.btwOpen) {
          e.stopPropagation();
          e.preventDefault();
          ctrl.setBtwOpen(false);
          return;
        }
        if (worktreeDrawerOpen) {
          e.stopPropagation();
          e.preventDefault();
          setWorktreeDrawerOpen(false);
        }
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [workspace, ctrl, worktreeDrawerOpen]);

  // Dismiss Quick Open on outside mousedown without attaching onClick to non-interactive divs.
  useEffect(() => {
    if (!ctrl.quickOpenVisible) return;
    const onDocDown = (e: MouseEvent) => {
      if (quickModalRef.current && !quickModalRef.current.contains(e.target as Node)) {
        ctrl.setQuickOpenVisible(false);
      }
    };
    document.addEventListener("mousedown", onDocDown);
    return () => document.removeEventListener("mousedown", onDocDown);
  }, [ctrl]);

  const acceptedSet = useMemo(() => {
    const s = new Set<string>();
    for (const [k, on] of Object.entries(ctrl.acceptedHunks)) {
      if (on) s.add(k);
    }
    return s;
  }, [ctrl.acceptedHunks]);

  const reviewFile: PatchProposalFile | null = useMemo(() => {
    if (!ctrl.activeProposal) return null;
    return (
      ctrl.activeProposal.files.find((f) => f.path === ctrl.reviewFilePath) ??
      ctrl.activeProposal.files[0] ??
      null
    );
  }, [ctrl.activeProposal, ctrl.reviewFilePath]);

  const previewModifiedText = useMemo(() => {
    if (!reviewFile) return "";
    return previewFileWithAcceptedHunks(reviewFile, acceptedSet);
  }, [reviewFile, acceptedSet]);

  const selectedHunkCount = useMemo(() => {
    if (!ctrl.activeProposal) return 0;
    let n = 0;
    for (const f of ctrl.activeProposal.files) {
      for (const h of f.hunks) {
        if (ctrl.acceptedHunks[h.id] && !h.stale) n += 1;
      }
    }
    return n;
  }, [ctrl.activeProposal, ctrl.acceptedHunks]);

  const caps = ctrl.modelCaps;

  return (
    <section className="vw-code-shell" aria-label="Code workspace">
      {/* Top workspace instrument strip */}
      <header className="vw-code-topbar">
        <div className="vw-code-topbar-left">
          {workspace ? (
            <>
              <div
                className="vw-repo-pill"
                title={ctrl.activeWorktree?.parent_root ?? workspace.root}
              >
                <Icon name="folder" size={14} />
                <span className="vw-repo-name">
                  {repoBaseName(ctrl.activeWorktree?.parent_root ?? workspace.root)}
                </span>
                <button
                  type="button"
                  className="vw-subtle-btn"
                  title="Detach repository"
                  aria-label="Detach repository"
                  onClick={ctrl.detachCurrentWorkspace}
                >
                  <Icon name="x" size={12} />
                </button>
              </div>
              <button
                type="button"
                className={`vw-bar-btn ${explorerOpen ? "active" : ""}`}
                title={explorerOpen ? "Hide file explorer" : "Show file explorer"}
                aria-label="Toggle file explorer"
                aria-pressed={explorerOpen}
                onClick={() => setExplorerOpen((v) => !v)}
              >
                <Icon name="panel" size={13} />
                <span>Files</span>
              </button>
              <button
                type="button"
                className={`vw-bar-btn ${worktreeDrawerOpen || ctrl.activeWorktree ? "active" : ""}`}
                onClick={() => setWorktreeDrawerOpen((v) => !v)}
                data-testid="toggle-worktree-drawer-btn"
              >
                <Icon name="branch" size={13} />
                <span>
                  {ctrl.activeWorktree ? (
                    <bdi className="vw-bidi-ltr">{ctrl.activeWorktree.branch}</bdi>
                  ) : (
                    "Worktrees"
                  )}
                </span>
                {ctrl.worktrees.length > 0 && (
                  <span className="vw-count-tag">{ctrl.worktrees.length}</span>
                )}
              </button>
              <button
                type="button"
                className="vw-bar-btn"
                onClick={() => ctrl.setQuickOpenVisible(true)}
                aria-label="Quick open file"
              >
                <Icon name="search" size={14} />
                <span>Search</span>
                <kbd className="vw-kbd">⌘P</kbd>
              </button>
              <div className="vw-seg" role="tablist" aria-label="Workspace mode">
                <button
                  type="button"
                  role="tab"
                  aria-selected={ctrl.centerMode === "editor"}
                  className={`vw-seg-btn ${ctrl.centerMode === "editor" ? "active" : ""}`}
                  onClick={() => ctrl.setCenterMode("editor")}
                >
                  Editor
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={ctrl.centerMode === "review"}
                  className={`vw-seg-btn ${ctrl.centerMode === "review" ? "active" : ""}`}
                  onClick={() => ctrl.setCenterMode("review")}
                >
                  Review
                  {ctrl.pendingProposalsCount > 0 && (
                    <span className="vw-count-tag" data-testid="pending-proposals-count">
                      {ctrl.pendingProposalsCount}
                    </span>
                  )}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={ctrl.centerMode === "compare"}
                  className={`vw-seg-btn ${ctrl.centerMode === "compare" ? "active" : ""}`}
                  onClick={() => ctrl.setCenterMode("compare")}
                  data-testid="tab-compare-btn"
                >
                  Compare
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={ctrl.centerMode === "agents"}
                  className={`vw-seg-btn ${ctrl.centerMode === "agents" ? "active" : ""}`}
                  onClick={() => ctrl.setCenterMode("agents")}
                  data-testid="tab-agents-btn"
                >
                  Agents
                  {(ctrl.externalRuns.some((r) => r.status === "running") ||
                    (cowork?.tasks ?? []).some((t) => t.status === "running")) && (
                    <span className="vw-status-dot running" aria-hidden="true" />
                  )}
                </button>
              </div>
              <button
                type="button"
                className={`vw-bar-btn ${ctrl.testDrawerOpen ? "active" : ""}`}
                onClick={() => ctrl.setTestDrawerOpen((v) => !v)}
                data-testid="toggle-workbench-btn"
              >
                <Icon name="code" size={14} />
                <span>Workbench</span>
                <kbd className="vw-kbd">⌘J</kbd>
                {(ctrl.testRun?.status === "running" ||
                  ctrl.workbenchProcesses.some((p) => p.status === "running")) && (
                  <span className="vw-status-dot running" aria-hidden="true" />
                )}
              </button>
              {ctrl.trustAudit && ctrl.trustAudit.status !== "clean" && (
                <button
                  type="button"
                  className="vw-bar-btn danger"
                  onClick={() => {
                    ctrl.setWorkbenchTab("memory");
                    ctrl.setTestDrawerOpen(true);
                  }}
                  data-testid="topbar-trust-alert-btn"
                >
                  <Icon name="shield" size={13} />
                  <span>Shield ({ctrl.trustAudit.findings.length})</span>
                </button>
              )}
              <button
                type="button"
                className={`vw-bar-btn ${ctrl.btwOpen ? "active" : ""}`}
                onClick={() => ctrl.setBtwOpen((v) => !v)}
                data-testid="toggle-btw-btn"
                title="Ephemeral read-only side question (/btw)"
              >
                <Icon name="bulb" size={13} />
                <span>/btw</span>
              </button>
            </>
          ) : (
            <span className="vw-topbar-title">Code workspace</span>
          )}
        </div>

        <div className="vw-code-topbar-right">
          <div
            className={`vw-live-pill phase-${ctrl.liveStatus.phase}`}
            data-testid="code-live-status"
            title={`${modelLabel}${providerLabel ? ` (${providerLabel})` : ""} · Tools: ${caps.tool_calls ? "on" : "off"} · Review: ${caps.edit_review ? "on" : "off"}`}
          >
            <span className="vw-status-dot" aria-hidden="true" />
            <span>{ctrl.liveStatus.label}</span>
          </div>
        </div>
      </header>

      {ctrl.notice && (
        <div className={`vw-notice kind-${ctrl.notice.kind}`} role="status">
          <span>{ctrl.notice.text}</span>
          <button
            type="button"
            className="vw-subtle-btn"
            aria-label="Dismiss notice"
            onClick={() => ctrl.setNotice(null)}
          >
            <Icon name="x" size={12} />
          </button>
        </div>
      )}

      {workspace && worktreeDrawerOpen && (
        <WorktreeGitDrawer
          ctrl={ctrl}
          onClose={() => setWorktreeDrawerOpen(false)}
          onDispatchPrompt={onDispatchPrompt}
        />
      )}

      {workspace && ctrl.btwOpen && <BtwSideChatDrawer ctrl={ctrl} />}

      {!workspace ? (
        <div className="vw-open-stage">
          <div className="vw-open-col">
            <header className="vw-open-header">
              <div className="cw-title-row">
                <span className="hero-mark cw-mark" aria-hidden="true" />
                <h1 className="vw-open-hero">Open a local repository</h1>
              </div>
              <p className="vw-open-copy">
                Inspect files in Monaco, attach exact line ranges with <kbd className="vw-kbd">⌘L</kbd>,
                review proposed changes per hunk, compare solutions across isolated worktrees, and run
                scoped tests before anything writes to disk
              </p>
            </header>

            <div className="vw-open-card">
              <form
                className="vw-open-form"
                onSubmit={(e) => {
                  e.preventDefault();
                  void ctrl.openRepositoryPath(repoInput);
                }}
              >
                <input
                  type="text"
                  className="vw-input"
                  aria-label="Repository folder path"
                  placeholder="/path/to/repository or https://github.com/owner/repo"
                  value={repoInput}
                  onChange={(e) => setRepoInput(e.target.value)}
                />
                <button type="submit" className="vw-primary-btn" disabled={!repoInput.trim()}>
                  Open folder
                </button>
              </form>

              {ctrl.recents.length > 0 && (
                <div className="vw-recents">
                  <div className="vw-section-label">Recent workspaces</div>
                  <div className="vw-recent-list">
                    {ctrl.recents.slice(0, 6).map((ws: WorkspaceInfo) => (
                      <button
                        key={ws.id}
                        type="button"
                        className="vw-recent-row"
                        onClick={() => void ctrl.openRepositoryPath(ws.root)}
                      >
                        <Icon name="folder" size={14} />
                        <span className="vw-recent-name">{repoBaseName(ws.root)}</span>
                        <span className="vw-recent-path">{ws.root}</span>
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      ) : (
        <div
          className={`vw-code-body ${
            hasExternalSplit && ctrl.centerMode === "editor" && ctrl.buffers.length === 0
              ? "compact-for-split"
              : ""
          }`}
        >
          {/* Left file explorer (auto-hidden in full-width Compare & Agents orchestration views, or toggled via Files) */}
          {explorerOpen && (ctrl.centerMode === "editor" || ctrl.centerMode === "review") && (
            <aside className="vw-explorer" aria-label="Workspace files">
              <div className="vw-explorer-head">
                <input
                  type="text"
                  className="vw-tree-filter"
                  aria-label="Filter files"
                  placeholder="Filter files"
                  value={treeFilter}
                  onChange={(e) => setTreeFilter(e.target.value)}
                />
                <button
                  type="button"
                  className="vw-subtle-btn"
                  title="Refresh files"
                  aria-label="Refresh files"
                  onClick={() => void ctrl.refreshWorkspace()}
                >
                  <Icon name="retry" size={13} />
                </button>
              </div>
              <div className="vw-explorer-tree">
                {ctrl.tree.length === 0 ? (
                  <div className="vw-empty-note">No files in workspace</div>
                ) : (
                  ctrl.tree.map((node) => (
                    <ExplorerNode
                      key={node.path}
                      node={node}
                      depth={0}
                      filter={treeFilter.trim().toLowerCase()}
                      selectedPath={ctrl.activePath}
                      onOpen={(p) => void ctrl.openFile(p)}
                    />
                  ))
                )}
              </div>
            </aside>
          )}

          {/* Center Editor / Diff Review + Bottom Test Runner (collapses empty Monaco placeholder when an Artifact split is open so Chat retains >=460px buddy reading width) */}
          {!(hasExternalSplit && ctrl.centerMode === "editor" && ctrl.buffers.length === 0 && !ctrl.testDrawerOpen) && (
          <div className="vw-stage-col">
            {ctrl.centerMode === "editor" ? (
              <div className="vw-editor-pane">
                {ctrl.buffers.length > 0 && (
                  <div className="vw-tabs-bar" role="tablist" aria-label="Open files">
                    <div className="vw-tabs-scroll">
                      {ctrl.buffers.map((b) => {
                        const dirty = b.content !== b.savedContent;
                        const active = b.path === ctrl.activePath;
                        return (
                          <div
                            key={b.path}
                            className={`vw-tab ${active ? "active" : ""}`}
                          >
                            <button
                              type="button"
                              role="tab"
                              aria-selected={active}
                              className="vw-tab-trigger"
                              onClick={() => void ctrl.openFile(b.path)}
                            >
                              {b.protected && <Icon name="shield" size={12} />}
                              <span className="vw-tab-name" title={b.path}>
                                {renderBidiFilename(b.path.split("/").pop() || b.path)}
                              </span>
                              {dirty && <span className="vw-dirty-dot" aria-label="Unsaved changes" />}
                            </button>
                            <button
                              type="button"
                              className="vw-tab-close"
                              aria-label={`Close ${b.path}`}
                              onClick={() => ctrl.closeBuffer(b.path)}
                            >
                              <Icon name="x" size={11} />
                            </button>
                          </div>
                        );
                      })}
                    </div>
                    {ctrl.activeBuffer && !ctrl.activeBuffer.binary && (
                      <div className="vw-editor-actions">
                        <button
                          type="button"
                          className="vw-bar-btn"
                          onClick={() => void ctrl.attachActiveSelection()}
                          data-testid="attach-selection-btn"
                        >
                          <Icon name="code" size={13} />
                          <span>
                            Attach{" "}
                            {ctrl.activeBuffer.selection
                              ? `L${ctrl.activeBuffer.selection.startLine}-L${ctrl.activeBuffer.selection.endLine}`
                              : "file"}
                          </span>
                          <kbd className="vw-kbd">⌘L</kbd>
                        </button>
                        <button
                          type="button"
                          className="vw-bar-btn"
                          disabled={
                            ctrl.saving ||
                            ctrl.activeBuffer.content === ctrl.activeBuffer.savedContent
                          }
                          onClick={() => void ctrl.saveActiveBuffer(false)}
                          data-testid="save-buffer-btn"
                        >
                          <span>{ctrl.saving ? "Saving" : "Save"}</span>
                          <kbd className="vw-kbd">⌘S</kbd>
                        </button>
                      </div>
                    )}
                  </div>
                )}

                {ctrl.activeBuffer ? (
                  <>
                    <div className="vw-breadcrumb">
                      <span className="vw-mono">{ctrl.activeBuffer.path}</span>
                      {ctrl.activeBuffer.protected && (
                        <span className="vw-tag warn">Protected file</span>
                      )}
                      {ctrl.activeBuffer.truncated && <span className="vw-tag warn">Truncated</span>}
                    </div>

                    {ctrl.activeBuffer.staleConflict && (
                      <div className="vw-conflict-bar" role="alert">
                        <span>{ctrl.activeBuffer.staleConflict.message}</span>
                        <div className="vw-conflict-actions">
                          <button
                            type="button"
                            className="vw-bar-btn"
                            onClick={() => void ctrl.reloadBufferFromDisk(ctrl.activeBuffer!.path)}
                          >
                            Reload disk copy
                          </button>
                          <button
                            type="button"
                            className="vw-primary-btn"
                            onClick={() => void ctrl.saveActiveBuffer(true)}
                          >
                            Overwrite disk
                          </button>
                        </div>
                      </div>
                    )}

                    {ctrl.activeBuffer.binary ? (
                      <div className="vw-empty-stage">
                        Binary file ({ctrl.activeBuffer.size.toLocaleString()} bytes)
                      </div>
                    ) : (
                      <div className="vw-monaco-wrap">
                        <MonacoCodeEditor
                          workspaceId={workspace.id}
                          path={ctrl.activeBuffer.path}
                          value={ctrl.activeBuffer.content}
                          dark={dark}
                          revealLine={ctrl.activeBuffer.revealLine}
                          onChange={(next) =>
                            ctrl.updateBufferContent(ctrl.activeBuffer!.path, next)
                          }
                          onSelectionChange={(range: EditorSelectionRange) =>
                            ctrl.updateBufferSelection(ctrl.activeBuffer!.path, range)
                          }
                          onSaveShortcut={() => void ctrl.saveActiveBuffer(false)}
                          onAttachSelectionShortcut={() => void ctrl.attachActiveSelection()}
                          onQuickOpenShortcut={() => ctrl.setQuickOpenVisible(true)}
                        />
                      </div>
                    )}
                  </>
                ) : (
                  <div className="vw-empty-stage">
                    <p>Select a file from the explorer or press <kbd className="vw-kbd">⌘P</kbd> to search</p>
                  </div>
                )}
              </div>
            ) : ctrl.centerMode === "review" ? (
              /* Multi-file & Per-Hunk Patch Review Center */
              <div className="vw-review-pane" data-testid="patch-review-center">
                {!ctrl.activeProposal ? (
                  <div className="vw-empty-stage">
                    <p>No staged patch proposals yet. Ask the agent to propose an edit.</p>
                  </div>
                ) : (
                  <>
                    <div className="vw-review-head">
                      <div className="vw-review-meta">
                        {ctrl.proposals.length > 1 && (
                          <select
                            aria-label="Select patch proposal"
                            className="vw-select"
                            value={ctrl.activeProposal.id}
                            onChange={(e) => ctrl.setActiveProposalId(e.target.value)}
                          >
                            {ctrl.proposals.map((p) => (
                              <option key={p.id} value={p.id}>
                                {p.summary || p.id} ({p.status})
                              </option>
                            ))}
                          </select>
                        )}
                        <span className="vw-review-title">
                          {ctrl.activeProposal.summary || `Proposal ${ctrl.activeProposal.id}`}
                        </span>
                        <span className={`vw-tag status-${ctrl.activeProposal.status}`}>
                          {ctrl.activeProposal.status}
                        </span>
                        {ctrl.activeProposal.has_stale && (
                          <span className="vw-tag warn" data-testid="proposal-stale-badge">
                            Stale hunks protected
                          </span>
                        )}
                      </div>

                      <div className="vw-review-controls">
                        <button
                          type="button"
                          className="vw-bar-btn"
                          onClick={() => ctrl.setInlineDiff((v) => !v)}
                        >
                          {ctrl.inlineDiff ? "Side-by-side" : "Inline diff"}
                        </button>
                        <button
                          type="button"
                          className="vw-bar-btn"
                          onClick={() => void ctrl.refreshProposalStaleness(ctrl.activeProposal!.id)}
                        >
                          <Icon name="retry" size={13} />
                          <span>Refresh</span>
                        </button>
                        {ctrl.activeProposal.status === "pending" && (
                          <>
                            <button
                              type="button"
                              className="vw-bar-btn"
                              onClick={() =>
                                void ctrl.startTestRun({ forProposal: ctrl.activeProposal! })
                              }
                              data-testid="verify-worktree-btn"
                            >
                              Verify in worktree
                            </button>
                            {(ctrl.activeProposal.comments?.length ?? 0) > 0 && (
                              <button
                                type="button"
                                className="vw-bar-btn"
                                onClick={() => {
                                  void ctrl
                                    .requestProposalRevisionPrompt(ctrl.activeProposal!.id)
                                    .then((prompt) => {
                                      if (prompt && onDispatchPrompt) {
                                        onDispatchPrompt(prompt);
                                      }
                                    });
                                }}
                                data-testid="request-revision-btn"
                              >
                                Request Revision ({ctrl.activeProposal.comments?.length ?? 0})
                              </button>
                            )}
                            <button
                              type="button"
                              className="vw-bar-btn"
                              onClick={() => void ctrl.declineActiveProposal()}
                            >
                              Decline
                            </button>
                            <button
                              type="button"
                              className="vw-primary-btn"
                              disabled={ctrl.applying || selectedHunkCount === 0}
                              onClick={() => void ctrl.applyActiveProposal()}
                              data-testid="apply-hunks-btn"
                            >
                              {ctrl.applying
                                ? "Applying"
                                : `Apply ${selectedHunkCount} hunk${selectedHunkCount === 1 ? "" : "s"}`}
                            </button>
                          </>
                        )}
                        {ctrl.activeProposal.checkpoint_id && (
                          <button
                            type="button"
                            className="vw-bar-btn"
                            onClick={() =>
                              void ctrl.rewindProposalCheckpoint(
                                ctrl.activeProposal!.checkpoint_id!,
                              )
                            }
                            data-testid="rewind-patch-btn"
                          >
                            <Icon name="retry" size={13} />
                            <span>Rewind patch</span>
                          </button>
                        )}
                      </div>
                    </div>

                    <div className="vw-review-files">
                      {ctrl.activeProposal.files.map((f) => {
                        const active = reviewFile?.path === f.path;
                        const acceptedInFile = f.hunks.filter(
                          (h) => ctrl.acceptedHunks[h.id] && !h.stale,
                        ).length;
                        return (
                          <button
                            key={f.file_id}
                            type="button"
                            className={`vw-review-file-chip ${active ? "active" : ""}`}
                            onClick={() => ctrl.setReviewFilePath(f.path)}
                          >
                            <span className={`vw-op-tag op-${f.op}`}>{f.op}</span>
                            <span className="vw-mono">
                              {f.new_path ? `${f.path} -> ${f.new_path}` : f.path}
                            </span>
                            <span className="vw-muted-num">
                              {acceptedInFile}/{f.hunks.length}
                            </span>
                            {f.stale && <span className="vw-tag warn">Stale</span>}
                          </button>
                        );
                      })}
                    </div>

                    {reviewFile && (
                      <div className="vw-review-split">
                        <div className="vw-diff-box">
                          <MonacoDiffSurface
                            path={reviewFile.new_path || reviewFile.path}
                            original={reviewFile.base_content}
                            modified={previewModifiedText}
                            inline={ctrl.inlineDiff}
                            dark={dark}
                          />
                        </div>

                        <div className="vw-hunk-list" aria-label="Hunk decisions">
                          <div className="vw-hunk-list-head">
                            <span>Hunks in {reviewFile.path}</span>
                            {ctrl.activeProposal.status === "pending" && (
                              <div className="vw-hunk-bulk">
                                <button
                                  type="button"
                                  className="vw-subtle-btn"
                                  onClick={() => ctrl.setFileHunksDecision(reviewFile, true)}
                                >
                                  All
                                </button>
                                <button
                                  type="button"
                                  className="vw-subtle-btn"
                                  onClick={() => ctrl.setFileHunksDecision(reviewFile, false)}
                                >
                                  None
                                </button>
                              </div>
                            )}
                          </div>
                          {reviewFile.stale && reviewFile.stale_reason && (
                            <div className="vw-stale-note">{reviewFile.stale_reason}</div>
                          )}
                          {reviewFile.hunks.map((h) => {
                            const checked = Boolean(ctrl.acceptedHunks[h.id]) && !h.stale;
                            const hunkComments = (ctrl.activeProposal?.comments ?? []).filter(
                              (c) => c.file_path === reviewFile.path && c.hunk_id === h.id,
                            );
                            const isCommenting = commentingHunkId === h.id;
                            return (
                              <div
                                key={h.id}
                                className={`vw-hunk-card ${checked ? "accepted" : "skipped"} ${h.stale ? "stale" : ""}`}
                              >
                                <div className="vw-hunk-head-row">
                                  <label className="vw-hunk-row">
                                    <input
                                      type="checkbox"
                                      checked={checked}
                                      disabled={
                                        Boolean(h.stale) || ctrl.activeProposal?.status !== "pending"
                                      }
                                      onChange={() => ctrl.toggleHunkDecision(h.id)}
                                    />
                                    <span className="vw-mono">{h.header}</span>
                                    {h.stale && <span className="vw-tag warn">Stale</span>}
                                  </label>
                                  <button
                                    type="button"
                                    className="vw-subtle-btn"
                                    onClick={() => {
                                      setCommentingHunkId(isCommenting ? null : h.id);
                                      setCommentDraft("");
                                    }}
                                    data-testid={`comment-toggle-${h.id}`}
                                  >
                                    + Comment{hunkComments.length > 0 ? ` (${hunkComments.length})` : ""}
                                  </button>
                                </div>
                                <pre className="vw-hunk-preview">{h.diff_text}</pre>

                                {hunkComments.length > 0 && (
                                  <div className="vw-hunk-comments">
                                    {hunkComments.map((c) => (
                                      <div key={c.id} className="vw-hunk-comment-item" data-testid="anchored-hunk-comment">
                                        <span>{c.body}</span>
                                        <button
                                          type="button"
                                          className="vw-subtle-btn"
                                          aria-label="Delete review comment"
                                          onClick={() =>
                                            void ctrl.deleteHunkComment(ctrl.activeProposal!.id, c.id)
                                          }
                                        >
                                          <Icon name="x" size={11} />
                                        </button>
                                      </div>
                                    ))}
                                  </div>
                                )}

                                {isCommenting && ctrl.activeProposal && (
                                  <form
                                    className="vw-hunk-comment-form"
                                    onSubmit={(e) => {
                                      e.preventDefault();
                                      if (!commentDraft.trim()) return;
                                      void ctrl
                                        .addHunkComment(
                                          ctrl.activeProposal!.id,
                                          reviewFile.path,
                                          h.id,
                                          commentDraft,
                                          h.new_start,
                                        )
                                        .then((res) => {
                                          if (res) {
                                            setCommentDraft("");
                                            setCommentingHunkId(null);
                                          }
                                        });
                                    }}
                                  >
                                    <input
                                      type="text"
                                      className="vw-input compact"
                                      aria-label={`Review comment on ${h.header}`}
                                      placeholder="Explain what the agent should revise in this hunk…"
                                      value={commentDraft}
                                      onChange={(e) => setCommentDraft(e.target.value)}
                                    />
                                    <button
                                      type="submit"
                                      className="vw-primary-btn compact"
                                      disabled={!commentDraft.trim()}
                                      data-testid={`save-comment-${h.id}`}
                                    >
                                      Add
                                    </button>
                                  </form>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      </div>
                    )}
                  </>
                )}
              </div>
            ) : ctrl.centerMode === "compare" ? (
              <CompareSolutionsView
                ctrl={ctrl}
                defaultProvider={providerLabel}
                defaultModel={modelLabel}
              />
            ) : (
              <ParallelAgentsInboxView ctrl={ctrl} cowork={cowork} />
            )}

            {/* Unified Collapsible Bottom Workbench Dock (Terminal, Dev & Preview, Tests, Shield & Memory — Cmd+J) */}
            {ctrl.testDrawerOpen && <CodeWorkbenchDock ctrl={ctrl} />}
          </div>
          )}
        </div>
      )}

      {/* Quick Open / Content Search Modal (Cmd+P) */}
      {ctrl.quickOpenVisible && workspace && (
        <div className="vw-quick-backdrop" role="presentation">
          <div
            ref={quickModalRef}
            className="vw-quick-modal"
            role="dialog"
            aria-modal="true"
            aria-label="Search workspace files"
          >
            <div className="vw-quick-input-row">
              <Icon name="search" size={15} />
              <input
                type="text"
                autoFocus
                role="combobox"
                aria-label="Search file name or text"
                aria-expanded={ctrl.searchMatches.length > 0}
                aria-controls="vw-quick-listbox"
                className="vw-quick-input"
                placeholder="Search file name or text"
                value={ctrl.searchQuery}
                onChange={(e) => {
                  ctrl.setSearchQuery(e.target.value);
                  setQuickSel(0);
                }}
                onKeyDown={(e) => {
                  const total = ctrl.searchMatches.length;
                  if (e.key === "ArrowDown" && total > 0) {
                    e.preventDefault();
                    setQuickSel((s) => Math.min(s + 1, total - 1));
                  } else if (e.key === "ArrowUp" && total > 0) {
                    e.preventDefault();
                    setQuickSel((s) => Math.max(s - 1, 0));
                  } else if (e.key === "Escape") {
                    e.preventDefault();
                    ctrl.setQuickOpenVisible(false);
                  } else if (e.key === "Enter" && total > 0) {
                    e.preventDefault();
                    const idx = Math.min(quickSel, total - 1);
                    const m = ctrl.searchMatches[idx];
                    if (m) {
                      void ctrl.openFile(m.path, m.line);
                      ctrl.setQuickOpenVisible(false);
                    }
                  }
                }}
              />
              <kbd className="vw-kbd">Esc</kbd>
            </div>
            <div className="vw-quick-results" id="vw-quick-listbox" role="listbox" aria-label="Matching files">
              {ctrl.searchMatches.map((m, idx) => {
                const isSel = idx === Math.min(quickSel, Math.max(0, ctrl.searchMatches.length - 1));
                return (
                  <button
                    key={`${m.path}:${m.line}:${idx}`}
                    type="button"
                    role="option"
                    aria-selected={isSel}
                    className={`vw-quick-row ${isSel ? "active" : ""}`}
                    onMouseEnter={() => setQuickSel(idx)}
                    onClick={() => {
                      void ctrl.openFile(m.path, m.line);
                      ctrl.setQuickOpenVisible(false);
                    }}
                  >
                    <span className="vw-mono">{m.path}</span>
                    {m.match_type === "content" && (
                      <span className="vw-quick-preview">
                        L{m.line}: {m.preview}
                      </span>
                    )}
                  </button>
                );
              })}
              {ctrl.searchMatches.length === 0 && (
                <div className="vw-empty-note">No matching files</div>
              )}
            </div>
          </div>
        </div>
      )}
    </section>
  );
}

function ExplorerNode({
  node,
  depth,
  filter,
  selectedPath,
  onOpen,
}: {
  node: TreeNode;
  depth: number;
  filter: string;
  selectedPath: string | null;
  onOpen: (path: string) => void;
}) {
  const [open, setOpen] = useState(depth < 1);

  const matchesSubtree = useMemo(() => {
    if (!filter) return true;
    const stack: TreeNode[] = [node];
    while (stack.length) {
      const cur = stack.pop()!;
      if (cur.path.toLowerCase().includes(filter)) return true;
      for (const c of cur.children) stack.push(c);
    }
    return false;
  }, [node, filter]);

  if (!matchesSubtree) return null;
  const pad = { paddingInlineStart: 8 + depth * 12 };

  if (node.type === "dir") {
    const expanded = filter ? true : open;
    return (
      <>
        <button
          type="button"
          className="vw-tree-row dir"
          style={pad}
          onClick={() => setOpen((o) => !o)}
        >
          <Icon name={expanded ? "chev-down" : "chev-right"} size={12} />
          <span className="vw-tree-name">{node.name}</span>
        </button>
        {expanded &&
          node.children.map((c) => (
            <ExplorerNode
              key={c.path}
              node={c}
              depth={depth + 1}
              filter={filter}
              selectedPath={selectedPath}
              onOpen={onOpen}
            />
          ))}
      </>
    );
  }

  const isProtected = /(^|\/)\.env(\.|$)|\.pem$|(^|\/)id_/.test(node.path);
  return (
    <button
      type="button"
      className={`vw-tree-row file ${selectedPath === node.path ? "active" : ""}`}
      style={pad}
      onClick={() => onOpen(node.path)}
    >
      <Icon name={isProtected ? "shield" : "file"} size={13} />
      {renderBidiFilename(node.name)}
    </button>
  );
}

// Visible attached-context rail placed above the Composer in Code view so the developer
// sees the exact file, line bounds, and snippet that will be sent to the model provider.
export function CodeContextRail({
  items,
  totalChars,
  onRemove,
  onClear,
}: {
  items: AttachedCodeContext[];
  totalChars: number;
  onRemove: (id: string) => void;
  onClear: () => void;
}) {
  const [expandedId, setExpandedId] = useState<string | null>(null);
  if (!items.length) return null;

  const overBudget = totalChars > CONTEXT_BUDGET_WARN_CHARS;
  const expanded = items.find((i) => i.id === expandedId) ?? null;

  return (
    <div className="vw-ctx-rail" data-testid="attached-context-rail">
      <div className="vw-ctx-chips">
        <span className="vw-ctx-label">Context sent to model:</span>
        {items.map((item) => (
          <div key={item.id} className="vw-ctx-chip">
            <button
              type="button"
              className="vw-ctx-chip-main"
              onClick={() => setExpandedId((cur) => (cur === item.id ? null : item.id))}
              title="Inspect exact lines attached"
            >
              <Icon name="code" size={12} />
              <span className="vw-mono">
                {item.path}:L{item.start_line}-L{item.end_line}
              </span>
            </button>
            <button
              type="button"
              className="vw-subtle-btn"
              aria-label={`Remove ${item.path}`}
              onClick={() => onRemove(item.id)}
            >
              <Icon name="x" size={11} />
            </button>
          </div>
        ))}
        {items.length > 1 && (
          <button type="button" className="vw-subtle-btn" onClick={onClear}>
            Clear all
          </button>
        )}
      </div>

      {overBudget && (
        <div className="vw-ctx-budget-warn" role="status">
          Large selection ({Math.round(totalChars / 1000)}k chars) may approach model context
          limits. Your draft is preserved; consider narrowing line ranges before sending.
        </div>
      )}

      {expanded && (
        <pre className="vw-ctx-preview">
          <code>{expanded.snippet}</code>
        </pre>
      )}
    </div>
  );
}
