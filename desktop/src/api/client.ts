// Typed REST + SSE client for the FastAPI backend. The single seam between the UI
// and the backend; no domain logic lives here.

import { fetchEventSource } from "@microsoft/fetch-event-source";

import type { AgentEvent, PatchProposal } from "./events";

// API base resolution, in precedence order:
//   1. VITE_API_BASE — an explicit build-time override.
//   2. Running inside the Tauri shell → the bundled backend on loopback. (A packaged
//      static build has no Vite dev-proxy, so "/api" is unreachable there — this is
//      what makes the shipped app able to reach its own sidecar.)
//   3. Web dev → "/api", which the Vite dev server proxies to the backend.
function tauriApiBase(): string | null {
  if (typeof window === "undefined") return null;
  const w = window as unknown as { __TAURI__?: unknown; __TAURI_INTERNALS__?: unknown };
  return w.__TAURI__ || "__TAURI_INTERNALS__" in w ? "http://127.0.0.1:18410" : null;
}
const BASE = (import.meta.env?.VITE_API_BASE as string | undefined) ?? tauriApiBase() ?? "/api";

// Whether we're running inside the Tauri desktop shell (which owns the backend sidecar's
// lifecycle). The backend-health banner only applies here — on the web the backend runs
// separately and isn't ours to watch/restart.
export function isTauriShell(): boolean {
  return tauriApiBase() !== null;
}

// The per-launch local API token the shell injects into the webview (window
// .__OCD_API_TOKEN__). Sent as X-OCD-Token so the loopback backend can tell the app
// apart from a web page probing the port. Absent in dev → no header, no enforcement.
// Also resolves lazily via Tauri IPC (`get_api_token`) so a Cmd+R reload or early
// WKWebView navigation race never drops X-OCD-Token.
const SHELL_BOOT_TS = Date.now();
const COLD_BOOT_RETRY_WINDOW_MS = 30_000;
let tokenHydratePromise: Promise<string | null> | null = null;

function localApiToken(): string | null {
  if (typeof window === "undefined") return null;
  const t = (window as unknown as { __OCD_API_TOKEN__?: unknown }).__OCD_API_TOKEN__;
  return typeof t === "string" && t ? t : null;
}

async function resolveLocalApiToken(): Promise<string | null> {
  const existing = localApiToken();
  if (existing) return existing;
  if (!isTauriShell() || typeof window === "undefined") return null;
  const internals = (
    window as unknown as {
      __TAURI_INTERNALS__?: { invoke?: (cmd: string) => Promise<unknown> };
    }
  ).__TAURI_INTERNALS__;
  if (typeof internals?.invoke !== "function") return null;
  if (!tokenHydratePromise) {
    tokenHydratePromise = internals
      .invoke("get_api_token")
      .then((res) => {
        if (typeof res === "string" && res) {
          (window as unknown as { __OCD_API_TOKEN__?: string }).__OCD_API_TOKEN__ = res;
          return res;
        }
        return null;
      })
      .catch(() => null)
      .finally(() => {
        tokenHydratePromise = null;
      });
  }
  return tokenHydratePromise;
}

let token: string | null = null;
export function setToken(t: string | null): void {
  token = t;
}

function authHeaders(extra?: Record<string, string>, resolvedLocalToken?: string | null): Record<string, string> {
  const h: Record<string, string> = { ...(extra ?? {}) };
  if (token) h["Authorization"] = `Bearer ${token}`;
  const lt = resolvedLocalToken ?? localApiToken();
  if (lt) h["X-OCD-Token"] = lt;
  return h;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public detail: string,
  ) {
    super(`${status}: ${detail}`);
  }
}

// Detect transient browser/WKWebView socket or connection-refused errors (`TypeError: Load failed`
// in Safari/WKWebView, `Failed to fetch` in Chromium, `NetworkError` in Firefox).
export function isNetworkLoadError(e: unknown): boolean {
  if (!(e instanceof Error)) return false;
  if (e instanceof ApiError) return false;
  const msg = `${e.name} ${e.message}`.toLowerCase();
  return (
    msg.includes("load failed") ||
    msg.includes("failed to fetch") ||
    msg.includes("networkerror") ||
    msg.includes("network request failed")
  );
}

// Human-clear error formatter so raw developer exceptions (`TypeError: Load failed`)
// are never rendered directly into UI text nodes.
export function formatApiError(
  e: unknown,
  fallback = "Couldn't reach the local workspace service.",
): string {
  if (isNetworkLoadError(e)) {
    return "Local workspace service is reconnecting. Try again in a moment.";
  }
  if (e instanceof ApiError) {
    if (e.status === 401) {
      return "Session token out of sync with the local service. Click Retry to reconnect.";
    }
    return e.detail || fallback;
  }
  if (e instanceof Error && e.message) {
    return e.message;
  }
  return fallback;
}

// A hung request (backend deadlocked, connection stalled) would otherwise leave the UI
// spinner spinning forever. Bound every JSON REST call with a generous deadline — the
// SSE agent turn (streamTurn) and multipart uploads are separate paths, so nothing slow-
// but-legitimate rides through here; the ceiling only trips on a genuine hang.
const REQUEST_TIMEOUT_MS = 120_000;

