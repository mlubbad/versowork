"""Model capability catalog (Phase 1).

A best-effort, offline capability lookup keyed by model-name patterns: context
window, max output, and whether the model supports vision, tool calling, and
native reasoning/thinking. The agent uses this to adapt (e.g. skip tools for a
model that can't call them, size the context budget, map effort to native
thinking). Values are conservative defaults; a provider's live /models endpoint
can refine them later.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Capabilities:
    context_window: int = 8192
    max_output: int = 4096
    vision: bool = False
    tools: bool = True
    reasoning: bool = False
    # Explicit 5-dimension coding capability matrix (VersoWork Code Phase 1):
    # never promise that every BYOK/chat model supports inline Tab completion or embeddings.
    chat: bool = True
    tool_calls: bool | None = None
    edit_review: bool | None = None
    inline_completion: bool = False
    embeddings: bool = False

    def to_dict(self) -> dict:
        tc = self.tools if self.tool_calls is None else self.tool_calls
        er = (self.chat and tc) if self.edit_review is None else self.edit_review
        return {
            "context_window": self.context_window,
            "max_output": self.max_output,
            "vision": self.vision,
            "tools": self.tools,
            "reasoning": self.reasoning,
            "chat": self.chat,
            "tool_calls": tc,
            "edit_review": er,
            "inline_completion": self.inline_completion,
            "embeddings": self.embeddings,
        }


# Ordered (substring-or-prefix, Capabilities) rules; first match wins. Patterns are
# lowercased and matched against the bare model name (any 'provider/' prefix stripped).
_RULES: tuple[tuple[str, Capabilities], ...] = (
    ("gpt-6", Capabilities(400_000, 128_000, vision=True, tools=True, reasoning=True)),
    ("gpt-5", Capabilities(400_000, 128_000, vision=True, tools=True, reasoning=True)),
    ("gpt-4o", Capabilities(128_000, 16_384, vision=True, tools=True)),
    ("o4", Capabilities(200_000, 100_000, vision=True, tools=True, reasoning=True)),
    ("o3", Capabilities(200_000, 100_000, tools=True, reasoning=True)),
    ("o1", Capabilities(200_000, 100_000, tools=True, reasoning=True)),
    ("claude-fable", Capabilities(1_000_000, 128_000, vision=True, tools=True, reasoning=True)),
    ("claude-mythos", Capabilities(1_000_000, 128_000, vision=True, tools=True, reasoning=True)),
    ("claude-opus-4", Capabilities(1_000_000, 128_000, vision=True, tools=True, reasoning=True)),
    ("claude-sonnet-5", Capabilities(1_000_000, 128_000, vision=True, tools=True, reasoning=True)),
    ("claude-sonnet-4-6", Capabilities(1_000_000, 128_000, vision=True, tools=True, reasoning=True)),
    ("claude-haiku-4", Capabilities(200_000, 64_000, vision=True, tools=True, reasoning=True)),
    ("claude", Capabilities(200_000, 64_000, vision=True, tools=True, reasoning=True)),
    ("glm-5", Capabilities(200_000, 128_000, tools=True, reasoning=True)),
    ("glm-4v", Capabilities(8_192, 4_096, vision=True, tools=True)),
    ("glm-4-plus", Capabilities(128_000, 4_096, tools=True)),
    ("glm-4-long", Capabilities(1_000_000, 4_096, tools=True)),
    ("glm-4.5", Capabilities(128_000, 4_096, tools=True, reasoning=True)),
    ("glm-4", Capabilities(128_000, 4_096, tools=True)),
    # Gemini ids appear bare (Gemini API) and google/-prefixed (Vertex AI); the
    # prefix strip below makes one rule set serve both.
    ("gemini-3", Capabilities(1_000_000, 65_536, vision=True, tools=True, reasoning=True)),
    ("gemini-2.5", Capabilities(1_000_000, 65_536, vision=True, tools=True, reasoning=True)),
    ("gemini", Capabilities(1_000_000, 8_192, vision=True, tools=True)),
    ("nemotron-3.5-super-vl", Capabilities(262_144, 32_768, vision=True, tools=True, reasoning=True)),
    ("nemotron-3-ultra", Capabilities(262_144, 32_768, tools=True, reasoning=True)),
    ("nemotron-3.5", Capabilities(131_072, 16_384, tools=True, reasoning=True)),
    ("nemotron-3", Capabilities(131_072, 16_384, tools=True, reasoning=True)),
    ("inkling-2", Capabilities(131_072, 16_384, tools=True, reasoning=True)),
    ("laguna", Capabilities(131_072, 8_192, tools=True, reasoning=False, inline_completion=True)),
    ("codestral", Capabilities(256_000, 32_768, tools=True, reasoning=False, inline_completion=True)),
    ("qwen2.5-coder", Capabilities(131_072, 16_384, tools=True, reasoning=False, inline_completion=True)),
    ("text-embedding", Capabilities(8_192, 0, tools=False, chat=False, tool_calls=False, edit_review=False, embeddings=True)),
    ("nv-embed", Capabilities(8_192, 0, tools=False, chat=False, tool_calls=False, edit_review=False, embeddings=True)),
    ("nomic-embed", Capabilities(8_192, 0, tools=False, chat=False, tool_calls=False, edit_review=False, embeddings=True)),
    ("bge-", Capabilities(8_192, 0, tools=False, chat=False, tool_calls=False, edit_review=False, embeddings=True)),
    ("mistral-large-4", Capabilities(262_144, 32_768, tools=True, reasoning=True)),
    ("kimi-k3", Capabilities(131_072, 16_384, tools=True, reasoning=True)),
    ("minimax-m3", Capabilities(131_072, 16_384, tools=True, reasoning=True)),
    ("deepseek-reasoner", Capabilities(64_000, 8_192, tools=False, reasoning=True)),
    ("deepseek", Capabilities(64_000, 8_192, tools=True)),
    ("qwen", Capabilities(131_072, 8_192, tools=True)),
    ("llama-3.3", Capabilities(131_072, 8_192, tools=True)),
    ("llama3.1", Capabilities(131_072, 8_192, tools=True)),
    ("llama", Capabilities(8_192, 4_096, tools=True)),
    ("mistral", Capabilities(131_072, 8_192, tools=True)),
    ("mixtral", Capabilities(32_768, 8_192, tools=True)),
)

_DEFAULT = Capabilities()


def capabilities(model: str) -> Capabilities:
    """Best-effort capabilities for a model name (offline heuristic)."""
    name = (model or "").split("/")[-1].strip().lower()
    for pattern, caps in _RULES:
        if pattern in name:
            return caps
    return _DEFAULT


def context_window(model: str) -> int:
    return capabilities(model).context_window


def supports_tools(model: str) -> bool:
    return capabilities(model).tools


def supports_vision(model: str) -> bool:
    return capabilities(model).vision


def supports_reasoning(model: str) -> bool:
    return capabilities(model).reasoning
