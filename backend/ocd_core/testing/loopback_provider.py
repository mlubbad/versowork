"""Loopback deterministic OpenAI-compatible streaming provider fixture.

Runs an in-process ``ThreadingHTTPServer`` bound to ``127.0.0.1:0`` so tests and CI gates
can drive the real OpenAI Python SDK, FastAPI ``/agent/turn`` SSE pipeline, and React
client together without external network access or production credentials.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class ScriptedTurn:
    text: str = ""
    reasoning: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    chunk_delay_s: float = 0.0
    status_code: int = 200
    error_message: str = ""


class LoopbackLLMServer:
    """Ephemeral 127.0.0.1 OpenAI-compatible ``/v1`` server with deterministic SSE streaming."""

    def __init__(self, models: list[str] | None = None):
        self.models = models or ["loopback-coder-v1", "loopback-fast-v1"]
        self._queue: list[ScriptedTurn] = []
        self._override: ScriptedTurn | None = None
        self._default_text = "Deterministic loopback response."
        self.recorded_requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if not self._server:
            raise RuntimeError("LoopbackLLMServer has not been started")
        addr = self._server.server_address
        return f"http://{str(addr[0])}:{int(addr[1])}/v1"

    def queue_turn(self, turn: ScriptedTurn) -> None:
        with self._lock:
            self._queue.append(turn)

    def queue_text(self, text: str, *, reasoning: str = "", chunk_delay_s: float = 0.0) -> None:
        self.queue_turn(ScriptedTurn(text=text, reasoning=reasoning, chunk_delay_s=chunk_delay_s))

    def queue_tool_call(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        call_id: str | None = None,
        chunk_delay_s: float = 0.0,
    ) -> None:
        self.queue_turn(
            ScriptedTurn(
                tool_calls=[
                    {
                        "id": call_id or f"call_{uuid.uuid4().hex[:10]}",
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    }
                ],
                chunk_delay_s=chunk_delay_s,
            )
        )

    def set_override(self, turn: ScriptedTurn | None) -> None:
        with self._lock:
            self._override = turn

    def _pop_turn(self, payload: dict[str, Any] | None = None) -> ScriptedTurn:
        has_tools = bool((payload or {}).get("tools"))
        with self._lock:
            if self._override is not None:
                return self._override
            if self._queue:
                # If the agent runs an internal non-tool planning pass (High/Extra/Max effort)
                # while the next scripted turn expects tool execution, emit a deterministic plan
                # without consuming the tool-call turn.
                if self._queue[0].tool_calls and not has_tools:
                    return ScriptedTurn(text="1. Read target context\n2. Execute requested action")
                return self._queue.pop(0)
            return ScriptedTurn(text=self._default_text)

    def start(self) -> LoopbackLLMServer:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - BaseHTTPRequestHandler signature
                return

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/v1/models":
                    body = json.dumps(
                        {
                            "object": "list",
                            "data": [
                                {"id": m, "object": "model", "owned_by": "versowork-loopback"}
                                for m in outer.models
                            ],
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_error(404)

            def do_POST(self) -> None:
                if not self.path.startswith("/v1/chat/completions"):
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                with outer._lock:
                    outer.recorded_requests.append(payload)

                turn = outer._pop_turn(payload)
                if turn.status_code != 200:
                    err = json.dumps(
                        {"error": {"message": turn.error_message or "Loopback error", "type": "api_error"}}
                    ).encode("utf-8")
                    self.send_response(turn.status_code)
                    self.send_header("Content-Type", "application/json")
                    if turn.status_code == 429:
                        self.send_header("Retry-After", "0")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                model = payload.get("model") or outer.models[0]
                cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
                created = int(time.time())

                if not payload.get("stream"):
                    msg: dict[str, Any] = {"role": "assistant", "content": turn.text or None}
                    if turn.tool_calls:
                        msg["tool_calls"] = [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {"name": tc["name"], "arguments": tc["arguments"]},
                            }
                            for tc in turn.tool_calls
                        ]
                    resp = json.dumps(
                        {
                            "id": cid,
                            "object": "chat.completion",
                            "created": created,
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": msg,
                                    "finish_reason": "tool_calls" if turn.tool_calls else "stop",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                def send_chunk(delta: dict[str, Any], finish_reason: str | None = None) -> bool:
                    frame = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                    }
                    data = f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode()
                    try:
                        self.wfile.write(data)
                        self.wfile.flush()
                        return True
                    except BrokenPipeError:
                        return False

                if not send_chunk({"role": "assistant"}):
                    return
                if turn.reasoning:
                    if turn.chunk_delay_s > 0:
                        time.sleep(turn.chunk_delay_s)
                    if not send_chunk({"reasoning_content": turn.reasoning}):
                        return

                if turn.tool_calls:
                    for idx, tc in enumerate(turn.tool_calls):
                        if turn.chunk_delay_s > 0:
                            time.sleep(turn.chunk_delay_s)
                        ok = send_chunk(
                            {
                                "tool_calls": [
                                    {
                                        "index": idx,
                                        "id": tc["id"],
                                        "type": "function",
                                        "function": {"name": tc["name"], "arguments": tc["arguments"]},
                                    }
                                ]
                            }
                        )
                        if not ok:
                            return
                    send_chunk({}, finish_reason="tool_calls")
                else:
                    # Stream in small deterministic slices so mid-stream cancellation is testable
                    words = turn.text.split(" ") if turn.text else []
                    for i, w in enumerate(words):
                        if turn.chunk_delay_s > 0:
                            time.sleep(turn.chunk_delay_s)
                        piece = w if i == 0 else f" {w}"
                        if not send_chunk({"content": piece}):
                            return
                    send_chunk({}, finish_reason="stop")

                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except BrokenPipeError:
                    return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def __enter__(self) -> LoopbackLLMServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()