async function request<T>(method: string, path: string, body?: unknown,
                          timeoutMs = REQUEST_TIMEOUT_MS): Promise<T> {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  let localTok = await resolveLocalApiToken();
  const inShellProd = isTauriShell() && import.meta.env?.MODE !== "test";
  const canRetryGet = method === "GET" && inShellProd;
  let attempt = 0;
  let retriedAuth = false;
  try {
    // 1. During Tauri cold boot (~2-13s while PyInstaller unpacks), retry GETs across the
    //    30s startup window.
    // 2. Anytime after boot, retry idempotent GETs up to 2 fast attempts (200ms, 500ms)
    //    so a half-closed uvicorn keep-alive loopback socket in WKWebView never leaks
    //    `TypeError: Load failed` into the UI.
    for (;;) {
      let resp: Response;
      try {
        resp = await fetch(BASE + path, {
          method,
          headers: authHeaders(
            body !== undefined ? { "Content-Type": "application/json" } : undefined,
            localTok,
          ),
          body: body !== undefined ? JSON.stringify(body) : undefined,
          signal: ctrl.signal,
        });
      } catch (netErr) {
        const inColdBoot = Date.now() - SHELL_BOOT_TS < COLD_BOOT_RETRY_WINDOW_MS;
        const maxFastRetries = inColdBoot ? 40 : 2;
        if (!ctrl.signal.aborted && canRetryGet && attempt < maxFastRetries) {
          attempt += 1;
          const delay = inColdBoot
            ? Math.min(2000, 350 + attempt * 300)
            : attempt * 250;
          await new Promise((r) => setTimeout(r, delay));
          continue;
        }
        throw netErr;
      }
      if (resp.status === 401 && inShellProd && !retriedAuth) {
        retriedAuth = true;
        (window as unknown as { __OCD_API_TOKEN__?: string }).__OCD_API_TOKEN__ = undefined;
        localTok = await resolveLocalApiToken();
        if (localTok) continue;
      }
      if (!resp.ok) {
        let detail = resp.statusText;
        try {
          detail = (await resp.json())?.detail ?? detail;
        } catch {
          /* keep statusText */
        }
        throw new ApiError(resp.status, detail);
      }
      return (await resp.json()) as T;
    }
  } catch (e) {
    // Turn an abort (our own deadline) into a clear, typed error instead of a bare
    // DOMException the callers don't know how to render.
    if (ctrl.signal.aborted) throw new ApiError(408, `request timed out after ${timeoutMs}ms`);
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

export const api = {
  get: <T>(p: string) => request<T>("GET", p),
  post: <T>(p: string, body?: unknown) => request<T>("POST", p, body),
  put: <T>(p: string, body?: unknown) => request<T>("PUT", p, body),
  patch: <T>(p: string, body?: unknown) => request<T>("PATCH", p, body),
  del: <T>(p: string) => request<T>("DELETE", p),
};

// Liveness probe for the backend sidecar. Hits /healthz (exempt from the token gate),
// with a short timeout, and returns a boolean instead of throwing so a polling caller
// stays trivial. Used by the "backend unreachable" banner while the shell auto-restarts.
export async function checkBackendHealth(timeoutMs = 4000): Promise<boolean> {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const resp = await fetch(BASE + "/healthz", { signal: ctrl.signal });
    return resp.ok;
  } catch {
    return false;
  } finally {
    clearTimeout(t);
  }
}

export async function restartLocalBackend(): Promise<boolean> {
  if (isTauriShell() && typeof window !== "undefined") {
    const internals = (
      window as unknown as {
        __TAURI_INTERNALS__?: { invoke?: (cmd: string) => Promise<unknown> };
      }
    ).__TAURI_INTERNALS__;
    if (typeof internals?.invoke === "function") {
      try {
        await internals.invoke("restart_backend");
      } catch {
        /* fall through to health poll */
      }
    }
  }
  for (let i = 0; i < 12; i++) {
    await new Promise((r) => setTimeout(r, 450));
    if (await checkBackendHealth(2500)) return true;
  }
  return false;
}

export interface SubscriptionStatus {
  connected: boolean;
  email?: string | null;
  plan?: string | null;
  source?: string | null;
  expires_at?: number | null;
  local_import_available?: boolean;
  local_import_source?: string | null;
}

export interface OAuthFlowStart {
  flow_id: string;
  provider_id: string;
  mode: "loopback" | "paste_code" | "device_code";
  auth_url: string;
  user_code?: string | null;
  instructions?: string;
}

export interface OAuthFlowPoll {
  flow_id: string;
  provider_id?: string;
  mode?: string;
  status: "pending" | "completed" | "error" | "cancelled";
  detail?: string;
  user_code?: string | null;
  account?: SubscriptionStatus | null;
}

export interface ProviderInfo {
  id: string;
  label: string;
  auth_mode?: string;
  subscription?: SubscriptionStatus | null;
  is_local: boolean;
  requires_key: boolean;
  // Key-optional providers (Vertex AI) authenticate without a stored key (ADC)
  // but accept a pasted token as an override; key_hint explains the setup.
  key_optional?: boolean;
  key_hint?: string;
  has_key: boolean;
  default_model: string;
  models: string[];
  docs: string;
  is_default: boolean;
}

export interface UserProfile {
  name?: string;
  call_me?: string;
  role?: string;
  about?: string;
  preferences?: string;
}

export interface AppSettings {
  model?: string;
  provider?: string;
  effort?: string;
  theme?: string;
  profile?: UserProfile;
  search_provider?: string; // "ddg" (keyless default) | "searxng"
  searxng_url?: string;
  code_execution?: string; // "auto" | "docker" | "local" | "off"
  permission_mode?: string; // "strict" | "ask" | "auto" (HITL autonomy)
  memory_search?: boolean; // agent may search past chats mid-turn
  autonomy_paused?: boolean; // global kill-switch for unattended (Cowork/scheduled) runs
  // Which models each provider shows in the chat model picker; empty/missing
  // provider entry = the picker's default (the first few of the catalog).
  visible_models?: Record<string, string[]>;
  // Per-provider model-list customisation: custom_models are names the user typed
  // in (beyond the built-in catalog); hidden_models are catalog entries they removed.
  // Effective list = (custom ∪ catalog) − hidden.
  custom_models?: Record<string, string[]>;
  hidden_models?: Record<string, string[]>;
  // Opik observability (opt-in): mirror agent turns into traces on a self-hosted
  // or Cloud Opik instance. The API key is NOT here — it lives in the OS keychain
  // (set via observability.setKey); these are non-secret config only.
  opik_enabled?: boolean;
  opik_mode?: string; // "local" | "cloud"
  opik_url?: string;
  opik_project?: string;
  opik_workspace?: string;
}

// Settings are read on mount by several components (the three Settings pages, the model
// picker, and App). They only ever change through save() here, so cache the fetched
// settings and refresh the cache on save — collapsing N independent get()s into one
// request and removing the per-page content flash on the Settings modal / model picker.
let _settingsCache: Promise<AppSettings> | null = null;

export const settings = {
  get: (): Promise<AppSettings> => {
    if (!_settingsCache) {
      _settingsCache = api.get<AppSettings>("/settings").catch((e) => {
        _settingsCache = null; // never cache a failure — let the next call retry
        throw e;
      });
    }
    return _settingsCache;
  },
  save: async (patch: Partial<AppSettings>): Promise<AppSettings> => {
    const updated = await api.put<AppSettings>("/settings", patch);
    _settingsCache = Promise.resolve(updated); // keep the cache authoritative post-save
    return updated;
  },
  // Force the next get() to hit the network. save() already refreshes the cache, so this
  // is rarely needed — it's here for a deliberate "reload settings" affordance.
  invalidate: () => {
    _settingsCache = null;
  },
};

// A redacted operational snapshot for "Export diagnostics" / bug reports (no secrets;
// the personal profile is reduced to a presence flag by the backend).
export const diagnostics = {
  get: (): Promise<Record<string, unknown>> =>
    api.get<Record<string, unknown>>("/diagnostics"),
};

// Opik observability status (the API key itself is never returned — only has_key).
export interface ObservabilityStatus {
  enabled: boolean;
  mode: string; // "local" | "cloud"
  url: string;
  project: string;
  workspace: string;
  has_key: boolean;
  sdk_installed: boolean;
}

export const observability = {
  get: () => api.get<ObservabilityStatus>("/observability"),
  setKey: (key: string) => api.put<{ has_key: boolean }>("/observability/key", { key }),
  clearKey: () => api.del<{ has_key: boolean }>("/observability/key"),
};

export const providers = {
  list: () => api.get<ProviderInfo[]>("/providers"),
  setKey: (id: string, key: string) => api.put<{ id: string; has_key: boolean }>(`/providers/${id}/key`, { key }),
  deleteKey: (id: string) => api.del<{ id: string; has_key: boolean }>(`/providers/${id}/key`),
  test: (id: string) => api.post<{ id: string; ok: boolean; detail: string }>(`/providers/${id}/test`),
  // The provider's live model catalog (GET /models) — for the "Load models" action.
  availableModels: (id: string) =>
    api.get<{ id: string; ok: boolean; models: string[]; detail?: string }>(`/providers/${id}/available-models`),
  startOAuth: (id: string, opts?: { open_browser?: boolean; prefer_device_code?: boolean }) =>
    api.post<OAuthFlowStart>(`/providers/${id}/oauth/start`, opts ?? {}),
  pollOAuth: (flowId: string) =>
    api.get<OAuthFlowPoll>(`/providers/oauth/flows/${flowId}`),
  completeOAuth: (id: string, code: string, flowId?: string | null) =>
    api.post<{ id: string; has_key: boolean; subscription: SubscriptionStatus }>(
      `/providers/${id}/oauth/complete`,
      { code, flow_id: flowId ?? null },
    ),
  importLocalOAuth: (id: string) =>
    api.post<{ id: string; has_key: boolean; subscription: SubscriptionStatus }>(
      `/providers/${id}/oauth/import-local`,
    ),
  disconnectOAuth: (id: string) =>
    api.del<{ id: string; has_key: boolean; subscription: SubscriptionStatus }>(
      `/providers/${id}/oauth`,
    ),
};

export interface AgentTurnRequest {
  project_id?: string | null;
  goal: string;
  history: { role: string; content: string; kind?: string }[];
  model: string;
  provider?: string | null;
  effort?: string;
  permission_mode?: string | null;
  options?: Record<string, boolean>;
  enabled_plugins?: string[];
  enabled_connectors?: string[];
  enabled_mcp?: string[];
  // data-URI images attached to this message (vision input; bounded server-side).
  images?: string[];
  // Response style: normal | concise | explanatory | formal (or custom text).
  style?: string;
  // Attaches a code workspace (harness file tools) for this turn. An unknown/stale id
  // degrades to no workspace server-side, surfaced back as a workspace_detached event.
  workspace_id?: string | null;
}

// The backend routes non-project chats under this implicit project.
export const GENERAL_PROJECT = "general";

export interface Project {
  id: string;
  name: string;
  description?: string;
  pinned?: boolean;
  archived?: boolean;
  created_at?: string;
  updated_at?: string;
  updated_rel?: string;
}

export interface ProjectPatch {
  name?: string;
  description?: string;
  pinned?: boolean;
  archived?: boolean;
}

export interface Capacity {
  used_mb: number;
  max_mb: number;
  percent: number;
}

export interface ProjectFile {
  name: string;
  badge: string;
  size: number;
  meta?: string;
}

export const projects = {
  list: (archived = false) => api.get<Project[]>(`/projects${archived ? "?archived=true" : ""}`),
  create: (name: string, description = "") => api.post<Project>("/projects", { name, description }),
  update: (pid: string, patch: ProjectPatch) => api.patch<Project>(`/projects/${pid}`, patch),
  del: (pid: string) => api.del<{ ok: boolean }>(`/projects/${pid}`),
  getInstructions: (pid: string) => api.get<{ content: string }>(`/projects/${pid}/instructions`),
  saveInstructions: (pid: string, content: string) =>
    api.put<{ ok: boolean }>(`/projects/${pid}/instructions`, { content }),
  getMemory: (pid: string) => api.get<{ content: string; updated_rel: string }>(`/projects/${pid}/memory`),
  capacity: (pid: string) => api.get<Capacity>(`/projects/${pid}/capacity`),
  files: (pid: string) => api.get<ProjectFile[]>(`/projects/${pid}/files`),
  removeFile: (pid: string, name: string) =>
    api.del<{ ok: boolean }>(`/projects/${pid}/files/${encodeURIComponent(name)}`),
  reindexFile: (pid: string, name: string) =>
    api.post<{ ok: boolean; chunks: number }>(
      `/projects/${pid}/files/${encodeURIComponent(name)}/reindex`, {}),
  uploadFile: async (pid: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    const resp = await fetch(`${BASE}/projects/${pid}/files`, {
      method: "POST",
      headers: authHeaders(), // no Content-Type: the browser sets the multipart boundary
      body: form,
    });
    if (!resp.ok) throw new ApiError(resp.status, await resp.text());
    return (await resp.json()) as { ok: boolean; name: string; chunks: number };
  },
};

export interface ConversationSummary {
  id: string;
  title: string;
  updated_at: string;
  updated_rel?: string;
  pinned: boolean;
  project_id?: string;
  project_name?: string;
}

export interface StoredMsg {
  role: string;
  content: string;
  kind: string;
}

export interface ConversationDetail extends ConversationSummary {
  messages: StoredMsg[];
  parent_id?: string | null; // set when this conversation is a branch of another
  fork_index?: number | null; // the message index it was forked at
  version?: number; // optimistic-concurrency version, bumped on every save
}

// One node in a branch family (the tree of conversations linked by parent_id).
export interface BranchNode {
  id: string;
  title: string;
  parent_id: string | null;
  fork_index: number | null;
  updated_at: string;
  project_id: string;
}
export interface BranchFamily {
  root: string | null;
  current: string;
  nodes: BranchNode[];
}

// A search hit: a conversation summary plus where it matched and a context snippet.
export interface ConversationSearchHit extends ConversationSummary {
  matched_in: string;
  snippet: string;
}

export const conversations = {
  listAll: (limit = 200) => api.get<ConversationSummary[]>(`/conversations?limit=${limit}`),
  search: (q: string, limit = 50) =>
    api.get<ConversationSearchHit[]>(`/conversations/search?q=${encodeURIComponent(q)}&limit=${limit}`),
  create: (pid: string, firstMessage: string) =>
    api.post<ConversationDetail>(`/projects/${pid}/conversations`, { first_message: firstMessage }),
  get: (pid: string, cid: string) => api.get<ConversationDetail>(`/projects/${pid}/conversations/${cid}`),
  save: (pid: string, cid: string, messages: StoredMsg[], title?: string, version?: number) =>
    api.put<ConversationDetail>(`/projects/${pid}/conversations/${cid}`, { messages, title, version }),
  rename: (pid: string, cid: string, title: string) =>
    api.patch<{ ok: boolean }>(`/projects/${pid}/conversations/${cid}`, { title }),
  generateTitle: (firstMessage: string) =>
    api.post<{ title: string }>("/conversations/title", { first_message: firstMessage }),
  setPinned: (pid: string, cid: string, pinned: boolean) =>
    api.patch<{ ok: boolean }>(`/projects/${pid}/conversations/${cid}`, { pinned }),
  move: (pid: string, cid: string, dstProjectId: string) =>
    api.post<{ ok: boolean }>(`/projects/${pid}/conversations/${cid}/move`, { dst_project_id: dstProjectId }),
  del: (pid: string, cid: string) => api.del<{ ok: boolean }>(`/projects/${pid}/conversations/${cid}`),
  // Fork the conversation at a message → a new branch conversation (a copy of the
  // history up to that point, linked to the parent).
  branch: (pid: string, cid: string, atIndex: number) =>
    api.post<ConversationDetail>(`/projects/${pid}/conversations/${cid}/branch`, { at_index: atIndex }),
  // The branch family (tree) a conversation belongs to, for the switcher.
  branches: (pid: string, cid: string) =>
    api.get<BranchFamily>(`/projects/${pid}/conversations/${cid}/branches`),
};

export interface McpServer {
  id: string;
  name: string;
  transport: string;
  command: string;
  args: string[];
  url: string;
  auth: boolean;
  auth_mode?: string; // "oauth" for OAuth 2.1 connectors, else ""
  authorized?: boolean; // OAuth connectors: whether a token is held
  source: string; // "mcpb" for one-click-installed extensions, else ""
  version: string;
  repository: string; // manifest repository URL — enables the update check (P1-13)
  status: string;
  detail: string;
  tool_count: number;
  tools: string[]; // tool names (for the per-tool toggles)
  disabled_tools: string[]; // tools the user switched off (P1-12)
}

export interface AddMcpBody {
  name: string;
  command?: string;
  args?: string[];
  url?: string;
  transport?: string;
  env?: Record<string, string>;
  headers?: Record<string, string>;
  auth_token?: string;
}

// Result of an extension update check (P1-13). `latest` is null when current.
export interface McpUpdateInfo {
  current: string;
  latest: string | null;
  url: string;
  notes: string;
}

// A field the user must fill in before an extension can launch (API keys, paths…).
export interface UserConfigField {
  type?: string;
  title?: string;
  description?: string;
  required?: boolean;
  sensitive?: boolean;
  default?: string;
}

export interface McpbManifestInfo {
  name: string;
  version: string;
  description: string;
  author: unknown;
  user_config: Record<string, UserConfigField>;
}

// Multipart POST for file uploads (no JSON Content-Type — the browser sets the
// multipart boundary). Shares auth + error handling with request().
async function postForm<T>(path: string, form: FormData): Promise<T> {
  const resp = await fetch(BASE + path, { method: "POST", headers: authHeaders(), body: form });
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      detail = (await resp.json())?.detail ?? detail;
    } catch {
      /* keep statusText */
    }
    throw new ApiError(resp.status, detail);
  }
  return (await resp.json()) as T;
}

