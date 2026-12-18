import { memo, type ReactNode, useEffect, useRef, useState } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

import { downloadWorkspaceFile } from "../api/client";
import type { ProducedFile } from "../api/events";
import { openExternal } from "../platform";
import { type Attachment, parseAttachments } from "../state/attachments";
import { FileDiffCard } from "./FileDiffCard";
import { Icon } from "./Icon";
import { ImageZoom } from "./ImageZoom";
import { PlanCard } from "./PlanCard";
import { QuestionCard } from "./QuestionCard";
import { RetryModelMenu } from "./RetryModelMenu";
import { RewindMenu } from "./RewindMenu";
import { ToolTimeline } from "./ToolTimeline";
import {
  type ArtifactBlock,
  answerText,
  type AssistantMessage,
  type Block,
  type QuestionBlock,
  type ThinkingBlock,
  type ToolCard,
  type UserMessage,
} from "../state/transcript";

function UserBubbleImpl({
  msg,
  onEdit,
  onBranch,
}: {
  msg: UserMessage;
  onEdit?: (text: string) => void;
  onBranch?: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(msg.text);
  // Attached files travel inlined in the message text; render them back as compact
  // chips so a pasted file doesn't wall-of-text the transcript. Editing still edits
  // the raw wire text (attachments included).
  const { body, files } = parseAttachments(msg.text);

  if (editing) {
    return (
      <div className="msg user">
        <div className="bubble editing">
          <textarea value={draft} autoFocus rows={Math.min(8, draft.split("\n").length + 1)}
                    onChange={(e) => setDraft(e.target.value)} />
          <div className="edit-actions">
            <button onClick={() => { setDraft(msg.text); setEditing(false); }}>Cancel</button>
            <button className="primary"
                    onClick={() => { setEditing(false); if (draft.trim() && draft !== msg.text) onEdit?.(draft); }}>
              Save &amp; submit
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="msg user">
      {(msg.images?.length ?? 0) > 0 && (
        <div className="user-images">
          {msg.images!.map((src, i) => (
            <ImageZoom key={i} src={src} alt={`Attached image ${i + 1}`} className="user-image" />
          ))}
        </div>
      )}
      {files.length > 0 && (
        <div className="user-files">
          {files.map((f, i) => (
            <FileChip key={i} file={f} />
          ))}
        </div>
      )}
      {body && <div className="bubble" dir="auto">{body}</div>}
      {(onEdit || onBranch) && (
        <div className="user-actions">
          {onEdit && (
            <button className="msg-action user-edit" title="Edit message" aria-label="Edit message"
                    onClick={() => { setDraft(msg.text); setEditing(true); }}>
              <Icon name="pencil" size={13} />
            </button>
          )}
          {onBranch && (
            <button className="msg-action user-branch" title="Branch from here"
                    aria-label="Branch conversation from this message" onClick={onBranch}>
              <Icon name="branch" size={13} />
            </button>
          )}
        </div>
      )}
    </div>
  );
}

// Memoized so a streaming turn (which re-renders the whole transcript on every token)
// doesn't re-render every prior user bubble. The parent's onEdit is a fresh closure each
// render, so we compare only the data: the message identity and whether editing is
// offered. A retained onEdit closure stays correct — bubbles are keyed per conversation
// and its captured index is stable for an existing message.
export const UserBubble = memo(
  UserBubbleImpl,
  (a, b) => a.msg === b.msg && !!a.onEdit === !!b.onEdit && !!a.onBranch === !!b.onBranch,
);

// A pasted/attached file on a user turn: name + type badge, expandable to inspect
// the content that was sent.
function FileChip({ file }: { file: Attachment }) {
  const [open, setOpen] = useState(false);
  const ext = (file.name.split(".").pop() ?? "").toUpperCase();
  return (
    <div className="user-file">
      <button
        className="user-file-head"
        aria-expanded={open}
        title={open ? "Hide content" : "Show content"}
        onClick={() => setOpen((o) => !o)}
      >
        <span className="user-file-icon" aria-hidden="true"><Icon name="file" size={15} /></span>
        <span className="user-file-name">{file.name}</span>
        <span className="user-file-badge">{ext || "PASTED"}</span>
      </button>
      {open && <pre className="user-file-body">{file.content}</pre>}
    </div>
  );
}

function AssistantBubbleImpl({
  msg,
  isLast,
  busy,
  turnError,
  onRetry,
  onRetryWith,
  retryProvider,
  retryModel,
  onOpenArtifact,
  onAnswerQuestion,
  onSendFollowUp,
  onFeedback,
  onBranch,
  onRestoreCheckpoint,
}: {
  msg: AssistantMessage;
  isLast: boolean;
  busy: boolean;
  turnError?: string | null;
  onRetry?: () => void;
  onRetryWith?: (provider: string, model: string) => void;
  retryProvider?: string;
  retryModel?: string;
  onOpenArtifact?: (id: string) => void;
  onAnswerQuestion?: (id: string, text: string) => void;
  onSendFollowUp?: (prompt: string) => void;
  onFeedback?: () => void;
  onBranch?: () => void;
  // Harness rewind (RewindMenu): restores a workspace's files to their state before
  // this message. Takes the WORKSPACE id explicitly (msg.workspaceId, below) rather
  // than assuming "whatever's currently attached" — a message stays restorable to the
  // workspace its own turn ran under even after the user detaches or attaches a
  // different folder. Undefined entirely omits the capability (e.g. Cowork replay,
  // which has no restore endpoint to call).
  onRestoreCheckpoint?: (workspaceId: string, turnId: string, what: "files") => void;
}) {
  const answer = answerText(msg);
  const streaming = msg.blocks.some((b) => (b.kind === "answer" || b.kind === "thinking") && b.streaming);
  const hasToolBlocks = msg.blocks.some((b) => b.kind === "tool");
  const groupedBlocks = groupAssistantBlocks(msg.blocks);
  const hasPendingPlan = Boolean(msg.planItems?.some((p) => p.status !== "completed"));
  const hasToolError = msg.blocks.some((b) => b.kind === "tool" && b.status === "error");
  // Local, per-message feedback marker (visual only; nothing is sent anywhere).
  // A regenerated reply is new content, so streaming clears any prior vote.
  const [vote, setVote] = useState<"up" | "down" | null>(null);
  // "Regenerate with a different model" popover open state (last reply only).
  const [retryMenu, setRetryMenu] = useState(false);
  useEffect(() => {
    if (streaming) setVote(null);
  }, [streaming]);
  return (
    <div className="msg assistant">
      {groupedBlocks.map((item, i) =>
        item.kind === "tool_group" ? (
          <BuddyToolGroup key={`tg-${item.tools[0]?.id ?? i}`} tools={item.tools} />
        ) : (
          <BlockView
            key={i}
            block={item.block}
            busy={busy}
            onOpenArtifact={onOpenArtifact}
            onAnswerQuestion={onAnswerQuestion}
          />
        ),
      )}
      {/* Render standalone ToolTimeline only when tool_call events arrived without
          per-call ToolCard blocks — prevents duplicate 14-row logs in live turns. */}
      {!hasToolBlocks && msg.toolCalls && msg.toolCalls.length > 0 && (
        <ToolTimeline calls={msg.toolCalls} />
      )}
      {msg.fileDiffs?.map((d) => <FileDiffCard key={d.id} diff={d.diff} />)}
      {msg.planItems && msg.planItems.length > 0 && <PlanCard items={msg.planItems} />}
      {isLast && !busy && !streaming && onSendFollowUp && (hasPendingPlan || turnError || hasToolError) && (
        <div className="buddy-followup-bar" role="group" aria-label="Suggested next steps">
          {hasPendingPlan && (
            <>
              <button
                type="button"
                className="buddy-chip primary"
                onClick={() => onSendFollowUp("Proceed with the plan.")}
              >
                Proceed with plan
              </button>
              <button
                type="button"
                className="buddy-chip"
                onClick={() => onSendFollowUp("Execute the next step and pause for my review.")}
              >
                Go step by step
              </button>
            </>
          )}
          {(turnError || hasToolError) && (
            <button
              type="button"
              className="buddy-chip"
              onClick={() => onSendFollowUp("Continue from where you left off.")}
            >
              Continue where you left off
            </button>
          )}
        </div>
      )}
      {msg.checkpointTurnId && msg.workspaceId && onRestoreCheckpoint && (
        <RewindMenu
          turnId={msg.checkpointTurnId}
          onRestore={(turnId, what) => onRestoreCheckpoint(msg.workspaceId!, turnId, what)}
        />
      )}
      {!streaming && answer && (
        <div className={`msg-actions ${isLast ? "pinned" : ""}`}>
          <CopyButton getText={() => answer} />
          <button
            className={`msg-action ${vote === "up" ? "voted" : ""}`}
            title="Good response"
            aria-label="Good response"
            aria-pressed={vote === "up"}
            onClick={() => setVote((v) => (v === "up" ? null : "up"))}
          >
            <Icon name="thumb-up" size={14} />
          </button>
          <button
            className={`msg-action ${vote === "down" ? "voted" : ""}`}
            title="Bad response"
            aria-label="Bad response"
            aria-pressed={vote === "down"}
            onClick={() => {
              setVote((v) => (v === "down" ? null : "down"));
              onFeedback?.();
            }}
          >
            <Icon name="thumb-down" size={14} />
          </button>
          {isLast && onRetry && (
            <button className="msg-action" onClick={onRetry} disabled={busy}
                    title="Retry" aria-label="Regenerate response">
              <Icon name="retry" size={14} />
            </button>
          )}
          {isLast && onRetryWith && retryProvider && retryModel && (
            <span className="retry-with">
              <button className="msg-action retry-with-btn" disabled={busy}
                      title="Regenerate with a different model"
                      aria-label="Regenerate with a different model"
                      aria-haspopup="menu" aria-expanded={retryMenu}
                      onClick={() => setRetryMenu((o) => !o)}>
                <Icon name="chev-down" size={13} />
              </button>
              {retryMenu && (
                <RetryModelMenu
                  current={{ provider: retryProvider, model: retryModel }}
                  onPick={(p, m) => { setRetryMenu(false); onRetryWith(p, m); }}
                  onClose={() => setRetryMenu(false)}
                />
              )}
            </span>
          )}
          {onBranch && (
            <button className="msg-action" onClick={onBranch}
                    title="Branch from here" aria-label="Branch conversation from this message">
              <Icon name="branch" size={14} />
            </button>
          )}
        </div>
      )}
    </div>
  );
}

// Memoized on the data (message identity, isLast, busy). This is the big win: during
// streaming only the LAST message's `msg` changes reference, so earlier assistant
// bubbles — each an expensive Markdown re-parse — skip re-rendering entirely. The
// action callbacks are hook-stable or per-conversation-scoped, so ignoring their
// identity in the comparison is safe.
export const AssistantBubble = memo(
  AssistantBubbleImpl,
  (a, b) =>
    a.msg === b.msg &&
    a.isLast === b.isLast &&
    a.busy === b.busy &&
    a.turnError === b.turnError &&
    // Keep the "regenerate with…" menu's current-model marker fresh when the
    // conversation's model changes (primitives, so memoization still holds).
    a.retryProvider === b.retryProvider &&
    a.retryModel === b.retryModel,
);

function CopyButton({ getText }: { getText: () => string }) {
  const [copied, setCopied] = useState(false);
  function copy() {
    void navigator.clipboard?.writeText(getText());
    setCopied(true);
    setTimeout(() => setCopied(false), 1200);
  }
  return (
    <button className="msg-action" onClick={copy} title={copied ? "Copied" : "Copy"}
            aria-label={copied ? "Copied" : "Copy response"}>
      <Icon name={copied ? "check" : "copy"} size={14} />
    </button>
  );
}

const mdComponents: Components = {
  pre({ children }) {
    return <CodeBlock>{children}</CodeBlock>;
  },
};

function CodeBlock({ children }: { children?: ReactNode }) {
  const ref = useRef<HTMLPreElement>(null);
  const [copied, setCopied] = useState(false);
  function copy() {
    const text = ref.current?.innerText ?? "";
    void navigator.clipboard?.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 1200);
  }
  return (
    <div className="codeblock">
      <button className="code-copy" onClick={copy}>
        {copied ? "Copied" : "Copy"}
      </button>
      <pre ref={ref}>{children}</pre>
    </div>
  );
}

function BlockView({
  block,
  busy,
  onOpenArtifact,
  onAnswerQuestion,
}: {
  block: Block;
  busy: boolean;
  onOpenArtifact?: (id: string) => void;
  onAnswerQuestion?: (id: string, text: string) => void;
}) {
  if (block.kind === "thinking") return <Thinking block={block} />;
  if (block.kind === "tool") return <Tool block={block} />;
  if (block.kind === "artifact") return <ArtifactCard block={block} onOpen={onOpenArtifact} />;
  if (block.kind === "question")
    return <QuestionCard block={block as QuestionBlock} busy={busy} onSubmit={onAnswerQuestion ?? (() => {})} />;
  return (
    <div className="answer" dir="auto">
      <Markdown remarkPlugins={[remarkGfm]} components={mdComponents}>
        {block.text}
      </Markdown>
    </div>
  );
}

function ArtifactCard({ block, onOpen }: { block: ArtifactBlock; onOpen?: (id: string) => void }) {
  const { doc } = block;
  return (
    <button className="artifact-card" onClick={() => onOpen?.(doc.id)}>
      <span className="artifact-card-icon" aria-hidden="true">
        <Icon name="file" size={18} />
      </span>
      <span className="artifact-card-meta">
        <span className="artifact-card-title">{doc.title}</span>
        <span className="artifact-card-kind">
          {doc.kind}
          {doc.version > 1 ? ` · v${doc.version}` : ""}
        </span>
      </span>
      <span className="artifact-card-open">Open</span>
    </button>
  );
}

// Show at most this many characters of a finished thought before folding the rest
// behind "Show more" (streaming thoughts always show everything as they arrive).
const THINKING_FOLD = 700;

function Thinking({ block }: { block: ThinkingBlock }) {
  const [open, setOpen] = useState(block.streaming);
  const [showAll, setShowAll] = useState(false);
  const userToggled = useRef(false);
  useEffect(() => {
    // Auto-fold into Claude's calm "Thought for Xs ▸" line as soon as thinking completes,
    // unless the user manually toggled this thought open/closed.
    if (!userToggled.current) {
      setOpen(block.streaming);
    }
  }, [block.streaming]);
  const label = block.streaming ? "Thinking…" : `Thought${block.elapsed ? ` for ${block.elapsed}s` : ""}`;
  const long = !block.streaming && block.text.length > THINKING_FOLD;
  const text = long && !showAll ? block.text.slice(0, THINKING_FOLD).trimEnd() + "…" : block.text;
  return (
    <div className={`thinking ${block.streaming ? "streaming" : ""}`}>
      <button
        className="thinking-toggle"
        aria-expanded={open}
        onClick={() => {
          userToggled.current = true;
          setOpen((o) => !o);
        }}
      >
        <span className="thinking-ic" aria-hidden="true"><Icon name="clock" size={13} /></span>
        {label}
        <span className={`chev ${open ? "" : "chev-collapsed"}`} aria-hidden="true">
          <Icon name="chev-down" size={12} />
        </span>
      </button>
      {open && block.text && (
        <div className="thinking-body" dir="auto">
          {text}
          {long && (
            <button className="thinking-more" onClick={() => setShowAll((s) => !s)}>
              {showAll ? "Show less" : "Show more"}
            </button>
          )}
        </div>
      )}
    </div>
  );
}

type GroupedAssistantItem =
  | { kind: "single"; block: Block }
  | { kind: "tool_group"; tools: ToolCard[] };

function isRichOrInteractiveTool(b: ToolCard): boolean {
  return (
    b.status === "awaiting_approval" ||
    Boolean(b.authUrl && b.status === "running") ||
    Boolean(b.files && b.files.length > 0) ||
    Boolean(b.table) ||
    Boolean(b.sources && b.sources.length > 0)
  );
}

function groupAssistantBlocks(blocks: Block[]): GroupedAssistantItem[] {
  const out: GroupedAssistantItem[] = [];
  let run: ToolCard[] = [];
  const flush = () => {
    if (run.length > 0) {
      out.push({ kind: "tool_group", tools: run });
      run = [];
    }
  };
  for (const b of blocks) {
    if (b.kind === "tool" && !isRichOrInteractiveTool(b)) {
      // Skip empty/redundant task_plan tool cards since PlanCard already renders the plan cleanly.
      run.push(b);
    } else {
      flush();
      out.push({ kind: "single", block: b });
    }
  }
  flush();
  return out;
}

function extractToolTarget(t: ToolCard): string {
  if (!t.input) return t.summary || "";
  try {
    const parsed = JSON.parse(t.input) as Record<string, unknown>;
    const val =
      parsed.path ??
      parsed.file_path ??
      parsed.pattern ??
      parsed.query ??
      parsed.url ??
      parsed.command ??
      parsed.goal ??
      "";
    if (typeof val === "string" && val.trim()) {
      const clean = val.trim();
      return clean.length > 58 ? `${clean.slice(0, 55)}…` : clean;
    }
  } catch {
    /* non-JSON input */
  }
  return t.summary || "";
}

function summarizeBuddyTools(tools: ToolCard[]): { title: string; running: boolean; hasError: boolean } {
  const runningTool = [...tools].reverse().find((t) => t.status === "running");
  const hasError = tools.some((t) => t.status === "error");
  if (runningTool) {
    const target = extractToolTarget(runningTool);
    const shortTarget = target.includes("/") ? target.split("/").pop() || target : target;
    const base = runningTool.labelRunning || `Running ${runningTool.name}`;
    const title =
      shortTarget && !base.includes(shortTarget) ? `${base} · ${shortTarget}` : base;
    return { title, running: true, hasError };
  }
  if (tools.length === 1) {
    const only = tools[0];
    const target = extractToolTarget(only);
    const base = (only.labelDone || only.name).replace(/^Used\s+/i, "");
    const title = target && !base.includes(target) ? `${base} · ${target}` : base;
    return { title, running: false, hasError };
  }
  let reads = 0;
  let searches = 0;
  let edits = 0;
  let cmds = 0;
  let web = 0;
  let other = 0;
  for (const t of tools) {
    const n = t.name.toLowerCase();
    if (n.includes("read") || n.includes("view") || n === "list_dir" || n === "ls") reads += 1;
    else if (n.includes("grep") || n.includes("glob") || n.includes("find")) searches += 1;
    else if (n.includes("web_search") || n.includes("web_fetch") || n.includes("fetch")) web += 1;
    else if (n.includes("edit") || n.includes("write") || n.includes("patch")) edits += 1;
    else if (n.includes("bash") || n.includes("shell") || n.includes("terminal") || n.includes("exec")) cmds += 1;
    else if (n === "task_plan") continue;
    else other += 1;
  }
  const parts: string[] = [];
  if (reads > 0) parts.push(`Explored ${reads} ${reads === 1 ? "file" : "files"}`);
  if (searches > 0) parts.push(`${searches} ${searches === 1 ? "search" : "searches"}`);
  if (web > 0) parts.push(`${web} web ${web === 1 ? "lookup" : "lookups"}`);
  if (edits > 0) parts.push(`edited ${edits} ${edits === 1 ? "file" : "files"}`);
  if (cmds > 0) parts.push(`ran ${cmds} ${cmds === 1 ? "command" : "commands"}`);
  if (parts.length === 0 && other > 0) parts.push(`Completed ${other} ${other === 1 ? "step" : "steps"}`);
  if (parts.length === 0) parts.push(`Completed ${tools.length} steps`);
  const formatted = parts[0].charAt(0).toUpperCase() + parts[0].slice(1) + (parts.length > 1 ? `, ${parts.slice(1).join(", ")}` : "");
  return { title: formatted, running: false, hasError };
}

function BuddyToolGroup({ tools }: { tools: ToolCard[] }) {
  const { title, running, hasError } = summarizeBuddyTools(tools);
  const [expanded, setExpanded] = useState(false);
  const [openStepId, setOpenStepId] = useState<string | null>(null);
  const erroredTool = tools.find((t) => t.status === "error" && t.error);

  return (
    <div className={`buddy-activity ${running ? "is-running" : ""} ${hasError ? "has-error" : ""}`}>
      <button
        type="button"
        className="buddy-activity-head"
        aria-expanded={expanded}
        onClick={() => setExpanded((o) => !o)}
      >
        <span className={`buddy-activity-dot ${running ? "pulse" : hasError ? "err" : "done"}`} aria-hidden="true" />
        <span className="buddy-activity-title">{title}</span>
        {tools.length > 1 && (
          <span className="buddy-activity-count">{tools.length} steps</span>
        )}
        <span className={`chev ${expanded ? "" : "chev-collapsed"}`} aria-hidden="true">
          <Icon name="chev-down" size={12} />
        </span>
      </button>
      {!expanded && erroredTool?.error && (
        <div className="buddy-activity-err-inline">{erroredTool.error}</div>
      )}
      {expanded && (
        <div className="buddy-activity-list">
          {tools.map((t) => {
            const target = extractToolTarget(t);
            const stepOpen = openStepId === t.id;
            const hasPayload = Boolean(t.input || t.output || t.error);
            const stepLabel =
              t.status === "running"
                ? t.labelRunning || t.name
                : (t.labelDone || t.name).replace(/^Used\s+/i, "");
            return (
              <div key={t.id} className={`buddy-step status-${t.status}`}>
                <button
                  type="button"
                  className="buddy-step-row"
                  disabled={!hasPayload}
                  aria-expanded={hasPayload ? stepOpen : undefined}
                  onClick={() => hasPayload && setOpenStepId((cur) => (cur === t.id ? null : t.id))}
                >
                  <span className="buddy-step-glyph" aria-hidden="true">
                    {t.status === "running" ? "●" : t.status === "error" ? "✗" : "✓"}
                  </span>
                  <span className="buddy-step-name">{stepLabel}</span>
                  {target && <span className="buddy-step-target vw-mono">{target}</span>}
                  {hasPayload && (
                    <span className={`chev ${stepOpen ? "" : "chev-collapsed"}`} aria-hidden="true">
                      <Icon name="chev-down" size={11} />
                    </span>
                  )}
                </button>
                {stepOpen && (
                  <div className="buddy-step-detail">
                    {t.input && <pre className="tool-input">{t.input}</pre>}
                    {t.output && <pre className="tool-output">{t.output}</pre>}
                    {t.error && <div className="tool-error">{t.error}</div>}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

function Tool({ block }: { block: ToolCard }) {
  const label =
    block.status === "running"
      ? block.labelRunning
      : block.status === "awaiting_approval"
        ? `${block.labelRunning} — awaiting approval`
        : block.labelDone;
  return (
    <div className={`tool ${block.status}`}>
      <div className="tool-head">
        <span className="tool-name">{label}</span>
        {block.summary && <span className="tool-summary">{block.summary}</span>}
      </div>
      {block.input && <pre className="tool-input">{block.input}</pre>}
      {block.output && <pre className="tool-output">{block.output}</pre>}
      {block.authUrl && block.status === "running" && (
        <div className="tool-auth">
          <span className="tool-auth-msg">Complete sign-in in your browser, then this continues automatically.</span>
          <button className="tool-auth-open" onClick={() => void openExternal(block.authUrl!)}>
            <Icon name="cloud-up" size={13} /> Open sign-in
          </button>
        </div>
      )}
      {block.files && block.files.length > 0 && (
        <ProducedFiles files={block.files} project={block.filesProject} />
      )}
      {block.error && <div className="tool-error">{block.error}</div>}
      {block.table && <ResultTable columns={block.table.columns} rows={block.table.rows} />}
      {block.sources && block.sources.length > 0 && (
        <ul className="sources">
          {block.sources.map((s, i) => (
            <li key={i}>
              <a href={s.url} target="_blank" rel="noreferrer">
                {s.title || s.domain || s.url}
              </a>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// Human-readable byte size for a produced file chip.
function fmtSize(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

// The files a code_execution run wrote to the workspace, each with a Download button
// (authenticated blob fetch). The primary text file (e.g. the CSV) also opens as an
// artifact in the side panel; this list makes every output — including images — savable.
function ProducedFiles({ files, project }: { files: ProducedFile[]; project?: string }) {
  return (
    <div className="tool-files">
      <div className="tool-files-label">
        {files.length} file{files.length === 1 ? "" : "s"} produced
      </div>
      {files.map((f) => (
        <div className="tool-file" key={f.path}>
          <span className="tool-file-icon" aria-hidden="true">
            <Icon name="file" size={15} />
          </span>
          <span className="tool-file-name">{f.path}</span>
          <span className="tool-file-size">{fmtSize(f.size)}</span>
          <button
            className="tool-file-dl"
            title={`Download ${f.path}`}
            aria-label={`Download ${f.path}`}
            onClick={() => void downloadWorkspaceFile(f.path, project)}
          >
            <Icon name="download" size={14} />
          </button>
        </div>
      ))}
    </div>
  );
}

function ResultTable({ columns, rows }: { columns: string[]; rows: Record<string, unknown>[] }) {
  return (
    <div className="table-scroll">
      <table>
        <thead>
          <tr>
            {columns.map((c) => (
              <th key={c}>{c}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.slice(0, 50).map((r, i) => (
            <tr key={i}>
              {columns.map((c) => (
                <td key={c}>{String(r[c] ?? "")}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
