// Per-conversation chat settings: model/provider/effort plus the extended-thinking
// and capability toggles. New chats inherit the workspace defaults; changing any
// setting while a conversation is open records an override for that conversation
// only, so each thread keeps its own model + effort (contract §8).

export interface ChatOptions {
  provider: string;
  model: string;
  effort: string;
  thinking: boolean;
  webSearch: boolean;
  research: boolean;
  // Let the agent actually run code (code_execution tool) in this chat — every run is
  // still gated by the Approve prompt. The Code tab forces this on regardless.
  codeExec: boolean;
  // Response style (P0-6): normal | concise | explanatory | formal. Per-conversation,
  // like model + effort.
  style: string;
}

export const RESPONSE_STYLES = ["normal", "concise", "explanatory", "formal"] as const;

export const RETIRED_NVIDIA_MODELS = new Set([
  "z-ai/glm-5.2",
  "deepseek-ai/deepseek-r1",
  "meta/llama-3.3-70b-instruct",
  "meta/llama-3.1-8b-instruct",
  "qwen/qwen2.5-coder-32b-instruct",
  "nvidia/llama-3.1-nemotron-70b-instruct",
  "openai/gpt-oss-120b",
  "mistralai/mixtral-8x22b-instruct-v0.1",
]);

export const DEFAULT_NVIDIA_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b";

export function sanitizeProviderModel(provider: string, model: string): string {
  if ((provider || "nvidia") === "nvidia" && RETIRED_NVIDIA_MODELS.has(model)) {
    return DEFAULT_NVIDIA_MODEL;
  }
  return model;
}

export const DEFAULT_CHAT_OPTIONS: ChatOptions = {
  provider: "nvidia",
  model: DEFAULT_NVIDIA_MODEL,
  effort: "High",
  thinking: true,
  webSearch: false,
  research: false,
  codeExec: false,
  style: "normal",
};

// Merge a conversation's override onto the workspace defaults.
export function effectiveOptions(
  base: ChatOptions,
  override?: Partial<ChatOptions>,
): ChatOptions {
  return override ? { ...base, ...override } : base;
}