export type CoworkStatus = "running" | "done" | "error" | "cancelled" | "interrupted";

export interface CoworkTask {
  id: string;
  title: string;
  status: CoworkStatus;
  approval: "skip" | "manual";
  project_id?: string | null;
  created_at: string;
  updated_at: string;
  events: number;
}

export interface CoworkFile {
  name: string;
  kind: string;
}
export interface CoworkProgress {
  label: string;
  done: boolean;
}

export interface CoworkDetail extends CoworkTask {
  goal: string;
  error: string | null;
  turn_id: string | null;
  event_list: import("./events").AgentEvent[];
  answer: string;
  files: CoworkFile[];
  progress: CoworkProgress[];
}

export const cowork = {
  list: () => api.get<CoworkTask[]>("/cowork"),
  start: (body: {
    goal: string; model: string; provider?: string | null; effort?: string;
    project_id?: string | null; approval?: "skip" | "manual";
  }) => api.post<CoworkTask>("/cowork", body),
  get: (id: string) => api.get<CoworkDetail>(`/cowork/${id}`),
  cancel: (id: string) => api.post<{ cancelled: boolean }>(`/cowork/${id}/cancel`),
  clear: () => api.post<{ cleared: number }>("/cowork/clear", {}),
};

export interface Schedule {
  id: string;
  goal: string;
  kind: "interval" | "daily";
  every_seconds?: number | null;
  at?: string | null;
  enabled: boolean;
  last_run?: string | null;
  title: string;
  cadence: string;
}

