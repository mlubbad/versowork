// Editor-first Code workspace controller (VersoWork Code Phase 1 / SKY-1177).
//
// Coordinates the single backend workspace authority (/harness/workspaces/{wid}),
// open Monaco buffer tabs with SHA-256 optimistic concurrency, policy-checked
// selection-to-context attachments scoped strictly per sessionKey, staged per-hunk
// patch review, scoped test execution (including disposable git-worktree pre-apply
// verification and process-group Cancel), and non-destructive checkpoint rewind.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  ApiError,
  type ArenaContenderInput,
  type ArenaRun,
  type ExternalCliHarness,
  type ExternalCliRun,
  type ExtractedContextSelection,
  type ModelCodingCapabilities,
  restoreCheckpoint,
  type SessionWorktree,
  type WorkspaceInfo,
  type WorkspaceSearchMatch,
  workspaces,
  type WorkspaceTestRun,
  type WorktreePreflight,
} from "../api/client";
import type { PatchHunk, PatchProposal, PatchProposalFile } from "../api/events";
import {
  disposeCanonicalModel,
  disposeWorkspaceModels,
  type EditorSelectionRange,
} from "../editor/monacoRuntime";
import { buildTree, type TreeNode } from "./codeTree";
import { offlineCodingCapabilities } from "./modelMeta";
import type { TranscriptState } from "./transcript";

export const CONTEXT_BUDGET_WARN_CHARS = 24_000;

export interface OpenBuffer {
  path: string;
  content: string;
  savedContent: string;
  sha256: string;
  binary: boolean;
  protected: boolean;
  truncated: boolean;
  size: number;
  selection: EditorSelectionRange | null;
  revealLine: number | null;
  staleConflict: { diskSha256: string; message: string } | null;
}

export interface AttachedCodeContext extends ExtractedContextSelection {
  id: string;
  workspaceId: string;
}

// Compute live modified preview text when only a subset of hunks are accepted on a file.
export function previewFileWithAcceptedHunks(
  file: PatchProposalFile,
  acceptedHunkIds: ReadonlySet<string>,
): string {
  if (file.op === "create") {
    const anyAccepted = file.hunks.some((h) => acceptedHunkIds.has(h.id));
    return anyAccepted ? file.proposed_content : "";
  }
  if (file.op === "delete") {
    const allAccepted = file.hunks.every((h) => acceptedHunkIds.has(h.id));
    if (allAccepted) return "";
  }
  const allAccepted = file.hunks.every((h) => acceptedHunkIds.has(h.id));
  if (allAccepted) return file.proposed_content;
  const noneAccepted = file.hunks.every((h) => !acceptedHunkIds.has(h.id));
  if (noneAccepted) return file.base_content;

  // Apply only accepted hunks against base_content lines from bottom to top
  const lines = file.base_content.match(/[^\n]*\n|[^\n]+/g) ?? [];
  const chosen: PatchHunk[] = file.hunks
    .filter((h) => acceptedHunkIds.has(h.id))
    .sort((a, b) => b.old_start - a.old_start);

  for (const h of chosen) {
    const idx = Math.max(0, h.old_start - 1);
    const oldLen = h.old_lines.length;
    lines.splice(idx, oldLen, ...h.new_lines);
  }
  return lines.join("");
}

export function formatPromptWithAttachedContext(
  prompt: string,
  attachments: AttachedCodeContext[],
): string {
  if (!attachments.length) return prompt;
  const blocks = attachments.map(
    (a) =>
      `<code_selection path="${a.path}" lines="${a.start_line}-${a.end_line}" sha256="${a.sha256.slice(0, 12)}">\n` +
      `${a.snippet}\n` +
      `</code_selection>`,
  );
  return `${blocks.join("\n\n")}\n\n${prompt}`;
}

