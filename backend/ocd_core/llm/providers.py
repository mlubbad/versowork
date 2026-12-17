"""Provider registry — the model-agnostic core (Phase 1).

Every supported backend is an OpenAI-compatible chat-completions endpoint, so a
single ``openai.OpenAI(base_url=..., api_key=...)`` client drives them all: hosted
(OpenAI, Zhipu/GLM, DeepSeek, Qwen/DashScope, OpenRouter, Together, Groq, Mistral)
and local (Ollama, vLLM, LM Studio, llama.cpp). Users bring their own key and pick
any model — the one deliberate difference from Claude Desktop.

A provider is just connection metadata: where to reach it and how to authenticate.
Capabilities (context window, vision, tools, reasoning) live in ``catalog.py``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    base_url: str | None           # None => the official OpenAI endpoint
    key_env: str = ""              # env var consulted as a fallback for the API key
    default_model: str = ""
    models: tuple[str, ...] = field(default_factory=tuple)
    requires_key: bool = True       # local runtimes accept any/no key
    is_local: bool = False
    docs: str = ""
    # A provider that AUTHENTICATES without a stored key (e.g. Vertex AI via ADC)
    # but still accepts one as an override: render the key box anyway, and explain
    # the setup in one line on the card.
    key_optional: bool = False
    key_hint: str = ""
    # Subscription providers ("claude-subscription", "openai-codex", "gemini-subscription")
    # authenticate via OAuth 2.0 PKCE / Device Code / 1-click local session import rather
    # than a pay-as-you-go API key.
    auth_mode: str = "api_key"


# The built-in catalog. base_url values are the documented OpenAI-compatible
# endpoints for each provider. Local runtimes default to their standard ports.
_BUILTINS: tuple[Provider, ...] = (
    Provider(
        "claude-subscription",
        "Claude Subscription (Pro / Max / Team)",
        "https://api.anthropic.com",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "claude-sonnet-4-6",
        (
            "claude-sonnet-4-6",
            "claude-opus-4-6",
            "claude-haiku-4-5-20251001",
            "claude-sonnet-4-5-20250929",
            "claude-opus-4-5-20251101",
        ),
        requires_key=True,
        auth_mode="subscription",
        key_hint=(
            "Use your Claude Pro, Max, or Team subscription directly inside VersoWork. "
            "Sign in with your browser, import an existing Claude Desktop / Claude Code "
            "login in one click, or paste a `claude setup-token`."
        ),
        docs="https://claude.ai",
    ),
    Provider(
        "openai-codex",
        "ChatGPT / Codex Subscription (Plus / Pro / Team)",
        "https://chatgpt.com/backend-api/codex",
        "",
        "gpt-5.4",
        (
            "gpt-5.4",
            "gpt-5.3-codex",
            "gpt-5.2-codex",
            "o3",
            "o4-mini",
            "gpt-6-sol",
            "gpt-6-luna",
            "gpt-5.6-sol",
            "gpt-5.6-luna",
        ),
        requires_key=True,
        auth_mode="subscription",
        key_hint=(
            "Use your ChatGPT Plus, Pro, or Team subscription via OpenAI Codex OAuth. "
            "Sign in with your browser (automatic device-code fallback if port 1455 is busy) "
            "or import your local Codex / Hermes session."
        ),
        docs="https://chatgpt.com",
    ),
    Provider(
        "gemini-subscription",
        "Google Gemini Subscription (AI Pro / Code Assist)",
        "https://daily-cloudcode-pa.googleapis.com",
        "",
        "gemini-2.5-pro",
        (
            "gemini-2.5-pro",
            "gemini-2.5-flash",
            "gemini-3.1-pro-preview",
            "gemini-3-flash-preview",
            "gemini-2.0-flash",
        ),
        requires_key=True,
        auth_mode="subscription",
        key_hint=(
            "Use your Google account / Gemini subscription via Google Code Assist OAuth, "
            "or import an existing Gemini CLI login (~/.gemini/oauth_creds.json)."
        ),
        docs="https://gemini.google.com",
    ),
    Provider("openai", "OpenAI", None, "OPENAI_API_KEY", "gpt-4o-mini",
             ("gpt-4o", "gpt-4o-mini", "o3-mini"),
             docs="https://platform.openai.com/docs"),
    # The one non-OpenAI-compatible backend: Claude models through the NATIVE
    # Messages API (llm.anthropic_native), which unlocks prompt caching and
    # provider-side extended thinking. A starter list — any Messages-API model id
    # the endpoint accepts can be typed in.
    Provider("anthropic", "Anthropic", "https://api.anthropic.com",
             "ANTHROPIC_API_KEY", "claude-sonnet-5",
             ("claude-fable-5", "claude-opus-4-8", "claude-sonnet-5",
              "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6",
              "claude-haiku-4-5", "claude-opus-4-5", "claude-sonnet-4-5"),
             docs="https://platform.claude.com/docs"),
    # Google's consumer/AI-Studio API through its documented OpenAI-compatible
    # surface. A long-lived API key (aistudio.google.com/apikey); GET /models works,
    # so "Load models" pulls the live catalog. reasoning_effort maps to thinking.
    Provider("gemini", "Google Gemini",
             "https://generativelanguage.googleapis.com/v1beta/openai",
             "GEMINI_API_KEY", "gemini-3.5-flash",
             ("gemini-3.5-flash", "gemini-3.1-pro-preview", "gemini-3.1-flash-lite",
              "gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite"),
             docs="https://ai.google.dev/gemini-api/docs"),
    # Vertex AI (GCP): the same models project-scoped + IAM-governed, via the
    # OpenAI-compatible endpoint. That endpoint takes OAuth bearer tokens (~1 h),
    # NOT long-lived API keys — so auth is Application Default Credentials with
    # auto-refresh (llm.vertex), and the key box is an OPTIONAL short-lived-token
    # override. base_url is computed per project/location in llm.vertex; model ids
    # keep their publisher prefix (google/…, and Model-Garden MaaS ids work too).
    Provider("vertex", "Vertex AI", None,
             "VERTEX_AI_ACCESS_TOKEN", "google/gemini-3.5-flash",
             ("google/gemini-3.5-flash", "google/gemini-3.1-pro-preview",
              "google/gemini-3.1-flash-lite", "google/gemini-2.5-pro",
              "google/gemini-2.5-flash", "google/gemini-2.5-flash-lite"),
             requires_key=False, key_optional=True,
             key_hint=("Uses Google Cloud ADC (gcloud auth application-default "
                       "login) with VERTEX_AI_PROJECT / GOOGLE_CLOUD_PROJECT and "
                       "VERTEX_AI_LOCATION (default: global). Pasting a token "
                       "(gcloud auth print-access-token, ~1 h) overrides ADC."),
             docs="https://docs.cloud.google.com/vertex-ai/generative-ai/docs/migrate/openai/overview"),
    Provider("zhipu", "Zhipu GLM", "https://open.bigmodel.cn/api/paas/v4",
             "ZHIPU_API_KEY", "glm-4.6",
             # Newest first: GLM-5 reasoning flagships, then the GLM-4.5/4.6
             # agentic-coding family, vision variants, then the legacy GLM-4
             # line. IDs are shared across the bigmodel.cn and z.ai endpoints;
             # BYOK users may also type any model string the endpoint accepts.
             ("glm-5.2", "glm-5.1", "glm-5",
              "glm-4.7-flash",
              "glm-4.6", "glm-4.5", "glm-4.5-x", "glm-4.5-air", "glm-4.5-airx",
              "glm-4.5-flash",
              "glm-4.6v", "glm-4.5v",
              "glm-4-plus", "glm-4-long", "glm-4-flash", "glm-4v-plus"),
             docs="https://open.bigmodel.cn"),
    Provider("deepseek", "DeepSeek", "https://api.deepseek.com", "DEEPSEEK_API_KEY",
             "deepseek-chat", ("deepseek-chat", "deepseek-reasoner"),
             docs="https://platform.deepseek.com"),
    Provider("qwen", "Qwen (DashScope)",
             "https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY",
             "qwen-plus", ("qwen-max", "qwen-plus", "qwen-turbo",
                           "qwen2.5-72b-instruct", "qwq-32b-preview"),
             docs="https://help.aliyun.com/zh/dashscope"),
    Provider("openrouter", "OpenRouter", "https://openrouter.ai/api/v1",
             "OPENROUTER_API_KEY", "openai/gpt-4o-mini",
             ("openai/gpt-4o-mini", "deepseek/deepseek-chat",
              "meta-llama/llama-3.3-70b-instruct", "qwen/qwen-2.5-72b-instruct",
              "mistralai/mistral-large", "google/gemma-2-27b-it"),
             docs="https://openrouter.ai/docs"),
    Provider("together", "Together AI", "https://api.together.xyz/v1",
             "TOGETHER_API_KEY", "meta-llama/Llama-3.3-70B-Instruct-Turbo",
             ("meta-llama/Llama-3.3-70B-Instruct-Turbo",
              "Qwen/Qwen2.5-72B-Instruct-Turbo",
              "deepseek-ai/DeepSeek-V3",
              "mistralai/Mixtral-8x7B-Instruct-v0.1"),
             docs="https://docs.together.ai"),
    Provider("groq", "Groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY",
             "llama-3.3-70b-versatile",
             ("llama-3.3-70b-versatile", "llama-3.1-8b-instant",
              "mixtral-8x7b-32768", "gemma2-9b-it"),
             docs="https://console.groq.com/docs"),
    Provider("mistral", "Mistral", "https://api.mistral.ai/v1", "MISTRAL_API_KEY",
             "mistral-large-latest",
             ("mistral-large-latest", "mistral-small-latest",
              "open-mixtral-8x22b", "codestral-latest"),
             docs="https://docs.mistral.ai"),
    # NVIDIA NIM: one OpenAI-compatible endpoint fronting build.nvidia.com's large,
    # frequently-rotating catalog of open models. Model ids are vendor-prefixed
    # ("nvidia/nemotron-3.5-super-vl-120b-a12b", "nvidia/nemotron-3-ultra-550b-a55b", …).
    # Starter set verified live against integrate.api.nvidia.com/v1 — use "Load models" on
    # the card to pull the provider's current chat catalog, or type any id it accepts.
    Provider("nvidia", "NVIDIA NIM", "https://integrate.api.nvidia.com/v1",
             "NVIDIA_API_KEY", "nvidia/nemotron-3.5-super-vl-120b-a12b",
             ("nvidia/nemotron-3.5-super-vl-120b-a12b",
              "nvidia/nemotron-3-ultra-550b-a55b",
              "thinkingmachines/inkling-2-mini",
              "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
              "nvidia/nemotron-3.5-lightning-30b-a3b",
              "poolside/laguna-xs-2.1",
              "mistralai/mistral-large-4-1t-a52b",
              "thinkingmachines/inkling-2-small"),
             docs="https://build.nvidia.com/models"),
    Provider("ollama", "Ollama (local)", "http://localhost:11434/v1", "OLLAMA_API_KEY",
             "llama3.1",
             ("llama3.1", "llama3.2", "llama3", "qwen2.5",
              "mistral", "gemma2", "phi3", "deepseek-r1"),
             requires_key=False, is_local=True,
             docs="https://github.com/ollama/ollama/blob/main/docs/openai.md"),
    Provider("vllm", "vLLM (local)", "http://localhost:8000/v1", "VLLM_API_KEY",
             "", requires_key=False, is_local=True, docs="https://docs.vllm.ai"),
    Provider("lmstudio", "LM Studio (local)", "http://localhost:1234/v1",
             "LMSTUDIO_API_KEY", "", requires_key=False, is_local=True,
             docs="https://lmstudio.ai/docs/local-server"),
    Provider("llamacpp", "llama.cpp (local)", "http://localhost:8080/v1",
             "LLAMACPP_API_KEY", "", requires_key=False, is_local=True,
             docs="https://github.com/ggml-org/llama.cpp"),
)

_REGISTRY: dict[str, Provider] = {p.id: p for p in _BUILTINS}

# Retired NVIDIA NIM model ids that now return HTTP 410 Gone / 404 on
# integrate.api.nvidia.com/v1. Persisted settings.json files and stale client
# overrides referencing these ids are transparently migrated to the current
# NVIDIA NIM default so existing installs self-heal on upgrade.
RETIRED_NVIDIA_MODELS: frozenset[str] = frozenset({
    "z-ai/glm-5.2",
    "deepseek-ai/deepseek-r1",
    "meta/llama-3.3-70b-instruct",
    "meta/llama-3.1-8b-instruct",
    "qwen/qwen2.5-coder-32b-instruct",
    "nvidia/llama-3.1-nemotron-70b-instruct",
    "openai/gpt-oss-120b",
    "mistralai/mixtral-8x22b-instruct-v0.1",
})

# The default provider for the whole app. Ships with NVIDIA NIM, whose catalog
# fronts the GLM-5.2 flagship the app selects on first launch; override with
# LLM_PROVIDER. LLM_BASE_URL / LLM_API_KEY let a user point the default at any
# custom OpenAI-compatible endpoint.
DEFAULT_PROVIDER_ID_ENV = "LLM_PROVIDER"
CUSTOM_BASE_URL_ENV = "LLM_BASE_URL"
CUSTOM_KEY_ENV = "LLM_API_KEY"
_FALLBACK_DEFAULT = "nvidia"


def default_provider_id() -> str:
    return (os.getenv(DEFAULT_PROVIDER_ID_ENV) or _FALLBACK_DEFAULT).strip() or _FALLBACK_DEFAULT


def list_providers() -> list[Provider]:
    return list(_REGISTRY.values())


def get_provider(provider_id: str | None = None) -> Provider:
    """Resolve a provider by id. Falls back to the configured default.

    Unknown ids resolve to a synthetic 'custom' provider driven purely by the
    LLM_BASE_URL / LLM_API_KEY env vars, so a user can use any endpoint without a
    code change.
    """
    pid = (provider_id or default_provider_id()).strip()
    if pid in _REGISTRY:
        return _REGISTRY[pid]
    return Provider(pid, pid, os.getenv(CUSTOM_BASE_URL_ENV) or None,
                    CUSTOM_KEY_ENV, os.getenv("LLM_MODEL", ""), requires_key=False)