export interface AddScheduleBody {
  goal: string;
  kind: "interval" | "daily";
  every_seconds?: number | null;
  at?: string | null;
  model?: string;
  provider?: string | null;
  effort?: string;
  project_id?: string | null;
}

export const schedules = {
  list: () => api.get<Schedule[]>("/schedules"),
  add: (body: AddScheduleBody) => api.post<Schedule>("/schedules", body),
  remove: (id: string) => api.del<{ ok: boolean }>(`/schedules/${id}`),
  setEnabled: (id: string, enabled: boolean) =>
    api.post<Schedule>(`/schedules/${id}/enabled`, { enabled }),
};

export interface CodeEntry {
  path: string;
  type: "file" | "dir";
  size?: number;
  protected?: boolean;
}

export interface CodeFile {
  path?: string;
  content?: string;
  binary?: boolean;
  size?: number;
  truncated?: boolean;
  sha256?: string;
  mtime_ns?: number;
  protected?: boolean;
  error?: string;
}

export const code = {
  tree: (project?: string, workspaceId?: string) => {
    const qs = new URLSearchParams();
    if (project) qs.set("project", project);
    if (workspaceId) qs.set("workspace_id", workspaceId);
    const s = qs.toString();
    return api.get<{ project: string; workspace_id?: string; root?: string; entries: CodeEntry[] }>(
      `/code/tree${s ? `?${s}` : ""}`,
    );
  },
  file: (path: string, project?: string, workspaceId?: string) => {
    const qs = new URLSearchParams({ path });
    if (project) qs.set("project", project);
    if (workspaceId) qs.set("workspace_id", workspaceId);
    return api.get<CodeFile>(`/code/file?${qs.toString()}`);
  },
};

export interface WorkspaceSearchMatch {
  path: string;
  line: number;
  preview: string;
  match_type: "path" | "content";
  protected?: boolean;
}

export interface ExtractedContextSelection {
  path: string;
  start_line: number;
  end_line: number;
  total_lines: number;
  sha256: string;
  snippet: string;
}

export interface WorkspaceTestRun {
  run_id: string;
  workspace_id: string;
  command: string;
  mode: "direct" | "worktree";
  status: "running" | "passed" | "failed" | "cancelled" | "timed_out" | "error";
  stdout: string;
  stderr: string;
  exit_code: number | null;
  duration_ms: number;
  proposal_id?: string | null;
}

export interface ModelCodingCapabilities {
  context_window: number;
  max_output: number;
  vision: boolean;
  tools: boolean;
  reasoning: boolean;
  chat: boolean;
  tool_calls: boolean;
  edit_review: boolean;
  inline_completion: boolean;
  embeddings: boolean;
}

export interface SessionWorktree {
  id: string;
  parent_workspace_id: string;
  parent_root: string;
  worktree_root: string;
  worktree_workspace_id: string | null;
  branch: string;
  base_branch: string;
  base_commit: string;
  port: number;
  label: string;
  session_id?: string | null;
  status: string;
  dirty_count: number;
  ahead_commits: number;
  created_at: number;
}

export interface WorktreePreflight {
  worktree_id: string;
  branch?: string;
  base_branch?: string;
  exists: boolean;
  gate1_clean: boolean;
  dirty_files: string[];
  gate2_vault_files: string[];
  gate3_merged: boolean;
  unmerged_commits: number;
  gate4_conflict_free: boolean;
  conflict_files: string[];
  safe_to_remove: boolean;
}

export interface WorktreeCommitResult {
  ok: boolean;
  status: string;
  commit_sha?: string;
  committed_files?: string[];
  exit_code?: number;
  worktree_id: string;
  branch?: string;
  output: string;
}