export function useCodeWorkspace({
  active,
  sessionKey,
  workspace,
  permissionMode,
  model,
  provider,
  transcript,
  busy,
  onAttachWorkspace,
  onDetachWorkspace,
}: {
  active: boolean;
  sessionKey: string;
  workspace: { id: string; root: string } | null;
  permissionMode: string;
  model: string;
  provider: string;
  transcript: TranscriptState;
  busy: boolean;
  onAttachWorkspace: (ws: WorkspaceInfo) => void;
  onDetachWorkspace: () => void;
}) {
  const wid = workspace?.id ?? null;

  const [recents, setRecents] = useState<WorkspaceInfo[]>([]);
  const [tree, setTree] = useState<TreeNode[]>([]);
  const [flatPaths, setFlatPaths] = useState<string[]>([]);
  const [buffersByWs, setBuffersByWs] = useState<Record<string, OpenBuffer[]>>({});
  const [activePathByWs, setActivePathByWs] = useState<Record<string, string | null>>({});
  const [attachedBySession, setAttachedBySession] = useState<Record<string, AttachedCodeContext[]>>({});

  const [proposals, setProposals] = useState<PatchProposal[]>([]);
  const [activeProposalId, setActiveProposalId] = useState<string | null>(null);
  const [reviewFilePath, setReviewFilePath] = useState<string | null>(null);
  const [acceptedHunks, setAcceptedHunks] = useState<Record<string, boolean>>({});
  const [centerMode, setCenterMode] = useState<"editor" | "review" | "compare" | "agents">("editor");
  const [inlineDiff, setInlineDiff] = useState(false);

  // Phase 2 (SKY-1178): Persistent Session Worktrees, External CLI Harnesses & 2-Model Arena
  const [baseWorkspaceBySession, setBaseWorkspaceBySession] = useState<
    Record<string, WorkspaceInfo | null>
  >({});
  const [worktrees, setWorktrees] = useState<SessionWorktree[]>([]);
  const [worktreePreflights, setWorktreePreflights] = useState<Record<string, WorktreePreflight>>({});
  const [externalHarnesses, setExternalHarnesses] = useState<ExternalCliHarness[]>([]);
  const [externalRuns, setExternalRuns] = useState<ExternalCliRun[]>([]);
  const [arenas, setArenas] = useState<ArenaRun[]>([]);
  const [activeArenaId, setActiveArenaId] = useState<string | null>(null);

  const [quickOpenVisible, setQuickOpenVisible] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchMatches, setSearchMatches] = useState<WorkspaceSearchMatch[]>([]);

  const [testDrawerOpen, setTestDrawerOpen] = useState(false);
  const [testCommand, setTestCommand] = useState("");
  const [testRun, setTestRun] = useState<WorkspaceTestRun | null>(null);

  const [modelCaps, setModelCaps] = useState<ModelCodingCapabilities>(() => ({
    context_window: 128_000,
    max_output: 8_192,
    vision: false,
    tools: true,
    reasoning: false,
    ...offlineCodingCapabilities(model),
  }));

  const [notice, setNotice] = useState<{ kind: "info" | "warn" | "err" | "ok"; text: string } | null>(
    null,
  );
  const [saving, setSaving] = useState(false);
  const [applying, setApplying] = useState(false);

  // Fetch recent workspaces when entering Code view
  const refreshRecents = useCallback(async () => {
    if (!active) return;
    try {
      const list = await workspaces.list();
      setRecents(list);
    } catch {
      // Ignore transient cold-boot errors
    }
  }, [active]);

  useEffect(() => {
    void refreshRecents();
  }, [refreshRecents]);

  // Fetch explicit 5-dimension model capabilities
  useEffect(() => {
    const fallback = offlineCodingCapabilities(model);
    setModelCaps((prev) => ({ ...prev, ...fallback }));
    if (!active || !model) return;
    let cancelled = false;
    void workspaces
      .modelCapabilities(model, provider)
      .then((res) => {
        if (!cancelled && res?.capabilities) {
          setModelCaps(res.capabilities);
        }
      })
      .catch(() => {
        // Keep offline heuristic fallback
      });
    return () => {
      cancelled = true;
    };
  }, [active, model, provider]);

  const baseWorkspace = baseWorkspaceBySession[sessionKey] ?? null;
  const parentWid = baseWorkspace?.id ?? wid;

  // Refresh workspace file tree, proposals, worktrees, external CLI runs & arenas
  const refreshWorkspace = useCallback(async () => {
    if (!active || !wid) {
      if (!wid) {
        setTree([]);
        setFlatPaths([]);
        setProposals([]);
        setWorktrees([]);
        setExternalRuns([]);
        setArenas([]);
      }
      return;
    }
    try {
      const [tRes, pRes] = await Promise.all([
        workspaces.tree(wid),
        workspaces.listProposals(wid),
      ]);
      setTree(buildTree(tRes.entries));
      setFlatPaths(tRes.entries.filter((e) => e.type === "file").map((e) => e.path));
      setProposals(pRes.proposals);
      if (parentWid) {
        void Promise.all([
          workspaces.listWorktrees(parentWid).catch(() => ({ worktrees: [] as SessionWorktree[] })),
          workspaces.listExternalHarnesses(parentWid).catch(() => ({ harnesses: [] as ExternalCliHarness[] })),
          workspaces.listExternalRuns(parentWid).catch(() => ({ runs: [] as ExternalCliRun[] })),
          workspaces.listArenas(parentWid).catch(() => ({ arenas: [] as ArenaRun[] })),
        ]).then(([wtRes, hRes, rRes, aRes]) => {
          setWorktrees(wtRes.worktrees);
          setExternalHarnesses(hRes.harnesses);
          setExternalRuns(rRes.runs);
          setArenas(aRes.arenas);
          setActiveArenaId((cur) => cur ?? aRes.arenas[0]?.id ?? null);
        });
      }
    } catch (e) {
      setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    }
  }, [active, wid, parentWid]);

  useEffect(() => {
    void refreshWorkspace();
  }, [refreshWorkspace]);

  // Sync live `patch_proposed` events from THIS session's transcript into proposals list
  const sessionProposals = useMemo(() => {
    const out: PatchProposal[] = [];
    for (const m of transcript.messages) {
      if (m.role === "assistant" && m.proposals) {
        for (const p of m.proposals) {
          if (!wid || p.workspace_id === wid) {
            out.push(p);
          }
        }
      }
    }
    return out;
  }, [transcript.messages, wid]);

  const seenProposalIdsRef = useRef<Set<string>>(new Set());
  useEffect(() => {
    if (!sessionProposals.length) return;
    setProposals((prev) => {
      const byId = new Map(prev.map((p) => [p.id, p]));
      for (const sp of sessionProposals) {
        if (!byId.has(sp.id)) byId.set(sp.id, sp);
      }
      return Array.from(byId.values()).sort((a, b) => b.created_at - a.created_at);
    });
    const newest = sessionProposals[sessionProposals.length - 1];
    if (newest && newest.status === "pending" && !seenProposalIdsRef.current.has(newest.id)) {
      seenProposalIdsRef.current.add(newest.id);
      setActiveProposalId(newest.id);
      setReviewFilePath(newest.files[0]?.path ?? null);
      setAcceptedHunks((prev) => {
        const next = { ...prev };
        for (const f of newest.files) {
          for (const h of f.hunks) {
            if (!(h.id in next)) next[h.id] = !h.stale;
          }
        }
        return next;
      });
      setCenterMode("review");
    }
  }, [sessionProposals]);

  // Refresh tree after an agent turn finishes
  const prevBusyRef = useRef(busy);
  useEffect(() => {
    if (prevBusyRef.current && !busy && active && wid) {
      void refreshWorkspace();
    }
    prevBusyRef.current = busy;
  }, [busy, active, wid, refreshWorkspace]);

  // Open a repository path
  const openRepositoryPath = useCallback(
    async (rawPath: string) => {
      const trimmed = rawPath.trim();
      if (!trimmed) return false;
      try {
        const ws = await workspaces.create(trimmed);
        onAttachWorkspace(ws);
        setNotice(null);
        void refreshRecents();
        return true;
      } catch (e) {
        const msg = e instanceof ApiError ? String(e.detail || e.message) : String(e);
        setNotice({ kind: "err", text: msg });
        return false;
      }
    },
    [onAttachWorkspace, refreshRecents],
  );

  const detachCurrentWorkspace = useCallback(() => {
    if (wid) disposeWorkspaceModels(wid);
    onDetachWorkspace();
  }, [wid, onDetachWorkspace]);

  const buffers = useMemo(() => (wid ? buffersByWs[wid] ?? [] : []), [buffersByWs, wid]);
  const activePath = wid ? activePathByWs[wid] ?? null : null;
  const activeBuffer = useMemo(
    () => buffers.find((b) => b.path === activePath) ?? null,
    [buffers, activePath],
  );

  // Open or focus a file buffer
  const openFile = useCallback(
    async (path: string, revealLine: number | null = null) => {
      if (!wid) return;
      setCenterMode("editor");
      setActivePathByWs((prev) => ({ ...prev, [wid]: path }));
      const existing = (buffersByWs[wid] ?? []).find((b) => b.path === path);
      if (existing) {
        if (revealLine) {
          setBuffersByWs((prev) => ({
            ...prev,
            [wid]: (prev[wid] ?? []).map((b) => (b.path === path ? { ...b, revealLine } : b)),
          }));
        }
        return;
      }
      try {
        const f = await workspaces.readFile(wid, path);
        const buf: OpenBuffer = {
          path: f.path ?? path,
          content: f.content ?? "",
          savedContent: f.content ?? "",
          sha256: f.sha256 ?? "",
          binary: Boolean(f.binary),
          protected: Boolean(f.protected),
          truncated: Boolean(f.truncated),
          size: f.size ?? 0,
          selection: null,
          revealLine,
          staleConflict: null,
        };
        setBuffersByWs((prev) => {
          const list = prev[wid] ?? [];
          if (list.some((x) => x.path === buf.path)) return prev;
          return { ...prev, [wid]: [...list, buf] };
        });
        setActivePathByWs((prev) => ({ ...prev, [wid]: buf.path }));
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
      }
    },
    [wid, buffersByWs],
  );

  const reloadBufferFromDisk = useCallback(
    async (path: string) => {
      if (!wid) return;
      try {
        const f = await workspaces.readFile(wid, path);
        setBuffersByWs((prev) => ({
          ...prev,
          [wid]: (prev[wid] ?? []).map((b) =>
            b.path === path
              ? {
                  ...b,
                  content: f.content ?? "",
                  savedContent: f.content ?? "",
                  sha256: f.sha256 ?? "",
                  staleConflict: null,
                }
              : b,
          ),
        }));
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
      }
    },
    [wid],
  );

  const closeBuffer = useCallback(
    (path: string) => {
      if (!wid) return;
      disposeCanonicalModel(wid, path);
      setBuffersByWs((prev) => {
        const nextList = (prev[wid] ?? []).filter((b) => b.path !== path);
        setActivePathByWs((ap) => ({
          ...ap,
          [wid]: ap[wid] === path ? (nextList[nextList.length - 1]?.path ?? null) : ap[wid] ?? null,
        }));
        return { ...prev, [wid]: nextList };
      });
    },
    [wid],
  );

  const updateBufferContent = useCallback(
    (path: string, nextContent: string) => {
      if (!wid) return;
      setBuffersByWs((prev) => ({
        ...prev,
        [wid]: (prev[wid] ?? []).map((b) => (b.path === path ? { ...b, content: nextContent } : b)),
      }));
    },
    [wid],
  );

  const updateBufferSelection = useCallback(
    (path: string, range: EditorSelectionRange) => {
      if (!wid) return;
      setBuffersByWs((prev) => ({
        ...prev,
        [wid]: (prev[wid] ?? []).map((b) => (b.path === path ? { ...b, selection: range } : b)),
      }));
    },
    [wid],
  );

  // Optimistic-concurrency editor save (Cmd/Ctrl+S)
  const saveActiveBuffer = useCallback(
    async (forceOverwrite = false) => {
      if (!wid || !activeBuffer || activeBuffer.binary) return;
      setSaving(true);
      try {
        const res = await workspaces.writeFile(wid, {
          path: activeBuffer.path,
          content: activeBuffer.content,
          expected_sha256: forceOverwrite ? undefined : activeBuffer.sha256,
          allow_protected: activeBuffer.protected ? forceOverwrite : false,
        });
        setBuffersByWs((prev) => ({
          ...prev,
          [wid]: (prev[wid] ?? []).map((b) =>
            b.path === activeBuffer.path
              ? {
                  ...b,
                  savedContent: activeBuffer.content,
                  sha256: res.sha256,
                  size: res.size,
                  staleConflict: null,
                }
              : b,
          ),
        }));
        setNotice({ kind: "ok", text: `Saved ${activeBuffer.path}` });
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) {
          setBuffersByWs((prev) => ({
            ...prev,
            [wid]: (prev[wid] ?? []).map((b) =>
              b.path === activeBuffer.path
                ? {
                    ...b,
                    staleConflict: {
                      diskSha256: "",
                      message: "File changed on disk while open. Reload disk copy or overwrite explicitly.",
                    },
                  }
                : b,
            ),
          }));
          setNotice({
            kind: "warn",
            text: `Disk copy of ${activeBuffer.path} changed; your buffer edit was preserved.`,
          });
        } else {
          setNotice({
            kind: "err",
            text: e instanceof ApiError ? String(e.detail || e.message) : String(e),
          });
        }
      } finally {
        setSaving(false);
      }
    },
    [wid, activeBuffer],
  );

  // Policy-gated selection attachment (Cmd/Ctrl+L)
  const attachedContexts = useMemo(
    () => (attachedBySession[sessionKey] ?? []).filter((a) => !wid || a.workspaceId === wid),
    [attachedBySession, sessionKey, wid],
  );

  const totalAttachedChars = useMemo(
    () => attachedContexts.reduce((acc, item) => acc + item.snippet.length, 0),
    [attachedContexts],
  );

  const attachActiveSelection = useCallback(async () => {
    if (!wid || !activeBuffer) return;
    const sel = activeBuffer.selection;
    const totalLines = Math.max(1, activeBuffer.content.split("\n").length);
    const startLine = sel?.startLine ?? 1;
    const endLine = sel?.endLine ?? Math.min(totalLines, 60);
    try {
      // Validate against backend permission rules & protected-file guard first!
      const verified = await workspaces.extractContext(wid, {
        path: activeBuffer.path,
        start_line: startLine,
        end_line: endLine,
        permission_mode: permissionMode,
      });
      // If user has unsaved in-memory buffer edits on clean lines, reflect current buffer slice
      const bufLines = activeBuffer.content.split("\n");
      const liveSnippet =
        activeBuffer.content !== activeBuffer.savedContent
          ? bufLines.slice(verified.start_line - 1, verified.end_line).join("\n")
          : verified.snippet;

      const chip: AttachedCodeContext = {
        ...verified,
        snippet: liveSnippet,
        id: `${wid}:${verified.path}:${verified.start_line}-${verified.end_line}`,
        workspaceId: wid,
      };
      setAttachedBySession((prev) => {
        const cur = prev[sessionKey] ?? [];
        const deduped = cur.filter((x) => x.id !== chip.id);
        return { ...prev, [sessionKey]: [...deduped, chip] };
      });
      setNotice({
        kind: "info",
        text: `Attached ${verified.path}:L${verified.start_line}-L${verified.end_line}`,
      });
    } catch (e) {
      setNotice({
        kind: "err",
        text: e instanceof ApiError ? String(e.detail || e.message) : String(e),
      });
    }
  }, [wid, activeBuffer, permissionMode, sessionKey]);

  const removeAttachedContext = useCallback(
    (chipId: string) => {
      setAttachedBySession((prev) => ({
        ...prev,
        [sessionKey]: (prev[sessionKey] ?? []).filter((c) => c.id !== chipId),
      }));
    },
    [sessionKey],
  );

  const clearAttachedContext = useCallback(() => {
    setAttachedBySession((prev) => ({ ...prev, [sessionKey]: [] }));
  }, [sessionKey]);

  // Quick search (Cmd/Ctrl+P)
  useEffect(() => {
    if (!quickOpenVisible || !wid) {
      setSearchMatches([]);
      return;
    }
    const q = searchQuery.trim();
    if (!q) {
      setSearchMatches(
        flatPaths.slice(0, 30).map((p) => ({
          path: p,
          line: 1,
          preview: p,
          match_type: "path",
        })),
      );
      return;
    }
    let cancelled = false;
    const t = window.setTimeout(() => {
      void workspaces
        .search(wid, q, 50)
        .then((res) => {
          if (!cancelled) setSearchMatches(res.matches);
        })
        .catch(() => {});
    }, 110);
    return () => {
      cancelled = true;
      window.clearTimeout(t);
    };
  }, [quickOpenVisible, searchQuery, wid, flatPaths]);

  // Patch Review Center actions
  const activeProposal = useMemo(() => {
    if (!proposals.length) return null;
    return (
      proposals.find((p) => p.id === activeProposalId) ??
      proposals.find((p) => p.status === "pending") ??
      proposals[0]
    );
  }, [proposals, activeProposalId]);

  useEffect(() => {
    if (!activeProposal) return;
    setAcceptedHunks((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const f of activeProposal.files) {
        for (const h of f.hunks) {
          if (!(h.id in next)) {
            next[h.id] = !h.stale;
            changed = true;
          }
        }
      }
      return changed ? next : prev;
    });
    if (!reviewFilePath || !activeProposal.files.some((f) => f.path === reviewFilePath)) {
      setReviewFilePath(activeProposal.files[0]?.path ?? null);
    }
  }, [activeProposal, reviewFilePath]);

  const toggleHunkDecision = useCallback((hunkId: string) => {
    setAcceptedHunks((prev) => ({ ...prev, [hunkId]: !prev[hunkId] }));
  }, []);

  const setFileHunksDecision = useCallback((file: PatchProposalFile, accept: boolean) => {
    setAcceptedHunks((prev) => {
      const next = { ...prev };
      for (const h of file.hunks) {
        next[h.id] = accept && !h.stale;
      }
      return next;
    });
  }, []);

  const refreshProposalStaleness = useCallback(
    async (proposalId: string) => {
      if (!wid) return;
      try {
        const fresh = await workspaces.getProposal(wid, proposalId);
        setProposals((prev) => prev.map((p) => (p.id === fresh.id ? fresh : p)));
        if (fresh.has_stale) {
          setNotice({
            kind: "warn",
            text: "Stale hunks detected where disk edits overlap; manual edits remain protected.",
          });
        } else {
          setNotice({ kind: "ok", text: "Proposal verified clean against disk." });
        }
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
      }
    },
    [wid],
  );

  const selectedHunkIdsForProposal = useCallback(
    (proposal: PatchProposal): string[] => {
      const ids: string[] = [];
      for (const f of proposal.files) {
        for (const h of f.hunks) {
          if (acceptedHunks[h.id] && !h.stale) ids.push(h.id);
        }
      }
      return ids;
    },
    [acceptedHunks],
  );

  const applyActiveProposal = useCallback(async () => {
    if (!wid || !activeProposal) return;
    const chosenIds = selectedHunkIdsForProposal(activeProposal);
    if (!chosenIds.length) {
      setNotice({ kind: "warn", text: "Select at least one clean hunk to apply." });
      return;
    }
    setApplying(true);
    try {
      const res = await workspaces.applyProposal(wid, activeProposal.id, {
        accepted_hunk_ids: chosenIds,
      });
      await refreshWorkspace();
      // Refresh any open clean buffers that were updated by the patch
      for (const af of res.applied_files) {
        const openBuf = buffers.find((b) => b.path === af.path);
        if (openBuf && openBuf.content === openBuf.savedContent && af.op !== "delete") {
          await reloadBufferFromDisk(af.new_path ?? af.path);
        }
      }
      const fresh = await workspaces.getProposal(wid, activeProposal.id);
      setProposals((prev) => prev.map((p) => (p.id === fresh.id ? fresh : p)));
      setNotice({
        kind: "ok",
        text: `Applied ${res.applied_files.length} file(s). Checkpoint ready for rewind.`,
      });
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        await refreshProposalStaleness(activeProposal.id);
        setNotice({
          kind: "warn",
          text: "Patch overlaps recent manual edits; manual work kept untouched. Ask agent to refresh proposal.",
        });
      } else {
        setNotice({
          kind: "err",
          text: e instanceof ApiError ? String(e.detail || e.message) : String(e),
        });
      }
    } finally {
      setApplying(false);
    }
  }, [
    wid,
    activeProposal,
    selectedHunkIdsForProposal,
    refreshWorkspace,
    buffers,
    reloadBufferFromDisk,
    refreshProposalStaleness,
  ]);

  const declineActiveProposal = useCallback(async () => {
    if (!wid || !activeProposal) return;
    try {
      const declined = await workspaces.declineProposal(wid, activeProposal.id);
      setProposals((prev) => prev.map((p) => (p.id === declined.id ? declined : p)));
      setNotice({ kind: "info", text: `Declined proposal ${declined.id}` });
    } catch (e) {
      setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    }
  }, [wid, activeProposal]);

  const rewindProposalCheckpoint = useCallback(
    async (checkpointId: string) => {
      if (!wid || !checkpointId) return;
      try {
        const res = await restoreCheckpoint(wid, checkpointId, "files", false);
        await refreshWorkspace();
        for (const p of res.restored_files ?? []) {
          await reloadBufferFromDisk(p);
        }
        if (res.conflicts?.length) {
          setNotice({
            kind: "warn",
            text: `Rewound ${res.restored} file(s); kept overlapping manual edits in ${res.conflicts.join(", ")}.`,
          });
        } else if (res.preserved_manual_edits?.length) {
          setNotice({
            kind: "ok",
            text: `Rewound patch while preserving your manual edits in ${res.preserved_manual_edits.join(", ")}.`,
          });
        } else {
          setNotice({ kind: "ok", text: `Rewound ${res.restored} file(s) to previous state.` });
        }
      } catch (e) {
        setNotice({
          kind: "err",
          text: e instanceof ApiError ? String(e.detail || e.message) : String(e),
        });
      }
    },
    [wid, refreshWorkspace, reloadBufferFromDisk],
  );

  // Scoped Test Runner + Worktree pre-apply verification + Polling + Cancel
  const startTestRun = useCallback(
    async (opts?: { forProposal?: PatchProposal }) => {
      if (!wid) return;
      setTestDrawerOpen(true);
      try {
        const prop = opts?.forProposal;
        const chosenIds = prop ? selectedHunkIdsForProposal(prop) : undefined;
        const started = await workspaces.runTests(wid, {
          command: testCommand.trim() || undefined,
          use_worktree: Boolean(prop),
          proposal_id: prop?.id,
          accepted_hunk_ids: chosenIds,
          wait: false,
        });
        setTestRun(started);
      } catch (e) {
        setNotice({
          kind: "err",
          text: e instanceof ApiError ? String(e.detail || e.message) : String(e),
        });
      }
    },
    [wid, testCommand, selectedHunkIdsForProposal],
  );

  useEffect(() => {
    if (!wid || !testRun || testRun.status !== "running") return;
    let cancelled = false;
    const timer = window.setInterval(() => {
      void workspaces
        .getTestRun(wid, testRun.run_id)
        .then((latest) => {
          if (!cancelled) setTestRun(latest);
        })
        .catch(() => {});
    }, 280);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [wid, testRun]);

  const cancelActiveTestRun = useCallback(async () => {
    if (!wid || !testRun || testRun.status !== "running") return;
    try {
      const updated = await workspaces.cancelTestRun(wid, testRun.run_id);
      setTestRun(updated);
      setNotice({ kind: "info", text: "Test run cancelled." });
    } catch (e) {
      setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    }
  }, [wid, testRun]);

  // --- Phase 2 (SKY-1178): Persistent Session Worktrees & Hook-Safe Git/PR ---

  const activeWorktree = useMemo(
    () => worktrees.find((w) => w.worktree_workspace_id === wid) ?? null,
    [worktrees, wid],
  );

  const stageIncomingProposal = useCallback((prop: PatchProposal) => {
    seenProposalIdsRef.current.add(prop.id);
    setProposals((prev) => [prop, ...prev.filter((p) => p.id !== prop.id)]);
    setActiveProposalId(prop.id);
    setReviewFilePath(prop.files[0]?.path ?? null);
    setAcceptedHunks((prev) => {
      const next = { ...prev };
      for (const f of prop.files) {
        for (const h of f.hunks) {
          next[h.id] = !h.stale;
        }
      }
      return next;
    });
    setCenterMode("review");
  }, []);

  const createIsolatedWorktree = useCallback(
    async (label?: string, switchInto = true) => {
      const targetWid = parentWid ?? wid;
      if (!targetWid || !workspace) return null;
      try {
        const wt = await workspaces.createWorktree(targetWid, {
          label: label?.trim() || "session",
          session_id: sessionKey,
        });
        setWorktrees((prev) => [wt, ...prev.filter((x) => x.id !== wt.id)]);
        if (switchInto && wt.worktree_workspace_id) {
          if (!baseWorkspace) {
            const fullBase = recents.find((r) => r.id === workspace.id) ?? {
              id: workspace.id,
              root: workspace.root,
              rules: { allow: [], deny: [], ask: [] },
              protected: [],
              last_used: Date.now(),
            };
            setBaseWorkspaceBySession((prev) => ({ ...prev, [sessionKey]: fullBase }));
          }
          const wtWs = await workspaces.get(wt.worktree_workspace_id);
          onAttachWorkspace(wtWs);
          setNotice({
            kind: "ok",
            text: `Switched to isolated worktree ${wt.branch} (port ${wt.port}).`,
          });
        } else {
          setNotice({ kind: "ok", text: `Created isolated worktree ${wt.branch}.` });
        }
        return wt;
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
        return null;
      }
    },
    [parentWid, wid, workspace, sessionKey, baseWorkspace, recents, onAttachWorkspace],
  );

  const switchToWorktree = useCallback(
    async (wt: SessionWorktree) => {
      if (!wt.worktree_workspace_id || !workspace) return;
      try {
        if (!baseWorkspace && wt.parent_workspace_id === workspace.id) {
          const fullBase = recents.find((r) => r.id === workspace.id) ?? {
            id: workspace.id,
            root: workspace.root,
            rules: { allow: [], deny: [], ask: [] },
            protected: [],
            last_used: Date.now(),
          };
          setBaseWorkspaceBySession((prev) => ({ ...prev, [sessionKey]: fullBase }));
        }
        const wtWs = await workspaces.get(wt.worktree_workspace_id);
        onAttachWorkspace(wtWs);
        setNotice({ kind: "info", text: `Viewing worktree ${wt.branch}.` });
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
      }
    },
    [workspace, baseWorkspace, recents, sessionKey, onAttachWorkspace],
  );

  const returnToBaseWorkspace = useCallback(async () => {
    const baseId = baseWorkspace?.id ?? activeWorktree?.parent_workspace_id;
    if (!baseId) return;
    try {
      const baseWs = await workspaces.get(baseId);
      onAttachWorkspace(baseWs);
      setBaseWorkspaceBySession((prev) => ({ ...prev, [sessionKey]: null }));
      setNotice({ kind: "info", text: "Returned to primary repository checkout." });
    } catch (e) {
      setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    }
  }, [baseWorkspace, activeWorktree, onAttachWorkspace, sessionKey]);

  const runWorktreePreflight = useCallback(
    async (wtId: string) => {
      if (!parentWid) return null;
      try {
        const pf = await workspaces.preflightWorktree(parentWid, wtId);
        setWorktreePreflights((prev) => ({ ...prev, [wtId]: pf }));
        return pf;
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
        return null;
      }
    },
    [parentWid],
  );

  const commitSessionWorktree = useCallback(
    async (wtId: string, message: string) => {
      if (!parentWid) return null;
      try {
        const res = await workspaces.commitWorktree(parentWid, wtId, message);
        if (!res.ok) {
          setNotice({
            kind: "warn",
            text: `Pre-commit hook or git blocked commit: ${res.output.slice(0, 180)}`,
          });
        } else {
          setNotice({
            kind: "ok",
            text: `Committed ${res.committed_files?.length ?? 0} file(s) on ${res.branch ?? "worktree"} (hooks verified).`,
          });
        }
        void refreshWorkspace();
        void runWorktreePreflight(wtId);
        return res;
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
        return null;
      }
    },
    [parentWid, refreshWorkspace, runWorktreePreflight],
  );

  const integrateSessionWorktree = useCallback(
    async (
      wtId: string,
      mode: "proposal" | "merge" | "pr",
      opts?: { title?: string; body?: string; draft?: boolean },
    ) => {
      if (!parentWid) return null;
      try {
        const res = await workspaces.integrateWorktree(parentWid, wtId, {
          mode,
          title: opts?.title,
          body: opts?.body,
          draft: opts?.draft,
        });
        if (mode === "proposal" && res.proposal) {
          if (activeWorktree) {
            await returnToBaseWorkspace();
          }
          stageIncomingProposal(res.proposal);
          setNotice({ kind: "ok", text: "Staged worktree changes in Per-Hunk Review." });
        } else if (mode === "merge") {
          setNotice({
            kind: "ok",
            text: `Merged ${res.branch} cleanly into base branch (${res.merged_commit?.slice(0, 7) ?? "ok"}).`,
          });
          void refreshWorkspace();
        } else if (mode === "pr") {
          setNotice({ kind: "ok", text: `Pull Request created: ${res.pr_url || res.branch}` });
        }
        return res;
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) {
          setNotice({
            kind: "warn",
            text: "3-way merge conflict predicted against base branch. Stage as Proposal to review hunks.",
          });
        } else {
          setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
        }
        return null;
      }
    },
    [parentWid, activeWorktree, returnToBaseWorkspace, stageIncomingProposal, refreshWorkspace],
  );

  const removeSessionWorktree = useCallback(
    async (wtId: string, force = false) => {
      if (!parentWid) return false;
      try {
        if (activeWorktree?.id === wtId) {
          await returnToBaseWorkspace();
        }
        await workspaces.removeWorktree(parentWid, wtId, force);
        setWorktrees((prev) => prev.filter((w) => w.id !== wtId));
        setNotice({ kind: "info", text: "Removed isolated worktree cleanly." });
        return true;
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) {
          setNotice({
            kind: "warn",
            text: "4-Gate preflight blocked removal (uncommitted or unmerged work). Commit/merge first or discard explicitly.",
          });
          void runWorktreePreflight(wtId);
        } else {
          setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
        }
        return false;
      }
    },
    [parentWid, activeWorktree, returnToBaseWorkspace, runWorktreePreflight],
  );

  // --- Phase 2 (SKY-1178): Sandboxed External CLI Harness Adapter ---

  const startExternalCli = useCallback(
    async (harnessId: string, goal: string) => {
      const targetWid = parentWid ?? wid;
      if (!targetWid || !goal.trim()) return null;
      const selCtx = formatPromptWithAttachedContext("", attachedBySession[sessionKey] ?? []).trim();
      try {
        const run = await workspaces.startExternalRun(targetWid, {
          harness_id: harnessId,
          goal: goal.trim(),
          selection_context: selCtx,
        });
        setExternalRuns((prev) => [run, ...prev.filter((r) => r.id !== run.id)]);
        setNotice({ kind: "info", text: `Started ${run.harness_label} in isolated worktree.` });
        return run;
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
        return null;
      }
    },
    [parentWid, wid, attachedBySession, sessionKey],
  );

  const cancelExternalCli = useCallback(
    async (runId: string) => {
      const targetWid = parentWid ?? wid;
      if (!targetWid) return;
      try {
        const updated = await workspaces.cancelExternalRun(targetWid, runId);
        setExternalRuns((prev) => prev.map((r) => (r.id === runId ? updated : r)));
        setNotice({ kind: "info", text: "Cancelled external CLI process group." });
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
      }
    },
    [parentWid, wid],
  );

  // Poll running External CLI runs and auto-surface staged Per-Hunk Proposals
  useEffect(() => {
    const targetWid = parentWid ?? wid;
    const runningIds = externalRuns.filter((r) => r.status === "running").map((r) => r.id);
    if (!targetWid || runningIds.length === 0) return;
    let cancelled = false;
    const timer = window.setInterval(() => {
      for (const rid of runningIds) {
        void workspaces
          .getExternalRun(targetWid, rid)
          .then((latest) => {
            if (cancelled) return;
            setExternalRuns((prev) => prev.map((r) => (r.id === rid ? latest : r)));
            if (latest.status === "succeeded" && latest.proposal && !seenProposalIdsRef.current.has(latest.proposal.id)) {
              stageIncomingProposal(latest.proposal);
              setNotice({
                kind: "ok",
                text: `${latest.harness_label} staged ${latest.stats.changed_files} file(s) for hunk review.`,
              });
            }
          })
          .catch(() => {});
      }
    }, 450);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [parentWid, wid, externalRuns, stageIncomingProposal]);

  // --- Phase 2 (SKY-1178): 2-Contender Compare Solutions Arena ---

  const activeArena = useMemo<ArenaRun | null>(
    () => arenas.find((a) => a.id === activeArenaId) ?? arenas[0] ?? null,
    [arenas, activeArenaId],
  );

  const startCompareArena = useCallback(
    async (body: {
      goal: string;
      contenders: ArenaContenderInput[];
      testCommand?: string;
    }) => {
      const targetWid = parentWid ?? wid;
      if (!targetWid || !body.goal.trim()) return null;
      const selCtx = formatPromptWithAttachedContext("", attachedBySession[sessionKey] ?? []).trim();
      try {
        const run = await workspaces.startArena(targetWid, {
          goal: body.goal.trim(),
          contenders: body.contenders,
          selection_context: selCtx,
          test_command: body.testCommand?.trim() || null,
        });
        setArenas((prev) => [run, ...prev.filter((a) => a.id !== run.id)]);
        setActiveArenaId(run.id);
        setCenterMode("compare");
        setNotice({
          kind: "info",
          text: "Running 2 contenders concurrently in isolated Git worktrees...",
        });
        return run;
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
        return null;
      }
    },
    [parentWid, wid, attachedBySession, sessionKey],
  );

  // Poll running Arena evaluations
  useEffect(() => {
    const targetWid = parentWid ?? wid;
    const runningIds = arenas.filter((a) => a.status === "running").map((a) => a.id);
    if (!targetWid || runningIds.length === 0) return;
    let cancelled = false;
    const timer = window.setInterval(() => {
      for (const aid of runningIds) {
        void workspaces
          .getArena(targetWid, aid)
          .then((latest) => {
            if (!cancelled) {
              setArenas((prev) => prev.map((a) => (a.id === aid ? latest : a)));
            }
          })
          .catch(() => {});
      }
    }, 550);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [parentWid, wid, arenas]);

  const adoptArenaSolution = useCallback(
    async (arenaId: string, contenderId: string) => {
      const targetWid = parentWid ?? wid;
      if (!targetWid) return null;
      try {
        const res = await workspaces.adoptArenaContender(targetWid, arenaId, contenderId);
        if (activeWorktree) {
          await returnToBaseWorkspace();
        }
        stageIncomingProposal(res.proposal);
        setNotice({
          kind: "ok",
          text: "Staged chosen solution in Review Center for per-hunk inspection.",
        });
        return res.proposal;
      } catch (e) {
        setNotice({ kind: "err", text: e instanceof Error ? e.message : String(e) });
        return null;
      }
    },
    [parentWid, wid, activeWorktree, returnToBaseWorkspace, stageIncomingProposal],
  );

  // Transparent live activity status (waiting on provider vs tool vs tests)
  const liveStatus = useMemo(() => {
    if (testRun?.status === "running") {
      return { phase: "testing" as const, label: `Running tests (${testRun.mode})` };
    }
    if (transcript.pendingApproval) {
      return {
        phase: "approval" as const,
        label: `Awaiting approval: ${transcript.pendingApproval.name}`,
      };
    }
    if (busy) {
      const lastMsg = transcript.messages[transcript.messages.length - 1];
      if (lastMsg?.role === "assistant") {
        for (let i = lastMsg.blocks.length - 1; i >= 0; i -= 1) {
          const b = lastMsg.blocks[i];
          if (b.kind === "tool" && b.status === "running") {
            return { phase: "tool" as const, label: b.labelRunning || `Running ${b.name}` };
          }
        }
      }
      return { phase: "provider" as const, label: "Waiting on model provider" };
    }
    return { phase: "idle" as const, label: "Ready" };
  }, [busy, transcript.messages, transcript.pendingApproval, testRun]);

  const pendingProposalsCount = useMemo(
    () => proposals.filter((p) => p.status === "pending").length,
    [proposals],
  );

  return {
    recents,
    tree,
    buffers,
    activeBuffer,
    activePath,
    openRepositoryPath,
    detachCurrentWorkspace,
    refreshWorkspace,
    openFile,
    closeBuffer,
    reloadBufferFromDisk,
    updateBufferContent,
    updateBufferSelection,
    saveActiveBuffer,
    saving,
    attachedContexts,
    totalAttachedChars,
    attachActiveSelection,
    removeAttachedContext,
    clearAttachedContext,
    quickOpenVisible,
    setQuickOpenVisible,
    searchQuery,
    setSearchQuery,
    searchMatches,
    proposals,
    pendingProposalsCount,
    activeProposal,
    setActiveProposalId,
    reviewFilePath,
    setReviewFilePath,
    acceptedHunks,
    toggleHunkDecision,
    setFileHunksDecision,
    refreshProposalStaleness,
    applyActiveProposal,
    applying,
    declineActiveProposal,
    rewindProposalCheckpoint,
    centerMode,
    setCenterMode,
    inlineDiff,
    setInlineDiff,
    testDrawerOpen,
    setTestDrawerOpen,
    testCommand,
    setTestCommand,
    testRun,
    startTestRun,
    cancelActiveTestRun,
    baseWorkspace,
    worktrees,
    activeWorktree,
    worktreePreflights,
    createIsolatedWorktree,
    switchToWorktree,
    returnToBaseWorkspace,
    runWorktreePreflight,
    commitSessionWorktree,
    integrateSessionWorktree,
    removeSessionWorktree,
    externalHarnesses,
    externalRuns,
    startExternalCli,
    cancelExternalCli,
    arenas,
    activeArena,
    setActiveArenaId,
    startCompareArena,
    adoptArenaSolution,
    stageIncomingProposal,
    modelCaps,
    liveStatus,
    notice,
    setNotice,
  };
}
