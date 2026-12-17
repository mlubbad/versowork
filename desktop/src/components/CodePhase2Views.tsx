import { useEffect, useMemo, useState } from "react";

import type {
  ArenaContenderInput,
  ArenaContenderResult,
  CoworkDetail,
  CoworkTask,
  ExternalCliHarness,
  ExternalCliRun,
  SessionWorktree,
} from "../api/client";
import { cowork as coworkApi } from "../api/client";
import { replayEvents } from "../state/coworkView";
import type { CodeWorkspaceController } from "./CodeWorkspace";
import { Icon } from "./Icon";

export interface CoworkBridgeProps {
  tasks: CoworkTask[];
  onStart: (goal: string, approval: "skip" | "manual") => void;
  onCancel: (id: string) => void;
  onResolveApproval: (turnId: string, toolCallId: string, decision: "approve" | "decline") => void;
  onOpenCoworkSurface?: (taskId: string) => void;
}

export function WorktreeGitDrawer({
  ctrl,
  onClose,
  onDispatchPrompt,
}: {
  ctrl: CodeWorkspaceController;
  onClose: () => void;
  onDispatchPrompt?: (prompt: string) => void;
}) {
  const [newLabel, setNewLabel] = useState("");
  const [commitMsg, setCommitMsg] = useState("");
  const [prTitle, setPrTitle] = useState("");
  const [selectedWtId, setSelectedWtId] = useState<string | null>(
    ctrl.activeWorktree?.id ?? ctrl.worktrees[0]?.id ?? null,
  );

  useEffect(() => {
    const fallback = ctrl.activeWorktree?.id ?? ctrl.worktrees[0]?.id ?? null;
    if (!selectedWtId || !ctrl.worktrees.some((w) => w.id === selectedWtId)) {
      setSelectedWtId(fallback);
    }
  }, [ctrl.activeWorktree, ctrl.worktrees, selectedWtId]);

  const targetWt: SessionWorktree | null = useMemo(
    () => ctrl.worktrees.find((w) => w.id === selectedWtId) ?? ctrl.activeWorktree ?? null,
    [ctrl.worktrees, selectedWtId, ctrl.activeWorktree],
  );

  useEffect(() => {
    if (targetWt) {
      void ctrl.runWorktreePreflight(targetWt.id);
    }
  }, [targetWt, ctrl.runWorktreePreflight]);

  const pf = targetWt ? ctrl.worktreePreflights[targetWt.id] : undefined;

  return (
    <section className="vw-wt-drawer" aria-label="Session worktrees and Git integration" data-testid="worktree-drawer">
      <div className="vw-wt-drawer-head">
        <div className="vw-wt-title-group">
          <Icon name="branch" size={14} />
          <span className="vw-wt-title">Isolated worktrees & hook-safe Git</span>
          {ctrl.activeWorktree ? (
            <span className="vw-tag status-applied">
              Active <bdi className="vw-bidi-ltr">{ctrl.activeWorktree.branch}</bdi> · :{ctrl.activeWorktree.port}
            </span>
          ) : (
            <span className="vw-tag">Primary checkout</span>
          )}
        </div>
        <div className="vw-wt-head-actions">
          {ctrl.activeWorktree && (
            <button
              type="button"
              className="vw-bar-btn"
              onClick={() => void ctrl.returnToBaseWorkspace()}
              data-testid="return-base-btn"
            >
              Return to primary branch
            </button>
          )}
          <button type="button" className="vw-subtle-btn" aria-label="Close worktree drawer" onClick={onClose}>
            <Icon name="x" size={13} />
          </button>
        </div>
      </div>

      <div className="vw-wt-grid">
        <div className="vw-wt-col">
          <form
            className="vw-inline-form"
            onSubmit={(e) => {
              e.preventDefault();
              void ctrl.createIsolatedWorktree(newLabel || "feature", true).then((wt) => {
                if (wt) {
                  setNewLabel("");
                  setSelectedWtId(wt.id);
                }
              });
            }}
          >
            <input
              type="text"
              className="vw-input compact"
              aria-label="New worktree label"
              placeholder="Session label (e.g. auth-guard)"
              value={newLabel}
              onChange={(e) => setNewLabel(e.target.value)}
            />
            <button type="submit" className="vw-primary-btn compact" data-testid="create-worktree-btn">
              New worktree
            </button>
          </form>

          {ctrl.worktrees.length === 0 ? (
            <div className="vw-empty-note">
              No isolated session worktrees yet. Create one to keep parallel edits off your primary branch.
            </div>
          ) : (
            <div className="vw-wt-list">
              {ctrl.worktrees.map((w) => {
                const isSelected = targetWt?.id === w.id;
                const isCurrent = ctrl.activeWorktree?.id === w.id;
                return (
                  <div
                    key={w.id}
                    className={`vw-wt-row ${isSelected ? "selected" : ""}`}
                  >
                    <button
                      type="button"
                      className="vw-wt-row-select"
                      aria-pressed={isSelected}
                      onClick={() => setSelectedWtId(w.id)}
                    >
                      <bdi className="vw-bidi-ltr vw-mono">{w.branch}</bdi>
                      <span className="vw-wt-meta">
                        :{w.port} · {w.dirty_count} uncommitted · {w.ahead_commits} ahead
                      </span>
                    </button>
                    <div className="vw-wt-row-btns">
                      {!isCurrent && (
                        <button
                          type="button"
                          className="vw-bar-btn compact"
                          onClick={() => void ctrl.switchToWorktree(w)}
                        >
                          Open
                        </button>
                      )}
                      <button
                        type="button"
                        className="vw-subtle-btn"
                        title="Remove worktree (4-gate preflight)"
                        aria-label={`Remove ${w.branch}`}
                        onClick={() => void ctrl.removeSessionWorktree(w.id, false)}
                      >
                        <Icon name="trash" size={12} />
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {targetWt && (
          <div className="vw-wt-col">
            <div className="vw-wt-gates" data-testid="worktree-preflight-gates">
              <span className={`vw-gate-chip ${pf?.gate1_clean ? "ok" : "warn"}`}>
                Tree: {pf ? (pf.gate1_clean ? "clean" : `${pf.dirty_files.length} dirty`) : "checking"}
              </span>
              <span className="vw-gate-chip ok">
                Vault: {pf ? `${pf.gate2_vault_files.length} protected` : "0"}
              </span>
              <span className={`vw-gate-chip ${pf?.gate3_merged ? "ok" : "info"}`}>
                Commits: {pf ? `${pf.unmerged_commits} unmerged` : "0"}
              </span>
              <span className={`vw-gate-chip ${pf?.gate4_conflict_free !== false ? "ok" : "err"}`}>
                3-way merge: {pf ? (pf.gate4_conflict_free ? "conflict-free" : "conflict detected") : "checking"}
              </span>
              <button
                type="button"
                className="vw-subtle-btn"
                title="Re-run 4-gate preflight"
                aria-label="Re-run 4-gate preflight"
                onClick={() => void ctrl.runWorktreePreflight(targetWt.id)}
              >
                <Icon name="retry" size={12} />
              </button>
            </div>

            <form
              className="vw-inline-form"
              onSubmit={(e) => {
                e.preventDefault();
                if (!commitMsg.trim()) return;
                void ctrl.commitSessionWorktree(targetWt.id, commitMsg).then((res) => {
                  if (res?.ok) setCommitMsg("");
                });
              }}
            >
              <input
                type="text"
                className="vw-input compact"
                aria-label="Hook-safe commit message"
                placeholder="Commit message (pre-commit hooks active)"
                value={commitMsg}
                onChange={(e) => setCommitMsg(e.target.value)}
              />
              <button
                type="submit"
                className="vw-bar-btn compact"
                disabled={!commitMsg.trim()}
                data-testid="worktree-commit-btn"
              >
                Commit (hooks on)
              </button>
            </form>

            <div className="vw-wt-integrate-row">
              <input
                type="text"
                className="vw-input compact"
                aria-label="Integration or PR title"
                placeholder="Merge or PR title (optional)"
                value={prTitle}
                onChange={(e) => setPrTitle(e.target.value)}
              />
              <div className="vw-wt-action-group">
                <button
                  type="button"
                  className="vw-bar-btn compact"
                  onClick={() =>
                    void ctrl.integrateSessionWorktree(targetWt.id, "proposal", { title: prTitle })
                  }
                  data-testid="worktree-stage-proposal-btn"
                >
                  Stage in Review
                </button>
                <button
                  type="button"
                  className="vw-primary-btn compact"
                  onClick={() =>
                    void ctrl.integrateSessionWorktree(targetWt.id, "merge", { title: prTitle })
                  }
                  data-testid="worktree-merge-btn"
                >
                  Merge to base
                </button>
                <button
                  type="button"
                  className="vw-bar-btn compact"
                  onClick={() =>
                    void ctrl.integrateSessionWorktree(targetWt.id, "pr", { title: prTitle })
                  }
                >
                  Create PR
                </button>
                <button
                  type="button"
                  className="vw-bar-btn compact"
                  onClick={() => void ctrl.refreshPrStatus(targetWt.branch)}
                  data-testid="check-pr-ci-btn"
                >
                  PR / CI status
                </button>
                {pf && !pf.safe_to_remove && (
                  <button
                    type="button"
                    className="vw-bar-btn compact danger"
                    onClick={() => void ctrl.removeSessionWorktree(targetWt.id, true)}
                  >
                    Discard
                  </button>
                )}
              </div>
              {ctrl.prStatus && (
                <div className="vw-pr-status-strip" data-testid="pr-ci-status-strip">
                  {ctrl.prStatus.has_pr ? (
                    <>
                      <span className="vw-mono">
                        PR #{ctrl.prStatus.number} · {ctrl.prStatus.state} ·{" "}
                        {ctrl.prStatus.failing_count ?? 0} failing / {ctrl.prStatus.checks.length} checks
                      </span>
                      {(ctrl.prStatus.failing_count ?? 0) > 0 && onDispatchPrompt && (
                        <button
                          type="button"
                          className="vw-primary-btn compact"
                          onClick={() => {
                            const failed = ctrl.prStatus!.checks
                              .filter((c) => c.status === "failed")
                              .map((c) => c.name)
                              .join(", ");
                            onDispatchPrompt(
                              `Fix failing CI checks on PR #${ctrl.prStatus!.number} (${ctrl.prStatus!.head_branch}): ${failed}`,
                            );
                          }}
                        >
                          Send failing CI to Agent
                        </button>
                      )}
                    </>
                  ) : (
                    <span className="vw-wt-meta">{ctrl.prStatus.reason || "No open PR on this branch."}</span>
                  )}
                </div>
              )}
            </div>
          </div>
        )}
      </div>
    </section>
  );
}

export function CompareSolutionsView({
  ctrl,
  defaultProvider,
  defaultModel,
}: {
  ctrl: CodeWorkspaceController;
  defaultProvider: string;
  defaultModel: string;
}) {
  const availableClis = useMemo(
    () => ctrl.externalHarnesses.filter((h) => h.available),
    [ctrl.externalHarnesses],
  );

  const [goal, setGoal] = useState("");
  const [testCmd, setTestCmd] = useState("");

  const [kindA, setKindA] = useState<"model" | "external_cli">("model");
  const [providerA, setProviderA] = useState(defaultProvider || "vllm");
  const [modelA, setModelA] = useState(defaultModel || "");
  const [cliA, setCliA] = useState(availableClis[0]?.id ?? "claude");

  const [kindB, setKindB] = useState<"model" | "external_cli">(
    availableClis.length > 0 ? "external_cli" : "model",
  );
  const [providerB, setProviderB] = useState(defaultProvider || "ollama");
  const [modelB, setModelB] = useState(defaultModel || "");
  const [cliB, setCliB] = useState(availableClis[0]?.id ?? "codex");

  useEffect(() => {
    if (defaultModel && !modelA) setModelA(defaultModel);
    if (defaultModel && !modelB) setModelB(defaultModel);
  }, [defaultModel, modelA, modelB]);

  useEffect(() => {
    if (availableClis.length > 0 && !availableClis.some((c) => c.id === cliB)) {
      setCliB(availableClis[0].id);
    }
  }, [availableClis, cliB]);

  function buildSpec(
    slot: "A" | "B",
    kind: "model" | "external_cli",
    prov: string,
    mod: string,
    hid: string,
  ): ArenaContenderInput {
    if (kind === "external_cli") {
      const h = ctrl.externalHarnesses.find((x) => x.id === hid);
      return {
        kind: "external_cli",
        harness_id: hid,
        label: h ? h.label : `CLI ${hid}`,
      };
    }
    return {
      kind: "model",
      provider: prov.trim() || null,
      model: mod.trim(),
      effort: "Low",
      label: `${prov.trim() ? `${prov.trim()} · ` : ""}${mod.trim() || `Solution ${slot}`}`,
    };
  }

  const arena = ctrl.activeArena;

  return (
    <div className="vw-compare-pane" data-testid="compare-solutions-pane">
      <div className="vw-pane-header">
        <div>
          <h3 className="vw-pane-title">Compare 2 solutions in isolated worktrees</h3>
          <p className="vw-pane-sub">
            Runs both contenders concurrently on copies of your workspace, executes the test suite in
            each worktree, and ranks only verified passing solutions by minimal diff footprint.
          </p>
        </div>
        {ctrl.arenas.length > 1 && arena && (
          <select
            aria-label="Previous comparisons"
            className="vw-select"
            value={arena.id}
            onChange={(e) => ctrl.setActiveArenaId(e.target.value)}
          >
            {ctrl.arenas.map((a) => (
              <option key={a.id} value={a.id}>
                {a.goal.slice(0, 48)} ({a.status})
              </option>
            ))}
          </select>
        )}
      </div>

      <form
        className="vw-compare-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (!goal.trim()) return;
          void ctrl.startCompareArena({
            goal,
            testCommand: testCmd,
            contenders: [
              buildSpec("A", kindA, providerA, modelA, cliA),
              buildSpec("B", kindB, providerB, modelB, cliB),
            ],
          });
        }}
      >
        <div className="vw-compare-slots">
          <ContenderSlotEditor
            title="Contender A"
            kind={kindA}
            onKind={setKindA}
            provider={providerA}
            onProvider={setProviderA}
            model={modelA}
            onModel={setModelA}
            cliId={cliA}
            onCliId={setCliA}
            harnesses={ctrl.externalHarnesses}
          />
          <ContenderSlotEditor
            title="Contender B"
            kind={kindB}
            onKind={setKindB}
            provider={providerB}
            onProvider={setProviderB}
            model={modelB}
            onModel={setModelB}
            cliId={cliB}
            onCliId={setCliB}
            harnesses={ctrl.externalHarnesses}
          />
        </div>

        <div className="vw-compare-prompt-stack">
          <input
            type="text"
            className="vw-input"
            aria-label="Comparison coding task"
            placeholder="Describe the bug fix or feature to evaluate across both contenders"
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
          />
          <div className="vw-compare-prompt-row">
            <input
              type="text"
              className="vw-input"
              aria-label="Verification test command"
              placeholder="Verification test command (leave blank to auto-detect)"
              value={testCmd}
              onChange={(e) => setTestCmd(e.target.value)}
            />
            <button
              type="submit"
              className="vw-primary-btn"
              disabled={!goal.trim() || arena?.status === "running"}
              data-testid="run-arena-btn"
            >
              {arena?.status === "running" ? "Evaluating" : "Run comparison"}
            </button>
          </div>
        </div>
      </form>

      {arena ? (
        <div className="vw-arena-results" data-testid="arena-results">
          <div className="vw-arena-banner">
            <span className="vw-mono">{arena.goal}</span>
            {arena.status === "running" ? (
              <span className="vw-tag">Running in 2 isolated worktrees</span>
            ) : arena.verdict === "merit_winner_selected" ? (
              <span className="vw-tag status-applied" data-testid="arena-merit-verdict">
                Verified merit leader selected
              </span>
            ) : (
              <span className="vw-tag warn" data-testid="arena-awaiting-verdict">
                Awaiting a verified solution (0 contenders passed tests)
              </span>
            )}
          </div>

          <div className="vw-arena-cards">
            {arena.contenders.map((c: ArenaContenderResult) => {
              const isWinner = arena.winner_id === c.id && c.merit_qualified && c.rank === 1;
              return (
                <article
                  key={c.id}
                  className={`vw-contender-card ${isWinner ? "winner" : ""}`}
                  data-testid={`arena-card-${c.id}`}
                >
                  <div className="vw-contender-head">
                    <div className="vw-contender-name">
                      <span className={`vw-status-dot ${c.test_passed ? "passed" : c.status}`} />
                      <strong>{c.label}</strong>
                    </div>
                    {isWinner ? (
                      <span className="vw-tag status-applied">Verified #1</span>
                    ) : c.merit_qualified && c.rank ? (
                      <span className="vw-tag">Verified #{c.rank}</span>
                    ) : c.status === "running" ? (
                      <span className="vw-tag">Running</span>
                    ) : arena.status === "running" && c.test_passed ? (
                      <span className="vw-tag status-applied">Passed · awaiting peer</span>
                    ) : (
                      <span className="vw-tag warn">Not qualified</span>
                    )}
                  </div>

                  <div className="vw-contender-metrics">
                    <div>
                      <span className="vw-metric-lbl">Verification</span>
                      <span className="vw-metric-val">
                        {c.status === "running"
                          ? "In progress"
                          : c.test_passed
                            ? "Tests passed (exit 0)"
                            : c.stats.changed_files === 0
                              ? "0 edits produced"
                              : `Failed (exit ${c.test_exit_code ?? "err"})`}
                      </span>
                    </div>
                    <div>
                      <span className="vw-metric-lbl">Diff footprint</span>
                      <span className="vw-metric-val vw-mono">
                        +{c.stats.added_lines} / -{c.stats.deleted_lines} ({c.stats.changed_files} file
                        {c.stats.changed_files === 1 ? "" : "s"})
                      </span>
                    </div>
                    <div>
                      <span className="vw-metric-lbl">Duration</span>
                      <span className="vw-metric-val vw-mono">
                        {c.duration_ms != null ? `${c.duration_ms}ms` : "..."}
                      </span>
                    </div>
                  </div>

                  {c.edited_paths.length > 0 && (
                    <div className="vw-contender-paths">
                      {c.edited_paths.map((p) => (
                        <bdi key={p} className="vw-bidi-ltr vw-path-pill">
                          {p}
                        </bdi>
                      ))}
                    </div>
                  )}

                  {c.error && <div className="vw-contender-err">{c.error}</div>}

                  {c.test_output && (
                    <details className="vw-contender-log">
                      <summary>Test & harness output</summary>
                      <pre>{c.test_output}</pre>
                    </details>
                  )}

                  <div className="vw-contender-foot">
                    <button
                      type="button"
                      className={isWinner ? "vw-primary-btn compact" : "vw-bar-btn compact"}
                      disabled={c.stats.changed_files === 0 || arena.status === "running"}
                      onClick={() => void ctrl.adoptArenaSolution(arena.id, c.id)}
                      data-testid={`adopt-contender-${c.id}`}
                    >
                      Stage hunks in Review
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        </div>
      ) : (
        <div className="vw-empty-stage">
          <p>Configure two models or an external CLI harness above to compare verified patches.</p>
        </div>
      )}
    </div>
  );
}

function ContenderSlotEditor({
  title,
  kind,
  onKind,
  provider,
  onProvider,
  model,
  onModel,
  cliId,
  onCliId,
  harnesses,
}: {
  title: string;
  kind: "model" | "external_cli";
  onKind: (k: "model" | "external_cli") => void;
  provider: string;
  onProvider: (v: string) => void;
  model: string;
  onModel: (v: string) => void;
  cliId: string;
  onCliId: (v: string) => void;
  harnesses: ExternalCliHarness[];
}) {
  return (
    <div className="vw-slot-card">
      <div className="vw-slot-head">
        <span className="vw-slot-title">{title}</span>
        <div className="vw-seg compact">
          <button
            type="button"
            className={`vw-seg-btn ${kind === "model" ? "active" : ""}`}
            onClick={() => onKind("model")}
          >
            Model
          </button>
          <button
            type="button"
            className={`vw-seg-btn ${kind === "external_cli" ? "active" : ""}`}
            onClick={() => onKind("external_cli")}
          >
            CLI
          </button>
        </div>
      </div>
      {kind === "model" ? (
        <div className="vw-slot-inputs">
          <input
            type="text"
            list="vw-provider-presets"
            className="vw-input compact"
            aria-label={`${title} provider`}
            placeholder="Provider (vllm, nvidia, ollama...)"
            value={provider}
            onChange={(e) => onProvider(e.target.value)}
          />
          <input
            type="text"
            list="vw-model-presets"
            className="vw-input compact"
            aria-label={`${title} model`}
            placeholder="Model ID"
            value={model}
            onChange={(e) => onModel(e.target.value)}
          />
          <datalist id="vw-provider-presets">
            <option value="anthropic" />
            <option value="openai" />
            <option value="google" />
            <option value="ollama" />
            <option value="vllm" />
            <option value="nvidia" />
          </datalist>
          <datalist id="vw-model-presets">
            <option value="claude-sonnet-4-6" />
            <option value="gpt-5.4" />
            <option value="gemini-2.5-pro" />
            <option value="qwen2.5-coder:32b" />
          </datalist>
        </div>
      ) : (
        <div className="vw-slot-inputs">
          <select
            aria-label={`${title} external CLI`}
            className="vw-select full"
            value={cliId}
            onChange={(e) => onCliId(e.target.value)}
          >
            {harnesses.map((h) => (
              <option key={h.id} value={h.id}>
                {h.label} ({h.available ? "installed" : "not on PATH"})
              </option>
            ))}
          </select>
        </div>
      )}
    </div>
  );
}

interface UnifiedAgentItem {
  uid: string;
  source: "cowork" | "external_cli" | "proposal";
  title: string;
  subtitle: string;
  bucket: "needs_action" | "running" | "completed";
  statusLabel: string;
  outputPreview: string;
  sortTimestamp: number;
  waitLabel?: string;
  coworkTask?: CoworkTask;
  cliRun?: ExternalCliRun;
  proposalId?: string;
}

function formatWaitDuration(sinceEpochSec: number): string {
  if (!sinceEpochSec || sinceEpochSec <= 0) return "";
  const elapsedSec = Math.max(1, Math.floor(Date.now() / 1000 - sinceEpochSec));
  if (elapsedSec < 60) return `waiting ${elapsedSec}s`;
  const mins = Math.floor(elapsedSec / 60);
  if (mins < 60) return `waiting ${mins}m`;
  return `waiting ${Math.floor(mins / 60)}h`;
}

export function ParallelAgentsInboxView({
  ctrl,
  cowork,
}: {
  ctrl: CodeWorkspaceController;
  cowork?: CoworkBridgeProps;
}) {
  const [filter, setFilter] = useState<"all" | "needs_action" | "running" | "completed">("all");
  const [splitMode, setSplitMode] = useState(true);
  const [leftUid, setLeftUid] = useState<string | null>(null);
  const [rightUid, setRightUid] = useState<string | null>(null);

  const [dispatchKind, setDispatchKind] = useState<"cowork_manual" | "cowork_auto" | string>(
    "cowork_manual",
  );
  const [dispatchGoal, setDispatchGoal] = useState("");
  const [coworkDetails, setCoworkDetails] = useState<Record<string, CoworkDetail>>({});

  // Hydrate detail transcripts for active/recent Cowork tasks so 2-pane split monitor shows live events & HITL gates
  const coworkTasks = cowork?.tasks ?? [];
  useEffect(() => {
    let cancelled = false;
    const toFetch = coworkTasks.slice(0, 6);
    for (const t of toFetch) {
      void coworkApi
        .get(t.id)
        .then((det) => {
          if (!cancelled) {
            setCoworkDetails((prev) => ({ ...prev, [t.id]: det }));
          }
        })
        .catch(() => {});
    }
    return () => {
      cancelled = true;
    };
  }, [coworkTasks]);

  const items: UnifiedAgentItem[] = useMemo(() => {
    const list: UnifiedAgentItem[] = [];

    for (const p of ctrl.proposals) {
      if (p.status === "pending") {
        list.push({
          uid: `prop:${p.id}`,
          source: "proposal",
          title: p.summary || `Patch proposal ${p.id}`,
          subtitle: `${p.files.length} file(s) staged for per-hunk approval`,
          bucket: "needs_action",
          statusLabel: "Awaiting hunk review",
          outputPreview: p.files.map((f) => `${f.op} ${f.path} (${f.hunks.length} hunk)`).join("\n"),
          sortTimestamp: p.created_at || 0,
          waitLabel: formatWaitDuration(p.created_at || 0),
          proposalId: p.id,
        });
      }
    }

    for (const r of ctrl.externalRuns) {
      const bucket =
        r.status === "running"
          ? "running"
          : r.proposal_id
            ? "needs_action"
            : "completed";
      const ts = r.finished_at ?? r.started_at ?? 0;
      list.push({
        uid: `cli:${r.id}`,
        source: "external_cli",
        title: `[${r.harness_label}] ${r.goal}`,
        subtitle: `Isolated worktree · port :${r.port} · ${r.stats.changed_files} file(s)`,
        bucket,
        statusLabel: r.status,
        outputPreview: r.output || "Running in sandboxed worktree...",
        sortTimestamp: ts,
        waitLabel: bucket === "needs_action" ? formatWaitDuration(ts) : undefined,
        cliRun: r,
        proposalId: r.proposal_id ?? undefined,
      });
    }

    for (const t of coworkTasks) {
      const det = coworkDetails[t.id];
      const replayed = det ? replayEvents(det.goal, det.event_list) : null;
      const hasPendingHitl = Boolean(replayed?.pendingApproval && t.status === "running");
      const bucket = hasPendingHitl
        ? "needs_action"
        : t.status === "running"
          ? "running"
          : "completed";
      const parsedSec = t.created_at ? Math.floor(Date.parse(t.created_at) / 1000) || 0 : 0;
      list.push({
        uid: `cw:${t.id}`,
        source: "cowork",
        title: t.title,
        subtitle: `Background session · ${t.approval} mode · ${t.events} events`,
        bucket,
        statusLabel: hasPendingHitl ? "Awaiting approval" : t.status,
        outputPreview: det?.answer || det?.goal || t.title,
        sortTimestamp: parsedSec,
        waitLabel: hasPendingHitl ? formatWaitDuration(parsedSec) : undefined,
        coworkTask: t,
      });
    }

    // Practitioner priority queue (r/ClaudeCode 1ymgw7b):
    // 1. Blocked-on-human (needs_action) FIRST, ordered LONGEST-WAITING first (oldest timestamp first)
    // 2. Actively running SECOND
    // 3. Completed THIRD (most recent first)
    const bucketRank: Record<UnifiedAgentItem["bucket"], number> = {
      needs_action: 0,
      running: 1,
      completed: 2,
    };
    list.sort((a, b) => {
      if (bucketRank[a.bucket] !== bucketRank[b.bucket]) {
        return bucketRank[a.bucket] - bucketRank[b.bucket];
      }
      if (a.bucket === "needs_action") {
        return (a.sortTimestamp || Number.MAX_SAFE_INTEGER) - (b.sortTimestamp || Number.MAX_SAFE_INTEGER);
      }
      return (b.sortTimestamp || 0) - (a.sortTimestamp || 0);
    });

    return list;
  }, [ctrl.proposals, ctrl.externalRuns, coworkTasks, coworkDetails]);

  const filtered = useMemo(
    () => (filter === "all" ? items : items.filter((i) => i.bucket === filter)),
    [items, filter],
  );

  useEffect(() => {
    if (filtered.length > 0 && (!leftUid || !filtered.some((i) => i.uid === leftUid))) {
      setLeftUid(filtered[0].uid);
    }
    if (filtered.length > 1 && (!rightUid || !filtered.some((i) => i.uid === rightUid) || rightUid === filtered[0].uid)) {
      setRightUid(filtered[1].uid);
    } else if (filtered.length <= 1) {
      setRightUid(null);
    }
  }, [filtered, leftUid, rightUid]);

  const leftItem = items.find((i) => i.uid === leftUid) ?? filtered[0] ?? null;
  const rightItem = splitMode
    ? items.find((i) => i.uid === rightUid && i.uid !== leftItem?.uid) ?? null
    : null;

  const counts = useMemo(
    () => ({
      all: items.length,
      needs_action: items.filter((i) => i.bucket === "needs_action").length,
      running: items.filter((i) => i.bucket === "running").length,
      completed: items.filter((i) => i.bucket === "completed").length,
    }),
    [items],
  );

  return (
    <div className="vw-agents-pane" data-testid="parallel-agents-pane">
      <div className="vw-pane-header">
        <div className="vw-seg" role="tablist" aria-label="Agent inbox filters">
          {(
            [
              ["all", `All (${counts.all})`],
              ["needs_action", `Needs action (${counts.needs_action})`],
              ["running", `Running (${counts.running})`],
              ["completed", `Completed (${counts.completed})`],
            ] as const
          ).map(([key, lbl]) => (
            <button
              key={key}
              type="button"
              className={`vw-seg-btn ${filter === key ? "active" : ""}`}
              onClick={() => setFilter(key)}
            >
              {lbl}
            </button>
          ))}
        </div>

        <button
          type="button"
          className={`vw-bar-btn ${splitMode ? "active" : ""}`}
          onClick={() => setSplitMode((v) => !v)}
          data-testid="toggle-split-grid-btn"
        >
          <Icon name="panel" size={13} />
          <span>{splitMode ? "2-pane split on" : "Single pane"}</span>
        </button>
      </div>

      {/* Quick parallel dispatch bar (Background Cowork or Sandboxed External CLI) */}
      <form
        className="vw-dispatch-bar"
        onSubmit={(e) => {
          e.preventDefault();
          if (!dispatchGoal.trim()) return;
          if (dispatchKind === "cowork_manual") {
            cowork?.onStart(dispatchGoal.trim(), "manual");
          } else if (dispatchKind === "cowork_auto") {
            cowork?.onStart(dispatchGoal.trim(), "skip");
          } else if (dispatchKind.startsWith("cli:")) {
            void ctrl.startExternalCli(dispatchKind.slice(4), dispatchGoal.trim());
          }
          setDispatchGoal("");
        }}
      >
        <select
          aria-label="Parallel agent runner"
          className="vw-select"
          value={dispatchKind}
          onChange={(e) => setDispatchKind(e.target.value)}
        >
          <option value="cowork_manual">Background agent (ask approval)</option>
          <option value="cowork_auto">Background agent (autonomous)</option>
          {ctrl.externalHarnesses.map((h) => (
            <option key={h.id} value={`cli:${h.id}`} disabled={!h.available}>
              {h.label} ({h.available ? "worktree sandbox" : "not installed"})
            </option>
          ))}
        </select>
        <input
          type="text"
          className="vw-input"
          aria-label="Parallel agent goal"
          placeholder="Dispatch a parallel background task or external CLI agent"
          value={dispatchGoal}
          onChange={(e) => setDispatchGoal(e.target.value)}
        />
        <button
          type="submit"
          className="vw-primary-btn compact"
          disabled={!dispatchGoal.trim()}
          data-testid="dispatch-parallel-agent-btn"
        >
          Dispatch
        </button>
      </form>

      {filtered.length === 0 ? (
        <div className="vw-empty-stage">
          <p>No agent sessions in this inbox view. Dispatch a parallel task above.</p>
        </div>
      ) : (
        <div className="vw-agents-layout">
          <aside className="vw-inbox-list" aria-label="Parallel sessions inbox">
            {filtered.map((item) => {
              const pinnedLeft = leftItem?.uid === item.uid;
              const pinnedRight = rightItem?.uid === item.uid;
              return (
                <div
                  key={item.uid}
                  className={`vw-inbox-card ${pinnedLeft || pinnedRight ? "selected" : ""}`}
                >
                  <button
                    type="button"
                    className="vw-inbox-card-select"
                    aria-pressed={pinnedLeft}
                    onClick={() => setLeftUid(item.uid)}
                  >
                    <div className="vw-inbox-card-top">
                      <span className={`vw-status-dot bucket-${item.bucket}`} />
                      <span className="vw-inbox-title">{item.title}</span>
                    </div>
                    <div className="vw-inbox-sub">{item.subtitle}</div>
                  </button>
                  <div className="vw-inbox-card-foot">
                    <span className="vw-tag">{item.statusLabel}</span>
                    {item.waitLabel && <span className="vw-tag warn">{item.waitLabel}</span>}
                    {splitMode && !pinnedLeft && (
                      <button
                        type="button"
                        className="vw-subtle-btn"
                        onClick={() => setRightUid(item.uid)}
                      >
                        Pin right
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </aside>

          <div className={`vw-monitor-grid ${splitMode && rightItem ? "two-col" : "one-col"}`} data-testid="agents-monitor-grid">
            {leftItem && (
              <AgentMonitorCard
                paneLabel="Pane A"
                item={leftItem}
                detail={leftItem.coworkTask ? coworkDetails[leftItem.coworkTask.id] : undefined}
                ctrl={ctrl}
                cowork={cowork}
              />
            )}
            {splitMode && rightItem && (
              <AgentMonitorCard
                paneLabel="Pane B"
                item={rightItem}
                detail={rightItem.coworkTask ? coworkDetails[rightItem.coworkTask.id] : undefined}
                ctrl={ctrl}
                cowork={cowork}
              />
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function AgentMonitorCard({
  paneLabel,
  item,
  detail,
  ctrl,
  cowork,
}: {
  paneLabel: string;
  item: UnifiedAgentItem;
  detail?: CoworkDetail;
  ctrl: CodeWorkspaceController;
  cowork?: CoworkBridgeProps;
}) {
  const replayed = useMemo(
    () => (detail ? replayEvents(detail.goal, detail.event_list) : null),
    [detail],
  );
  const pendingHitl = replayed?.pendingApproval;

  return (
    <section className="vw-monitor-card" aria-label={`${paneLabel}: ${item.title}`}>
      <header className="vw-monitor-head">
        <div>
          <span className="vw-monitor-pane-tag">{paneLabel}</span>
          <h4 className="vw-monitor-title">{item.title}</h4>
          <div className="vw-monitor-sub">{item.subtitle}</div>
        </div>
        <div className="vw-monitor-actions">
          {item.proposalId && (
            <button
              type="button"
              className="vw-primary-btn compact"
              onClick={() => {
                ctrl.setActiveProposalId(item.proposalId!);
                ctrl.setCenterMode("review");
              }}
            >
              Open in Review
            </button>
          )}
          {item.cliRun?.status === "running" && (
            <button
              type="button"
              className="vw-bar-btn compact"
              onClick={() => void ctrl.cancelExternalCli(item.cliRun!.id)}
            >
              Cancel CLI
            </button>
          )}
          {item.coworkTask?.status === "running" && cowork && (
            <button
              type="button"
              className="vw-bar-btn compact"
              onClick={() => cowork.onCancel(item.coworkTask!.id)}
            >
              Cancel
            </button>
          )}
        </div>
      </header>

      {pendingHitl && detail?.turn_id && cowork && (
        <div className="vw-hitl-box" role="alert">
          <div>
            <strong>Approval requested:</strong> <span className="vw-mono">{pendingHitl.name}</span>
          </div>
          <div className="vw-hitl-btns">
            <button
              type="button"
              className="vw-primary-btn compact"
              onClick={() =>
                cowork.onResolveApproval(pendingHitl.turnId, pendingHitl.toolCallId, "approve")
              }
            >
              Approve
            </button>
            <button
              type="button"
              className="vw-bar-btn compact"
              onClick={() =>
                cowork.onResolveApproval(pendingHitl.turnId, pendingHitl.toolCallId, "decline")
              }
            >
              Decline
            </button>
          </div>
        </div>
      )}

      <pre className="vw-monitor-stream">{item.outputPreview}</pre>
    </section>
  );
}