export interface ExternalCliHarness {
  id: string;
  label: string;
  binary: string;
  available: boolean;
  resolved_path: string | null;
  description: string;
}

export interface DiffStats {
  changed_files: number;
  added_lines: number;
  deleted_lines: number;
  total_delta_lines: number;
}

export interface ExternalCliRun {
  id: string;
  workspace_id: string;
  harness_id: string;
  harness_label: string;
  goal: string;
  worktree_id: string;
  port: number;
  status: "running" | "succeeded" | "failed" | "cancelled" | "timeout";
  exit_code: number | null;
  output: string;
  proposal_id: string | null;
  proposal: PatchProposal | null;
  stats: DiffStats;
  ignored_protected_files: string[];
  started_at: number;
  finished_at: number | null;
  duration_ms: number | null;
}

export interface ArenaContenderInput {
  kind: "model" | "external_cli";
  label?: string;
  provider?: string | null;
  model?: string;
  effort?: string;
  harness_id?: string | null;
}

export interface ArenaContenderResult {
  id: string;
  kind: "model" | "external_cli";
  label: string;
  provider?: string | null;
  model: string;
  effort: string;
  harness_id?: string | null;
  status: "running" | "succeeded" | "failed";
  answer: string;
  error: string | null;
  stats: DiffStats;
  edited_paths: string[];
  test_passed: boolean | null;
  test_exit_code: number | null;
  test_output: string;
  duration_ms: number | null;
  merit_qualified: boolean;
  rank: number | null;
}

export interface ArenaRun {
  id: string;
  workspace_id: string;
  goal: string;
  test_command: string;
  status: "running" | "completed";
  winner_id: string | null;
  verdict: "running" | "merit_winner_selected" | "awaiting_qualified_solution";
  contenders: ArenaContenderResult[];
  adopted_proposal_id: string | null;
  started_at: number;
  finished_at: number | null;
}

// Next-Gen Workbench types (SKY-1181)
export interface WorkbenchProcess {
  id: string;
  workspace_id: string;
  workspace_root: string;
  kind: "terminal" | "dev_server";
  label: string;
  command: string;
  pid: number;
  pgid: number;
  status: "running" | "passed" | "failed" | "cancelled" | "timed_out";
  exit_code: number | null;
  started_at: number;
  ended_at: number | null;
  duration_ms: number;
  expected_port: number | null;
  detected_port: number | null;
  preview_url: string | null;
  stdout: string;
  stderr: string;
  output_truncated: boolean;
}

export interface DevServerPreset {
  id: string;
  name: string;
  command: string;
  expected_port: number | null;
  source: string;
}

export interface RepoTrustFinding {
  severity: "warn" | "danger";
  file: string;
  rule: string;
  detail: string;
}

export interface ProjectMemoryFile {
  path: string;
  size: number;
  lines: number;
  poisoned: boolean;
  poison_rules: string[];
  preview: string;
  content: string;
}

export interface RepoTrustAudit {
  workspace_id: string;
  status: "clean" | "warn" | "danger";
  findings: RepoTrustFinding[];
  memory_files: ProjectMemoryFile[];
  checked_at: number;
}

export interface GitPrCheckStatus {
  workspace_id: string;
  available: boolean;
  has_pr: boolean;
  reason?: string;
  number?: number;
  title?: string;
  url?: string;
  state?: string;
  merge_state?: string;
  head_branch?: string;
  base_branch?: string;
  failing_count?: number;
  pending_count?: number;
  checks: { name: string; status: string; detail_url: string }[];
}

// A harness code workspace (attached folder): the registry entry the backend resolves
// workspace_id against.
export interface WorkspaceInfo {
  id: string;
  root: string;
  rules: { allow: string[]; deny: string[]; ask: string[] };
  protected: string[];
  last_used: number;
}

