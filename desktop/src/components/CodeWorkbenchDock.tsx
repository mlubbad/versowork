import { useMemo, useState } from "react";

import type { WorkbenchProcess } from "../api/client";
import type { CodeWorkspaceController } from "./CodeWorkspace";
import { Icon } from "./Icon";

function isSafeLoopbackPreviewUrl(raw: string): boolean {
  try {
    const u = new URL(raw);
    return (
      (u.protocol === "http:" || u.protocol === "https:") &&
      (u.hostname === "127.0.0.1" || u.hostname === "localhost")
    );
  } catch {
    return false;
  }
}

export function CodeWorkbenchDock({ ctrl }: { ctrl: CodeWorkspaceController }) {
  const [termCmd, setTermCmd] = useState("");
  const [runBg, setRunBg] = useState(false);
  const [selectedProcId, setSelectedProcId] = useState<string | null>(null);
  const [urlInput, setUrlInput] = useState(ctrl.activePreviewUrl || "");
  const [iframeNonce, setIframeNonce] = useState(0);
  const [memPath, setMemPath] = useState("VERSOWORK.md");
  const [handoffGoal, setHandoffGoal] = useState("");

  const selectedProc: WorkbenchProcess | null = useMemo(() => {
    if (!ctrl.workbenchProcesses.length) return null;
    return (
      ctrl.workbenchProcesses.find((p) => p.id === selectedProcId) ??
      ctrl.workbenchProcesses[0] ??
      null
    );
  }, [ctrl.workbenchProcesses, selectedProcId]);

  const runningServersCount = useMemo(
    () =>
      ctrl.workbenchProcesses.filter((p) => p.kind === "dev_server" && p.status === "running")
        .length,
    [ctrl.workbenchProcesses],
  );

  const effectivePreviewUrl = ctrl.activePreviewUrl || urlInput.trim();
  const safePreview = isSafeLoopbackPreviewUrl(effectivePreviewUrl) ? effectivePreviewUrl : "";

  return (
    <section
      className="vw-workbench-dock"
      aria-label="Workspace workbench"
      data-testid="code-workbench-dock"
    >
      <div className="vw-workbench-head">
        <div className="vw-seg" role="tablist" aria-label="Workbench sections">
          <button
            type="button"
            role="tab"
            aria-selected={ctrl.workbenchTab === "terminal"}
            className={`vw-seg-btn ${ctrl.workbenchTab === "terminal" ? "active" : ""}`}
            onClick={() => ctrl.setWorkbenchTab("terminal")}
            data-testid="wb-tab-terminal"
          >
            Terminal
            {ctrl.workbenchProcesses.some((p) => p.kind === "terminal" && p.status === "running") && (
              <span className="vw-status-dot running" aria-hidden="true" />
            )}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={ctrl.workbenchTab === "preview"}
            className={`vw-seg-btn ${ctrl.workbenchTab === "preview" ? "active" : ""}`}
            onClick={() => ctrl.setWorkbenchTab("preview")}
            data-testid="wb-tab-preview"
          >
            Preview
            {runningServersCount > 0 && (
              <span className="vw-count-tag">{runningServersCount}</span>
            )}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={ctrl.workbenchTab === "tests"}
            className={`vw-seg-btn ${ctrl.workbenchTab === "tests" ? "active" : ""}`}
            onClick={() => ctrl.setWorkbenchTab("tests")}
            data-testid="wb-tab-tests"
          >
            Tests
            {ctrl.testRun && (
              <span className={`vw-status-dot ${ctrl.testRun.status}`} aria-hidden="true" />
            )}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={ctrl.workbenchTab === "memory"}
            className={`vw-seg-btn ${ctrl.workbenchTab === "memory" ? "active" : ""}`}
            onClick={() => ctrl.setWorkbenchTab("memory")}
            data-testid="wb-tab-memory"
          >
            Shield
            {ctrl.trustAudit && ctrl.trustAudit.status !== "clean" && (
              <span
                className={`vw-tag ${ctrl.trustAudit.status === "danger" ? "err" : "warn"}`}
              >
                {ctrl.trustAudit.findings.length}
              </span>
            )}
          </button>
        </div>

        <div className="vw-workbench-head-right">
          <kbd className="vw-kbd">⌘J</kbd>
          <button
            type="button"
            className="vw-subtle-btn"
            aria-label="Close test panel"
            onClick={() => ctrl.setTestDrawerOpen(false)}
          >
            <Icon name="x" size={13} />
          </button>
        </div>
      </div>

      {ctrl.workbenchTab === "terminal" && (
        <div className="vw-wb-body">
          <form
            className="vw-test-bar"
            onSubmit={(e) => {
              e.preventDefault();
              const c = termCmd.trim();
              if (!c) return;
              void ctrl
                .runWorkbenchCommand({
                  command: c,
                  kind: "terminal",
                  background: runBg,
                })
                .then((proc) => {
                  if (proc) {
                    setSelectedProcId(proc.id);
                    setTermCmd("");
                  }
                });
            }}
          >
            <input
              type="text"
              className="vw-input vw-test-cmd"
              aria-label="Workspace terminal command"
              placeholder="Run shell command in repository (or type ! <cmd> in composer)"
              value={termCmd}
              onChange={(e) => setTermCmd(e.target.value)}
            />
            <label className="vw-check-inline">
              <input
                type="checkbox"
                checked={runBg}
                onChange={(e) => setRunBg(e.target.checked)}
              />
              <span>Background</span>
            </label>
            <button
              type="submit"
              className="vw-primary-btn compact"
              disabled={!termCmd.trim()}
              data-testid="run-terminal-cmd-btn"
            >
              Run
            </button>
            {selectedProc && selectedProc.status === "running" && (
              <button
                type="button"
                className="vw-danger-btn"
                onClick={() => void ctrl.stopWorkbenchProcess(selectedProc.id)}
                data-testid="stop-terminal-proc-btn"
              >
                Stop
              </button>
            )}
            {selectedProc && (selectedProc.stdout || selectedProc.stderr) && (
              <button
                type="button"
                className="vw-bar-btn compact"
                onClick={() =>
                  ctrl.attachOutputAsContext(
                    selectedProc.command.slice(0, 32),
                    `${selectedProc.stdout || ""}\n${selectedProc.stderr || ""}`,
                  )
                }
                data-testid="attach-terminal-output-btn"
              >
                Attach output
              </button>
            )}
          </form>

          {ctrl.workbenchProcesses.length > 0 && (
            <div className="vw-proc-chips" role="list" aria-label="Recent workspace processes">
              {ctrl.workbenchProcesses.slice(0, 8).map((p) => (
                <button
                  key={p.id}
                  type="button"
                  className={`vw-review-file-chip ${selectedProc?.id === p.id ? "active" : ""}`}
                  onClick={() => setSelectedProcId(p.id)}
                >
                  <span className={`vw-status-dot ${p.status}`} aria-hidden="true" />
                  <bdi className="vw-bidi-ltr vw-mono">{p.label || p.command.slice(0, 28)}</bdi>
                  {p.exit_code !== null && <span className="vw-muted-num">exit {p.exit_code}</span>}
                </button>
              ))}
            </div>
          )}

          {selectedProc ? (
            <pre className="vw-test-output" data-testid="terminal-proc-output">
              {`$ ${selectedProc.command} (pid ${selectedProc.pid} · ${selectedProc.status} · ${selectedProc.duration_ms}ms)\n` +
                ((selectedProc.stdout || "") +
                  (selectedProc.stderr ? `\n${selectedProc.stderr}` : "") ||
                  (selectedProc.status === "running" ? "Running…" : "(no output)"))}
            </pre>
          ) : (
            <div className="vw-empty-note">
              Execute git, build, or diagnostic commands directly inside the active workspace or worktree.
            </div>
          )}
        </div>
      )}

      {ctrl.workbenchTab === "preview" && (
        <div className="vw-wb-body">
          <div className="vw-test-bar">
            {ctrl.devServerPresets.map((preset) => (
              <button
                key={preset.id}
                type="button"
                className="vw-bar-btn compact"
                onClick={() =>
                  void ctrl
                    .runWorkbenchCommand({
                      command: preset.command,
                      kind: "dev_server",
                      label: preset.name,
                      expectedPort: preset.expected_port,
                      background: true,
                    })
                    .then((proc) => {
                      if (proc) {
                        setSelectedProcId(proc.id);
                        if (proc.preview_url) setUrlInput(proc.preview_url);
                      }
                    })
                }
                data-testid={`start-preset-${preset.id}`}
              >
                <Icon name="arrow-right" size={12} />
                <span>Start {preset.name}</span>
                {preset.expected_port && <span className="vw-muted-num">:{preset.expected_port}</span>}
              </button>
            ))}

            <form
              className="vw-inline-form"
              style={{ flex: 1 }}
              onSubmit={(e) => {
                e.preventDefault();
                if (isSafeLoopbackPreviewUrl(urlInput.trim())) {
                  ctrl.setActivePreviewUrl(urlInput.trim());
                  setIframeNonce((n) => n + 1);
                } else {
                  ctrl.setNotice({
                    kind: "warn",
                    text: "Live Preview accepts local loopback URLs only (http://127.0.0.1:<port> or http://localhost:<port>).",
                  });
                }
              }}
            >
              <input
                type="text"
                className="vw-input compact"
                aria-label="Local dev server preview URL"
                placeholder="http://127.0.0.1:5173/"
                value={urlInput || ctrl.activePreviewUrl}
                onChange={(e) => setUrlInput(e.target.value)}
              />
              <button type="submit" className="vw-bar-btn compact" data-testid="open-preview-url-btn">
                Open
              </button>
              {safePreview && (
                <button
                  type="button"
                  className="vw-subtle-btn"
                  aria-label="Reload preview"
                  onClick={() => setIframeNonce((n) => n + 1)}
                >
                  <Icon name="retry" size={13} />
                </button>
              )}
            </form>
          </div>

          <div className="vw-preview-split">
            <div className="vw-preview-logs">
              {ctrl.workbenchProcesses
                .filter((p) => p.kind === "dev_server")
                .slice(0, 4)
                .map((srv) => (
                  <div key={srv.id} className="vw-srv-card">
                    <div className="vw-srv-head">
                      <span className={`vw-status-dot ${srv.status}`} />
                      <bdi className="vw-bidi-ltr vw-mono">{srv.label}</bdi>
                      {srv.detected_port && (
                        <button
                          type="button"
                          className="vw-subtle-btn"
                          onClick={() => {
                            const u = `http://127.0.0.1:${srv.detected_port}/`;
                            setUrlInput(u);
                            ctrl.setActivePreviewUrl(u);
                          }}
                        >
                          :{srv.detected_port}
                        </button>
                      )}
                      {srv.status === "running" && (
                        <button
                          type="button"
                          className="vw-bar-btn compact danger"
                          onClick={() => void ctrl.stopWorkbenchProcess(srv.id)}
                          data-testid={`stop-srv-${srv.id}`}
                        >
                          Stop
                        </button>
                      )}
                      {(srv.stdout || srv.stderr) && (
                        <button
                          type="button"
                          className="vw-subtle-btn"
                          onClick={() =>
                            ctrl.attachOutputAsContext(
                              srv.label,
                              `${srv.stdout || ""}\n${srv.stderr || ""}`,
                            )
                          }
                        >
                          Attach logs
                        </button>
                      )}
                    </div>
                    <pre className="vw-srv-log-pre">
                      {((srv.stdout || "") + (srv.stderr ? `\n${srv.stderr}` : "")).slice(-1200) ||
                        "Starting server…"}
                    </pre>
                  </div>
                ))}
              {ctrl.workbenchProcesses.filter((p) => p.kind === "dev_server").length === 0 && (
                <div className="vw-empty-note">
                  {ctrl.devServerPresets.length > 0
                    ? "Select a discovered dev server above or start one from Terminal."
                    : "No launch.json or package.json dev script detected yet; enter a localhost URL to preview."}
                </div>
              )}
            </div>

            <div className="vw-preview-frame-box">
              {safePreview ? (
                <iframe
                  key={`${safePreview}:${iframeNonce}`}
                  src={safePreview}
                  title="Local dev server preview"
                  className="vw-preview-iframe"
                  sandbox="allow-scripts allow-forms allow-same-origin"
                />
              ) : (
                <div className="vw-empty-note">
                  Live localhost preview ready. Start a dev server or open{" "}
                  <bdi className="vw-bidi-ltr">http://127.0.0.1:&lt;port&gt;</bdi>.
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {ctrl.workbenchTab === "tests" && (
        <div className="vw-wb-body">
          <div className="vw-test-bar">
            <input
              type="text"
              className="vw-input vw-test-cmd"
              aria-label="Test command"
              placeholder="Auto-detect workspace test command"
              value={ctrl.testCommand}
              onChange={(e) => ctrl.setTestCommand(e.target.value)}
            />
            {ctrl.testRun?.status === "running" ? (
              <button
                type="button"
                className="vw-danger-btn"
                onClick={() => void ctrl.cancelActiveTestRun()}
                data-testid="cancel-tests-btn"
              >
                Cancel
              </button>
            ) : (
              <button
                type="button"
                className="vw-primary-btn"
                onClick={() => void ctrl.startTestRun()}
                data-testid="run-tests-btn"
              >
                Run tests
              </button>
            )}
            {ctrl.testRun && (
              <>
                <span className={`vw-test-summary status-${ctrl.testRun.status}`}>
                  {ctrl.testRun.status}
                  {ctrl.testRun.exit_code !== null ? ` · exit ${ctrl.testRun.exit_code}` : ""}
                  {` · ${ctrl.testRun.duration_ms}ms`}
                  {ctrl.testRun.mode === "worktree" ? " · worktree" : ""}
                </span>
                {(ctrl.testRun.stdout || ctrl.testRun.stderr) && (
                  <button
                    type="button"
                    className="vw-bar-btn compact"
                    onClick={() =>
                      ctrl.attachOutputAsContext(
                        "test_run",
                        `${ctrl.testRun?.stdout || ""}\n${ctrl.testRun?.stderr || ""}`,
                      )
                    }
                    data-testid="attach-test-output-btn"
                  >
                    Attach to prompt
                  </button>
                )}
              </>
            )}
          </div>
          {ctrl.testRun && (
            <pre className="vw-test-output" data-testid="test-runner-output">
              {(ctrl.testRun.stdout || "") +
                (ctrl.testRun.stderr ? `\n${ctrl.testRun.stderr}` : "") ||
                (ctrl.testRun.status === "running" ? "Running…" : "No output.")}
            </pre>
          )}
        </div>
      )}

      {ctrl.workbenchTab === "memory" && (
        <div className="vw-wb-body">
          <div className="vw-test-bar">
            <span
              className={`vw-gate-chip ${
                ctrl.trustAudit?.status === "danger"
                  ? "err"
                  : ctrl.trustAudit?.status === "warn"
                    ? "warn"
                    : "ok"
              }`}
              data-testid="repo-trust-status"
            >
              <Icon name="shield" size={12} />{" "}
              Repo Shield: {ctrl.trustAudit?.status ?? "scanning"} (
              {ctrl.trustAudit?.findings.length ?? 0} finding
              {(ctrl.trustAudit?.findings.length ?? 0) === 1 ? "" : "s"})
            </span>

            <select
              aria-label="Project memory file target"
              className="vw-select compact"
              value={memPath}
              onChange={(e) => setMemPath(e.target.value)}
            >
              <option value="VERSOWORK.md">VERSOWORK.md</option>
              <option value="CLAUDE.md">CLAUDE.md</option>
              <option value="AGENTS.md">AGENTS.md</option>
            </select>
            <button
              type="button"
              className="vw-bar-btn compact"
              onClick={() => void ctrl.initOrSaveMemory(memPath, null)}
              data-testid="init-project-memory-btn"
            >
              /init {memPath}
            </button>

            <input
              type="text"
              className="vw-input compact"
              aria-label="Session handoff summary note"
              placeholder="Optional handoff note for next session"
              value={handoffGoal}
              onChange={(e) => setHandoffGoal(e.target.value)}
            />
            <button
              type="button"
              className="vw-primary-btn compact"
              onClick={() => void ctrl.generateHandoff(handoffGoal, "")}
              data-testid="generate-handoff-btn"
            >
              /handoff
            </button>
          </div>

          {ctrl.trustAudit && ctrl.trustAudit.findings.length > 0 && (
            <div className="vw-trust-findings" role="alert" data-testid="repo-trust-findings">
              {ctrl.trustAudit.findings.map((f, idx) => (
                <div key={`${f.file}:${f.rule}:${idx}`} className={`vw-trust-row sev-${f.severity}`}>
                  <span className={`vw-tag ${f.severity === "danger" ? "err" : "warn"}`}>
                    {f.severity}
                  </span>
                  <bdi className="vw-bidi-ltr vw-mono">{f.file}</bdi>
                  <span>{f.detail}</span>
                </div>
              ))}
            </div>
          )}

          <div className="vw-memory-split">
            <div className="vw-memory-col">
              {ctrl.trustAudit?.memory_files.length ? (
                ctrl.trustAudit.memory_files.map((mf) => (
                  <div key={mf.path} className="vw-srv-card">
                    <div className="vw-srv-head">
                      <bdi className="vw-bidi-ltr vw-mono">{mf.path}</bdi>
                      <span className="vw-muted-num">{mf.lines} lines</span>
                      {mf.poisoned ? (
                        <span className="vw-tag err">Blocked: Prompt Injection</span>
                      ) : (
                        <span className="vw-tag status-applied">Verified clean</span>
                      )}
                      <button
                        type="button"
                        className="vw-subtle-btn"
                        onClick={() => void ctrl.openFile(mf.path)}
                      >
                        Open in Monaco
                      </button>
                    </div>
                    <pre className="vw-srv-log-pre">{mf.preview}</pre>
                  </div>
                ))
              ) : (
                <div className="vw-empty-note">
                  No VERSOWORK.md, CLAUDE.md, or AGENTS.md found yet. Click /init above to generate one.
                </div>
              )}
            </div>
            {ctrl.handoffMarkdown && (
              <div className="vw-memory-col">
                <div className="vw-srv-card">
                  <div className="vw-srv-head">
                    <bdi className="vw-bidi-ltr vw-mono">.versowork/HANDOFF.md</bdi>
                    <button
                      type="button"
                      className="vw-subtle-btn"
                      onClick={() => void ctrl.openFile(".versowork/HANDOFF.md")}
                    >
                      Open in Monaco
                    </button>
                  </div>
                  <pre className="vw-srv-log-pre" data-testid="handoff-preview-output">
                    {ctrl.handoffMarkdown}
                  </pre>
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </section>
  );
}

export function BtwSideChatDrawer({ ctrl }: { ctrl: CodeWorkspaceController }) {
  const [q, setQ] = useState("");
  if (!ctrl.btwOpen) return null;

  return (
    <section
      className="vw-btw-drawer"
      aria-label="Ephemeral side question (/btw)"
      data-testid="btw-side-drawer"
    >
      <div className="vw-wt-drawer-head">
        <div className="vw-wt-title-group">
          <Icon name="bulb" size={14} />
          <span className="vw-wt-title">Side question (/btw · ephemeral, read-only)</span>
          {ctrl.activeBuffer && (
            <span className="vw-tag">
              Context: <bdi className="vw-bidi-ltr">{ctrl.activeBuffer.path}</bdi>
            </span>
          )}
        </div>
        <button
          type="button"
          className="vw-subtle-btn"
          aria-label="Close side question panel"
          onClick={() => ctrl.setBtwOpen(false)}
        >
          <Icon name="x" size={13} />
        </button>
      </div>

      <div className="vw-btw-history">
        {ctrl.btwTurns.map((t, i) => (
          <div key={i} className="vw-btw-turn">
            <div className="vw-btw-q">{t.q}</div>
            <div className="vw-btw-a">{t.a || (ctrl.btwBusy ? "Thinking…" : "")}</div>
          </div>
        ))}
        {ctrl.btwTurns.length === 0 && (
          <div className="vw-empty-note">
            Ask a quick side question about the open file without adding turns to your main coding session.
          </div>
        )}
      </div>

      <form
        className="vw-inline-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (!q.trim() || ctrl.btwBusy) return;
          ctrl.askBtwSideQuestion(q);
          setQ("");
        }}
      >
        <input
          type="text"
          className="vw-input compact"
          aria-label="Side question input"
          placeholder="Ask a quick read-only question about this code…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        <button
          type="submit"
          className="vw-primary-btn compact"
          disabled={!q.trim() || ctrl.btwBusy}
          data-testid="send-btw-btn"
        >
          {ctrl.btwBusy ? "Asking…" : "Ask /btw"}
        </button>
      </form>
    </section>
  );
}
