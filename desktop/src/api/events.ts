// The backend's SSE event vocabulary (frozen wire contract, mirrored from
// ocd_core/agent.py). The client renders these 1:1; do not diverge from the backend.

export type Scope = "answer" | "think";

export type AgentEvent =
  | { type: "turn_start"; turn_id: string }
  | { type: "think_open"; phase: string }
  | { type: "think_close"; elapsed: number }
  | { type: "answer_open" }
  | { type: "answer_to_think"; phase: string; elapsed: number }
  | { type: "delta"; scope: Scope; text: string }
  | {
      type: "tool";
      id: string;
      name: string;
      input: string;
      label_running: string;
      label_done: string;
      icon: string;
    }
  | { type: "tool_result"; id: string; name: string; summary: string }
  | { type: "tool_error"; id: string; name: string; text: string }
  // Live stdout/stderr from a code_execution run (streamed as the process prints).
  | { type: "tool_output_delta"; id: string; stream: "stdout" | "stderr"; text: string }
  // A sign-in URL from the `authenticate` tool — the client opens it in a browser
  // so the user can consent; the tool blocks until they finish.
  | { type: "auth_url"; id: string; provider: string; url: string }
  // Implicit Chat -> Cowork escalation (`delegate_to_cowork` tool): tells the desktop
  // shell to switch into Cowork and open the newly started background task.
  | { type: "cowork_started"; id: string; task_id: string; title: string; approval: string }
  // Files a code_execution run produced (saved in the workspace, downloadable).
  | { type: "files"; id: string; project: string; items: ProducedFile[] }
  | {
      type: "table";
      id: string;
      columns: string[];
      rows: Record<string, unknown>[];
      total: number;
      bytes: number;
    }
  | { type: "sources"; id: string; items: Source[] }
  // kind/title may be "" on a live-streamed update (the client keeps the existing values).
  | { type: "artifact_open"; id: string; title: string; kind: ArtifactKind | ""; language: string }
  | { type: "artifact_delta"; id: string; text: string }
  | { type: "artifact_close"; id: string; version: number }
  | { type: "approval_required"; turn_id: string; id: string; name: string; input: string }
  // A structured clarifying question the agent asks mid-turn; the UI renders an
  // inline card and the user's answer is posted as the next turn (contract §5.1).
  | { type: "question"; id: string; questions: QuestionSpec[] }
  | {
      type: "usage";
      model: string;
      context_tokens: number;
      output_tokens: number;
      context_limit: number;
      context_pct: number;
      cost_usd: number | null;
    }
  // Harness workspace tools (read_file/edit_file/write_file/glob/grep/task_plan) surface
  // a dedicated tool_call marker for the desktop timeline, alongside the generic
  // tool_result every tool already emits.
  | { type: "tool_call"; id: string; name: string; ok: boolean }
  // A unified diff for an edit_file call (write_file has no "before" to diff against).
  | { type: "file_diff"; id: string; diff: string }
  // The task_plan tool's full current plan state (replaces, not appends).
  | { type: "plan_update"; items: PlanItem[] }
  // A per-turn file checkpoint was captured -- turn_id is the restore point's id.
  | { type: "checkpoint"; turn_id: string }
  // A staged multi-file / per-hunk patch proposal produced by `propose_patch`.
  | { type: "patch_proposed"; proposal: PatchProposal }
  // The turn's workspace_id didn't resolve (unknown/stale) -- the turn continues without
  // folder access; the client renders this as a dismissible notice near the composer.
  | { type: "workspace_detached"; workspace_id: string; text: string }
  | { type: "error"; text: string }
  | { type: "done" };

// One task_plan item (plan_update event / PlanCard). `status` is a free-form string from
// the tool (e.g. "pending" | "in_progress" | "completed") -- kept loose here to match the
// backend's plan_tool contract without duplicating its enum on the wire type.
export interface PlanItem {
  id: number;
  subject: string;
  status: string;
  depends_on?: number[];
}

export interface Usage {
  model: string;
  context_tokens: number;
  output_tokens: number;
  context_limit: number;
  context_pct: number;
  cost_usd: number | null;
}

export interface QuestionSpec {
  title: string;
  options: string[];
  allow_other?: boolean;
}

export interface Source {
  title?: string;
  url?: string;
  snippet?: string;
  domain?: string;
  favicon?: string;
}

// A file produced by a code_execution run. `kind` is a display hint ("csv", "image",
// "code", "binary"…); `path` is workspace-relative.
export interface ProducedFile {
  path: string;
  size: number;
  kind: string;
}

export type ArtifactKind = "html" | "react" | "svg" | "mermaid" | "code" | "markdown" | "csv";

export interface PatchHunk {
  id: string;
  header: string;
  old_start: number;
  old_count: number;
  new_start: number;
  new_count: number;
  old_lines: string[];
  new_lines: string[];
  diff_text: string;
  stale?: boolean;
}

export interface PatchProposalFile {
  file_id: string;
  op: "modify" | "create" | "delete" | "rename";
  path: string;
  new_path?: string | null;
  protected?: boolean;
  base_sha256: string;
  current_sha256?: string;
  base_content: string;
  proposed_content: string;
  stale?: boolean;
  stale_reason?: string;
  hunks: PatchHunk[];
}

export interface ProposalReviewComment {
  id: string;
  proposal_id: string;
  file_path: string;
  hunk_id: string;
  hunk_header: string;
  line_hint: number;
  body: string;
  created_at: number;
}

export interface PatchProposal {
  id: string;
  workspace_id: string;
  workspace_root: string;
  turn_id: string;
  session_id?: string | null;
  summary: string;
  status: "pending" | "applied" | "declined";
  created_at: number;
  checkpoint_id?: string | null;
  has_stale?: boolean;
  files: PatchProposalFile[];
  comments?: ProposalReviewComment[];
}