export const workspaces = {
  list: () => api.get<WorkspaceInfo[]>("/harness/workspaces"),
  create: (root: string) => api.post<WorkspaceInfo>("/harness/workspaces", { root }),
  get: (wid: string) => api.get<WorkspaceInfo>(`/harness/workspaces/${encodeURIComponent(wid)}`),
  tree: (wid: string) =>
    api.get<{ workspace_id: string; root: string; entries: CodeEntry[] }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/tree`,
    ),
  search: (wid: string, q: string, limit = 80) =>
    api.get<{ workspace_id: string; query: string; matches: WorkspaceSearchMatch[] }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/search?q=${encodeURIComponent(q)}&limit=${limit}`,
    ),
  readFile: (wid: string, path: string) =>
    api.get<CodeFile>(
      `/harness/workspaces/${encodeURIComponent(wid)}/file?path=${encodeURIComponent(path)}`,
    ),
  writeFile: (
    wid: string,
    body: { path: string; content: string; expected_sha256?: string; allow_protected?: boolean },
  ) =>
    api.put<{ ok: boolean; path: string; sha256: string; size: number; mtime_ns: number }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/file`,
      body,
    ),
  extractContext: (
    wid: string,
    body: {
      path: string;
      start_line?: number;
      end_line?: number;
      permission_mode?: string;
      allow_protected?: boolean;
    },
  ) =>
    api.post<ExtractedContextSelection>(
      `/harness/workspaces/${encodeURIComponent(wid)}/context`,
      body,
    ),
  listProposals: (wid: string) =>
    api.get<{ workspace_id: string; proposals: PatchProposal[] }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/proposals`,
    ),
  getProposal: (wid: string, pid: string) =>
    api.get<PatchProposal>(
      `/harness/workspaces/${encodeURIComponent(wid)}/proposals/${encodeURIComponent(pid)}`,
    ),
  applyProposal: (
    wid: string,
    pid: string,
    body: {
      accepted_hunk_ids?: string[];
      declined_file_paths?: string[];
      allow_protected?: boolean;
    },
  ) =>
    api.post<{
      ok: boolean;
      proposal_id: string;
      checkpoint_id: string | null;
      applied_files: { path: string; new_path?: string; op: string; sha256: string | null }[];
    }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/proposals/${encodeURIComponent(pid)}/apply`,
      body,
    ),
  declineProposal: (wid: string, pid: string) =>
    api.post<PatchProposal>(
      `/harness/workspaces/${encodeURIComponent(wid)}/proposals/${encodeURIComponent(pid)}/decline`,
      {},
    ),
  runTests: (
    wid: string,
    body: {
      command?: string;
      use_worktree?: boolean;
      proposal_id?: string;
      accepted_hunk_ids?: string[];
      declined_file_paths?: string[];
      timeout_s?: number;
      wait?: boolean;
    },
  ) =>
    api.post<WorkspaceTestRun>(
      `/harness/workspaces/${encodeURIComponent(wid)}/tests/run`,
      body,
    ),
  getTestRun: (wid: string, runId: string) =>
    api.get<WorkspaceTestRun>(
      `/harness/workspaces/${encodeURIComponent(wid)}/tests/${encodeURIComponent(runId)}`,
    ),
  cancelTestRun: (wid: string, runId: string) =>
    api.post<WorkspaceTestRun>(
      `/harness/workspaces/${encodeURIComponent(wid)}/tests/${encodeURIComponent(runId)}/cancel`,
      {},
    ),
  modelCapabilities: (model: string, provider?: string) => {
    const qs = new URLSearchParams({ model });
    if (provider) qs.set("provider", provider);
    return api.get<{ model: string; provider?: string; capabilities: ModelCodingCapabilities }>(
      `/providers/capabilities?${qs.toString()}`,
    );
  },
  // Phase 2 (SKY-1178): Persistent Session Worktrees & Hook-Safe Git/PR
  listWorktrees: (wid: string) =>
    api.get<{ workspace_id: string; worktrees: SessionWorktree[] }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/worktrees`,
    ),
  createWorktree: (
    wid: string,
    body: { label?: string; session_id?: string | null; base_ref?: string | null },
  ) =>
    api.post<SessionWorktree>(
      `/harness/workspaces/${encodeURIComponent(wid)}/worktrees`,
      body,
    ),
  preflightWorktree: (wid: string, wtId: string) =>
    api.get<WorktreePreflight>(
      `/harness/workspaces/${encodeURIComponent(wid)}/worktrees/${encodeURIComponent(wtId)}/preflight`,
    ),
  commitWorktree: (wid: string, wtId: string, message: string) =>
    api.post<WorktreeCommitResult>(
      `/harness/workspaces/${encodeURIComponent(wid)}/worktrees/${encodeURIComponent(wtId)}/commit`,
      { message },
    ),
  integrateWorktree: (
    wid: string,
    wtId: string,
    body: { mode: "proposal" | "merge" | "pr"; title?: string; body?: string; draft?: boolean },
  ) =>
    api.post<{
      ok: boolean;
      mode: "proposal" | "merge" | "pr";
      proposal?: PatchProposal;
      merged_commit?: string;
      pr_url?: string;
      branch?: string;
    }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/worktrees/${encodeURIComponent(wtId)}/integrate`,
      body,
    ),
  removeWorktree: (wid: string, wtId: string, force = false) =>
    api.post<{ ok: boolean; worktree_id: string; status: string; backed_up_vault_files: string[] }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/worktrees/${encodeURIComponent(wtId)}/remove`,
      { force },
    ),
  // Phase 2 (SKY-1178): Sandboxed External CLI Harness Adapter
  listExternalHarnesses: (wid: string) =>
    api.get<{ workspace_id: string; harnesses: ExternalCliHarness[] }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/external-harnesses`,
    ),
  listExternalRuns: (wid: string) =>
    api.get<{ workspace_id: string; runs: ExternalCliRun[] }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/external-runs`,
    ),
  startExternalRun: (
    wid: string,
    body: { harness_id: string; goal: string; selection_context?: string; timeout_s?: number },
  ) =>
    api.post<ExternalCliRun>(
      `/harness/workspaces/${encodeURIComponent(wid)}/external-runs`,
      body,
    ),
  getExternalRun: (wid: string, runId: string) =>
    api.get<ExternalCliRun>(
      `/harness/workspaces/${encodeURIComponent(wid)}/external-runs/${encodeURIComponent(runId)}`,
    ),
  cancelExternalRun: (wid: string, runId: string) =>
    api.post<ExternalCliRun>(
      `/harness/workspaces/${encodeURIComponent(wid)}/external-runs/${encodeURIComponent(runId)}/cancel`,
      {},
    ),
  // Phase 2 (SKY-1178): 2-Contender Compare Solutions Arena
  listArenas: (wid: string) =>
    api.get<{ workspace_id: string; arenas: ArenaRun[] }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/arena`,
    ),
  startArena: (
    wid: string,
    body: {
      goal: string;
      contenders: ArenaContenderInput[];
      selection_context?: string;
      test_command?: string | null;
    },
  ) =>
    api.post<ArenaRun>(
      `/harness/workspaces/${encodeURIComponent(wid)}/arena`,
      body,
    ),
  getArena: (wid: string, arenaId: string) =>
    api.get<ArenaRun>(
      `/harness/workspaces/${encodeURIComponent(wid)}/arena/${encodeURIComponent(arenaId)}`,
    ),
  adoptArenaContender: (wid: string, arenaId: string, contenderId: string) =>
    api.post<{ ok: boolean; arena_id: string; contender_id: string; proposal: PatchProposal }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/arena/${encodeURIComponent(arenaId)}/adopt/${encodeURIComponent(contenderId)}`,
      {},
    ),
  // Next-Gen Workbench (SKY-1181): Anchored Review Comments, Terminal, Dev-Servers, Security Shield, Memory, Handoff, PR/CI
  addProposalComment: (
    wid: string,
    pid: string,
    body: { file_path: string; hunk_id: string; body: string; line_hint?: number },
  ) =>
    api.post<PatchProposal>(
      `/harness/workspaces/${encodeURIComponent(wid)}/proposals/${encodeURIComponent(pid)}/comments`,
      body,
    ),
  deleteProposalComment: (wid: string, pid: string, commentId: string) =>
    api.del<PatchProposal>(
      `/harness/workspaces/${encodeURIComponent(wid)}/proposals/${encodeURIComponent(pid)}/comments/${encodeURIComponent(commentId)}`,
    ),
  formatProposalRevisionPrompt: (wid: string, pid: string, extraNote = "") =>
    api.post<{ proposal_id: string; comment_count: number; prompt: string }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/proposals/${encodeURIComponent(pid)}/revision-prompt`,
      { extra_note: extraNote },
    ),
  getTrustAndMemory: (wid: string) =>
    api.get<RepoTrustAudit>(`/harness/workspaces/${encodeURIComponent(wid)}/trust`),
  initProjectMemory: (wid: string, body: { path?: string; content?: string | null }) =>
    api.post<{ ok: boolean; path: string; size: number; content: string; trust: RepoTrustAudit }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/memory/init`,
      body,
    ),
  createHandoff: (wid: string, body: { goal?: string; notes?: string; persist?: boolean }) =>
    api.post<{
      ok: boolean;
      path: string | null;
      branch: string;
      head: string;
      dirty_count: number;
      markdown: string;
    }>(`/harness/workspaces/${encodeURIComponent(wid)}/handoff`, body),
  listWorkbenchProcesses: (wid: string) =>
    api.get<{
      workspace_id: string;
      processes: WorkbenchProcess[];
      dev_server_presets: DevServerPreset[];
    }>(`/harness/workspaces/${encodeURIComponent(wid)}/workbench/processes`),
  execWorkbenchCommand: (
    wid: string,
    body: {
      command: string;
      kind?: "terminal" | "dev_server";
      label?: string;
      expected_port?: number | null;
      background?: boolean;
      timeout_s?: number;
      permission_mode?: string;
    },
  ) =>
    api.post<WorkbenchProcess>(
      `/harness/workspaces/${encodeURIComponent(wid)}/workbench/exec`,
      body,
    ),
  getWorkbenchProcess: (wid: string, procId: string) =>
    api.get<WorkbenchProcess>(
      `/harness/workspaces/${encodeURIComponent(wid)}/workbench/processes/${encodeURIComponent(procId)}`,
    ),
  stopWorkbenchProcess: (wid: string, procId: string) =>
    api.post<WorkbenchProcess>(
      `/harness/workspaces/${encodeURIComponent(wid)}/workbench/processes/${encodeURIComponent(procId)}/stop`,
      {},
    ),
  reapWorkbench: (wid: string) =>
    api.post<{ workspace_id: string; reaped_count: number; reaped_ids: string[] }>(
      `/harness/workspaces/${encodeURIComponent(wid)}/workbench/reap`,
      {},
    ),
  getGitPrStatus: (wid: string, branch?: string) => {
    const qs = branch ? `?branch=${encodeURIComponent(branch)}` : "";
    return api.get<GitPrCheckStatus>(
      `/harness/workspaces/${encodeURIComponent(wid)}/git/pr-status${qs}`,
    );
  },
};

// --------------------------------------------------------------------------- #
//  Hermes Agent import (skills, MCP servers, plugins)
// --------------------------------------------------------------------------- #

export interface HermesImportResult {
  ok: boolean;
  source: string;
  kind: string;
  skills: { ok: boolean; count: number; names: string[]; errors: string[] };
  mcp: { ok: boolean; count: number; servers: { id: string; name: string }[]; errors: string[] };
  plugins: { ok: boolean; count: number; names: string[]; errors: string[] };
  error?: string;
}

export interface HermesImportBody {
  source: string; // directory path, .zip path, git URL, or single file
  kind: "skills" | "mcp" | "plugins" | "auto";
}

export interface HermesFileImport {
  filename: string;
  content: string;
  kind: "skills" | "mcp" | "plugins" | "auto";
}

export const hermes = {
  import: (body: HermesImportBody) =>
    api.post<HermesImportResult>("/hermes/import", body),
  importFile: (body: HermesFileImport) =>
    api.post<HermesImportResult>("/hermes/import-file", body),
  importZip: async (file: File, kind = "auto") => {
    const form = new FormData();
    form.append("file", file);
    form.append("kind", kind);
    const resp = await fetch(`${BASE}/hermes/import-zip`, {
      method: "POST",
      headers: authHeaders(),
      body: form,
    });
    if (!resp.ok) {
      let detail = resp.statusText;
      try {
        detail = (await resp.json())?.detail ?? detail;
      } catch {
        /* keep statusText */
      }
      throw new ApiError(resp.status, detail);
    }
    return (await resp.json()) as HermesImportResult;
  },
  fromRepo: (url: string, kind = "auto") =>
    api.post<HermesImportResult>("/hermes/from-repo", { url, kind }),
};

// Download a workspace file a code_execution run produced (a chart PNG, the merged CSV…).
// Fetches with auth (a plain <a href> wouldn't carry the token), then saves it as a blob.
export async function downloadWorkspaceFile(path: string, project?: string): Promise<void> {
  const url =
    `${BASE}/code/download?path=${encodeURIComponent(path)}` +
    (project ? `&project=${encodeURIComponent(project)}` : "");
  const resp = await fetch(url, { headers: authHeaders() });
  if (!resp.ok) throw new ApiError(resp.status, resp.statusText);
  const blob = await resp.blob();
  const objUrl = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = objUrl;
  a.download = path.split("/").pop() || "file";
  a.click();
  URL.revokeObjectURL(objUrl);
}

export interface SkillSummary {
  name: string;
  description?: string;
  auto?: boolean;
  triggers?: string[];
  imported?: boolean; // user-imported (removable) vs bundled
}

export const skills = {
  list: () => api.get<SkillSummary[]>("/skills"),
  import: (filename: string, content: string) =>
    api.post<{ ok: boolean; name: string }>("/skills", { filename, content }),
  // A .zip of a skill folder (SKILL.md + references/) — extracted server-side.
  importZip: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return postForm<{ ok: boolean; count: number; names: string[] }>("/skills/import-zip", form);
  },
  importFromRepo: (url: string, ref = "") =>
    api.post<{ ok: boolean; count: number; names: string[] }>("/skills/from-repo", { url, ref }),
  remove: (name: string) => api.del<{ ok: boolean }>(`/skills/${encodeURIComponent(name)}`),
};

export interface PluginSummary {
  name: string;
  description?: string;
  tool?: unknown;
}

export interface MarketplacePlugin {
  name: string;
  description: string;
  category: string;
  filename?: string;
  installed: boolean;
  origin?: string; // "bundled" or the synced source's name
  source_id?: string | null;
}

// A synced repository source (a git repo cloned locally that contributes plugins).
export interface MarketplaceSource {
  id: string;
  name: string;
  url: string;
  ref: string;
  added_at: string;
  plugins: number;
  present: boolean;
}

export const plugins = {
  list: () => api.get<PluginSummary[]>("/plugins"),
  marketplace: () => api.get<MarketplacePlugin[]>("/marketplace"),
  install: (name: string) => api.post<{ ok: boolean; name: string }>("/marketplace/install", { name }),
  uninstall: (name: string) =>
    api.post<{ ok: boolean; name: string }>("/marketplace/uninstall", { name }),
  // Repository marketplace sources (sync plugins from a git URL).
  sources: () => api.get<{ allow_remote: boolean; sources: MarketplaceSource[] }>("/marketplace/sources"),
  addSource: (url: string, ref = "", name = "") =>
    api.post<{ ok: boolean; source: MarketplaceSource }>("/marketplace/sources", { url, ref, name }),
  removeSource: (id: string) => api.del<{ ok: boolean }>(`/marketplace/sources/${id}`),
};

export const mcp = {
  list: () => api.get<McpServer[]>("/mcp-servers"),
  add: (body: AddMcpBody) => api.post<McpServer>("/mcp-servers", body),
  remove: (sid: string) => api.del<{ ok: boolean }>(`/mcp-servers/${sid}`),
  // Re-connect from scratch (the error card's Retry) — recovers a first-run
  // download timeout or a fixed PATH without removing and re-adding.
  refresh: (sid: string) => api.post<McpServer>(`/mcp-servers/${sid}/refresh`, {}),
  // One-click desktop-extension bundles (.mcpb / legacy .dxt).
  inspect: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return postForm<McpbManifestInfo>("/mcp-servers/inspect", form);
  },
  install: (file: File, userConfig: Record<string, string> = {}) => {
    const form = new FormData();
    form.append("file", file);
    form.append("user_config", JSON.stringify(userConfig));
    return postForm<McpServer>("/mcp-servers/install", form);
  },
  // OAuth 2.1 remote connectors: register, then authorize (opens the browser).
  addOAuth: (name: string, url: string, transport = "http") =>
    api.post<McpServer>("/mcp-servers/oauth", { name, url, transport }),
  authorize: (sid: string) => api.post<McpServer>(`/mcp-servers/${sid}/authorize`),
  // MCP prompts (P1-2): listed per server, rendered on demand for `/` commands.
  prompts: (sid: string) => api.get<{ prompts: McpPromptInfo[] }>(`/mcp-servers/${sid}/prompts`),
  getPrompt: (sid: string, name: string, args: Record<string, string> = {}) =>
    api.post<{ messages: { role: string; content: string }[] }>(
      `/mcp-servers/${sid}/prompts/${encodeURIComponent(name)}`, args),
  // Per-tool enable/disable within a connector (P1-12).
  setToolEnabled: (sid: string, tool: string, enabled: boolean) =>
    api.post<McpServer>(`/mcp-servers/${sid}/tools/${encodeURIComponent(tool)}`, { enabled }),
  // Extension updates (P1-13): check the manifest's GitHub repo for a newer
  // release bundle, then reinstall in place (user_config comes from the keychain).
  checkUpdate: (sid: string) => api.get<McpUpdateInfo>(`/mcp-servers/${sid}/update`),
  update: (sid: string, values: Record<string, string> = {}) =>
    api.post<McpServer>(`/mcp-servers/${sid}/update`, { values }),
  // Curated open-source connector catalog (P1-3); entries prefill the add form.
  directory: () => api.get<DirectoryEntry[]>("/connectors/directory"),
};

export interface McpPromptInfo {
  name: string;
  description?: string;
}

// A curated connector-directory entry ("browse connectors").
export interface DirectoryEntry {
  id: string;
  name: string;
  description: string;
  transport: string; // "stdio" | "http" | "sse"
  command?: string;
  args?: string[];
  url?: string;
  env_keys: string[];
  runtime?: string; // "node" | "python"
  tags: string[];
}

// Stream an agent turn. Invokes onEvent for each typed event; resolves on `done`.
// The returned AbortController lets the caller stop the turn.
export function streamTurn(
  req: AgentTurnRequest,
  onEvent: (ev: AgentEvent) => void,
  onError?: (err: unknown) => void,
): AbortController {
  const ctrl = new AbortController();
  fetchEventSource(BASE + "/agent/turn", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(req),
    signal: ctrl.signal,
    openWhenHidden: true,
    onmessage(msg) {
      if (!msg.data) return;
      let ev: AgentEvent;
      try {
        ev = JSON.parse(msg.data) as AgentEvent;
      } catch {
        return;
      }
      onEvent(ev);
      if (ev.type === "done") ctrl.abort();
    },
    onerror(err) {
      onError?.(err);
      throw err; // stop the built-in retry loop
    },
  }).catch((err) => {
    if (!ctrl.signal.aborted) onError?.(err);
  });
  return ctrl;
}

// Resolve a HITL approval prompt for a running turn.
export function replyPermission(
  turnId: string,
  toolCallId: string,
  decision: "approve" | "decline",
): Promise<{ resolved: boolean; decision: string }> {
  return api.post(`/agent/turn/${turnId}/permission`, { tool_call_id: toolCallId, decision });
}

// Restore a workspace's files to the state captured by a turn's checkpoint (RewindMenu).
// Note the /harness prefix (not /workspaces -- that's the unrelated tenancy concept) and
// that turnId IS the checkpoint id (one checkpoint per turn, keyed by its turn_id). A
// checkpoint that belongs to a DIFFERENT workspace 404s (see backend restore_checkpoint) --
// callers should surface ApiError.detail rather than assume success.
export interface CheckpointRestoreResult {
  ok: boolean;
  restored: number;
  restored_files?: string[];
  preserved_manual_edits?: string[];
  conflicts?: string[];
}

export function restoreCheckpoint(
  workspaceId: string,
  turnId: string,
  what: "files" = "files",
  force = false,
): Promise<CheckpointRestoreResult> {
  return api.post(`/harness/workspaces/${workspaceId}/checkpoints/${turnId}/restore`, {
    what,
    force,
  });
}

// ---- Companion Browser Extension Bridge (SKY-1151) ---- //

export interface BrowserBridgeSession {
  id: string;
  client_name: string;
  browser_family: string;
  origin: string;
  connected_sec: number;
  idle_sec: number;
  latency_ms: number | null;
  active_tab: { id?: number; title?: string; url?: string } | null;
}

export interface BrowserBridgeStatus {
  paired: boolean;
  connected: boolean;
  sessions: BrowserBridgeSession[];
  paired_client: string | null;
  paired_browser: string | null;
  paired_at: number | null;
  pairing_active: boolean;
  pairing_expires_in_sec: number;
  site_policy: "ask" | "allow" | "read_only";
  allowed_sites: string[];
  blocked_sites: string[];
  inbox_count: number;
  extension_dir: string;
}

export interface BrowserInboxItem {
  id: string;
  kind: string;
  url: string;
  title: string;
  content: string;
  selection: string;
  created_at: number;
}

export function getBrowserBridgeStatus(): Promise<BrowserBridgeStatus> {
  return api.get<BrowserBridgeStatus>("/browser-bridge/status");
}

export function initBrowserBridgePairing(): Promise<{
  code: string;
  formatted: string;
  expires_in_sec: number;
}> {
  return api.post("/browser-bridge/pair/init");
}

export function revokeBrowserBridge(): Promise<{ ok: boolean; paired: boolean }> {
  return api.post("/browser-bridge/revoke");
}

export function updateBrowserBridgePolicy(body: {
  site_policy?: "ask" | "allow" | "read_only";
  allowed_sites?: string[];
  blocked_sites?: string[];
}): Promise<BrowserBridgeStatus> {
  return api.put<BrowserBridgeStatus>("/browser-bridge/policy", body);
}

export function listBrowserInbox(): Promise<{ items: BrowserInboxItem[] }> {
  return api.get<{ items: BrowserInboxItem[] }>("/browser-bridge/inbox");
}

export function deleteBrowserInboxItem(itemId: string): Promise<{ ok: boolean }> {
  return api.del<{ ok: boolean }>(`/browser-bridge/inbox/${encodeURIComponent(itemId)}`);
}

// ---- Cross-Platform Computer Use (SKY-1152: macOS & Windows) ---- //

export interface ComputerUseStatus {
  enabled: boolean;
  require_approval: boolean;
  denied_apps: string[];
  platform: string;
  driver_installed: boolean;
  driver_source: string;
  driver_path: string | null;
  driver_version: string | null;
  pinned_release_version: string;
  pinned_asset: string | null;
  pinned_sha256: string | null;
  accessibility: string;
  screen_recording: string;
  permission_detail: string;
}

export function getComputerUseStatus(): Promise<ComputerUseStatus> {
  return api.get<ComputerUseStatus>("/computer-use/status");
}

export function updateComputerUsePolicy(body: {
  enabled?: boolean;
  require_approval?: boolean;
  denied_apps?: string[];
}): Promise<ComputerUseStatus> {
  return api.put<ComputerUseStatus>("/computer-use/policy", body);
}

export function installComputerUseDriver(): Promise<{
  ok: boolean;
  status: ComputerUseStatus;
}> {
  return api.post("/computer-use/install-driver");
}

export function requestComputerUsePermissions(): Promise<{
  ok: boolean;
  status: ComputerUseStatus;
}> {
  return api.post("/computer-use/request-permissions");
}

export function emergencyStopComputerUse(): Promise<{
  ok: boolean;
  status: ComputerUseStatus;
}> {
  return api.post("/computer-use/emergency-stop");
}
