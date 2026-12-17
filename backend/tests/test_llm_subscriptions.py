"""End-to-end & concurrency tests for Consumer/Team Subscription Auth (SKY-1182).

Covers:
  1. Claude Pro/Max/Team subscription (PKCE code#state exchange, setup-token,
     local ~/.claude import, RLock serialized refresh, Bearer + beta headers).
  2. ChatGPT Plus/Pro/Team Codex subscription (PKCE callback, automatic
     device-code fallback when :1455 is busy, ~/.codex import, JWT workspace
     extraction, /backend-api/codex/responses SSE text + reasoning + tool calls,
     and live /models catalog discovery).
  3. Google Gemini subscription (ephemeral 127.0.0.1 loopback callback server
     round-trip, loadCodeAssist project discovery, ~/.gemini import, Cloud Code
     v1internal SSE streaming + thoughtSignature replay + host failover).
"""
from __future__ import annotations

import base64
import json
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ocd_core import llm, secrets
from ocd_core.llm import client as llm_client
from ocd_core.llm import subscriptions as subs


def _fake_jwt(payload: dict) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    bdy = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{hdr}.{bdy}.sig"


@pytest.fixture(autouse=True)
def _isolated_secrets(monkeypatch):
    monkeypatch.setenv("OCD_SECRET_BACKEND", "memory")
    secrets.reset_store()
    llm_client.reset_clients()
    yield
    for pid in subs.SUBSCRIPTION_PROVIDERS:
        subs._cancel_flows_for_provider(pid)
    secrets.reset_store()
    llm_client.reset_clients()


@pytest.fixture
def api_client():
    from app.routes import providers as providers_route

    app = FastAPI()
    app.include_router(providers_route.router)
    return TestClient(app)


def test_subscription_providers_registered_without_secret_leaks(api_client):
    rows = api_client.get("/providers").json()
    by_id = {r["id"]: r for r in rows}
    for pid in ("claude-subscription", "openai-codex", "gemini-subscription"):
        assert pid in by_id
        assert by_id[pid]["auth_mode"] == "subscription"
        assert by_id[pid]["has_key"] is False
        assert by_id[pid]["subscription"]["connected"] is False
        assert "access_token" not in json.dumps(by_id[pid])


@respx.mock
def test_claude_pkce_exchange_setup_token_and_serialized_refresh(api_client):
    tok1 = f"claude_acc_{uuid.uuid4().hex}"
    ref1 = f"claude_ref_{uuid.uuid4().hex}"
    respx.post(subs.CLAUDE_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={"access_token": tok1, "refresh_token": ref1, "expires_in": 3600},
        )
    )
    respx.get(subs.CLAUDE_BOOTSTRAP_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "oauth_account": {
                    "account_email": "dev@example.com",
                    "account_uuid": "11111111-2222-4333-8444-555555555555",
                    "organization_rate_limit_tier": "claude_max_20x",
                }
            },
        )
    )

    started = api_client.post("/providers/claude-subscription/oauth/start", json={}).json()
    assert started["mode"] == "paste_code"
    state = parse_qs(urlparse(started["auth_url"]).query)["state"][0]

    done = api_client.post(
        "/providers/claude-subscription/oauth/complete",
        json={"code": f"authcode123#{state}", "flow_id": started["flow_id"]},
    )
    assert done.status_code == 200
    body = done.json()
    assert body["has_key"] is True
    assert body["subscription"]["email"] == "dev@example.com"
    assert "max" in body["subscription"]["plan"].lower()

    # Force expiry and fire 8 concurrent threads: RLock must issue ONLY 1 refresh POST!
    sess = subs.get_subscription_session("claude-subscription")
    assert sess is not None
    sess["expires_at"] = time.time() - 10
    subs.save_subscription_session("claude-subscription", sess)

    tok2 = f"claude_acc_rotated_{uuid.uuid4().hex}"
    ref2 = f"claude_ref_rotated_{uuid.uuid4().hex}"
    refresh_calls = 0

    def _refresh_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        refresh_calls += 1
        time.sleep(0.03)
        return httpx.Response(
            200,
            json={"access_token": tok2, "refresh_token": ref2, "expires_in": 3600},
        )

    respx.post(subs.CLAUDE_TOKEN_URL).mock(side_effect=_refresh_handler)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(lambda _: subs.get_valid_session("claude-subscription")["access_token"], range(8))
        )
    assert all(r == tok2 for r in results)
    assert refresh_calls == 1

    # Direct setup-token paste + disconnect
    setup_tok = "sk-ant-" + "oat01-" + uuid.uuid4().hex
    st_res = api_client.post(
        "/providers/claude-subscription/oauth/complete",
        json={"code": setup_tok},
    )
    assert st_res.status_code == 200
    assert st_res.json()["subscription"]["source"] == "setup_token"

    disc = api_client.delete("/providers/claude-subscription/oauth")
    assert disc.status_code == 200
    assert disc.json()["has_key"] is False


@respx.mock
def test_codex_import_device_fallback_and_responses_sse_streaming(api_client, monkeypatch, tmp_path):
    monkeypatch.setenv("OCD_ALLOW_LOCAL_PROBE", "1")
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))

    exp_ts = int(time.time()) + 3600
    jwt_tok = _fake_jwt({
        "exp": exp_ts,
        "email": "founder@sky-develop.net",
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct_sky_99",
            "chatgpt_plan_type": "pro",
            "chatgpt_data_residency": "us",
        },
    })
    (codex_dir / "auth.json").write_text(
        json.dumps({
            "tokens": {
                "access_token": jwt_tok,
                "refresh_token": f"codex_ref_{uuid.uuid4().hex}",
                "id_token": jwt_tok,
            }
        }),
        encoding="utf-8",
    )

    imp = api_client.post("/providers/openai-codex/oauth/import-local")
    assert imp.status_code == 200
    assert imp.json()["subscription"]["email"] == "founder@sky-develop.net"
    assert imp.json()["subscription"]["plan"] == "ChatGPT Pro"

    # Verify live /models catalog discovery sends ChatGPT-Account-ID header
    seen_headers: dict[str, str] = {}

    def _models_handler(req: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(req.headers))
        return httpx.Response(
            200,
            json={
                "models": [
                    {"slug": "gpt-6-sol", "priority": 1, "visibility": "visible"},
                    {"slug": "gpt-5.4", "priority": 2, "visibility": "visible"},
                    {"slug": "internal-hidden", "priority": 0, "visibility": "hidden"},
                ]
            },
        )

    respx.get(f"{subs.CODEX_BASE_URL}/models").mock(side_effect=_models_handler)
    avail = api_client.get("/providers/openai-codex/available-models").json()
    assert avail["ok"] is True
    assert avail["models"] == ["gpt-6-sol", "gpt-5.4"]
    assert seen_headers.get("chatgpt-account-id") == "acct_sky_99"
    assert seen_headers.get("x-openai-internal-codex-residency") == "us"

    # Verify Responses API SSE streaming: reasoning + text + reserved tool_search unaliasing!
    sse_lines = [
        'data: {"type":"response.reasoning_summary_text.delta","delta":"Checking repo..."}',
        'data: {"type":"response.output_text.delta","delta":"Running search. "}',
        'data: {"type":"response.output_item.added","item":{"id":"fc_1","call_id":"call_abc","type":"function_call","name":"vw_tool_search"}}',
        'data: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"{\\"query\\":\\"auth\\"}"}',
        'data: {"type":"response.completed","response":{"usage":{"input_tokens":120,"output_tokens":45,"input_tokens_details":{"cached_tokens":80}}}}',
        "data: [DONE]",
    ]
    respx.post(f"{subs.CODEX_BASE_URL}/responses").mock(
        return_value=httpx.Response(
            200,
            content=("\n".join(sse_lines) + "\n").encode("utf-8"),
            headers={"Content-Type": "text/event-stream"},
        )
    )

    client = llm.get_client("openai-codex")
    chunks = list(
        client.chat.completions.create(
            model="gpt-6-sol",
            stream=True,
            messages=[
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Find auth module"},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "tool_search",
                        "description": "Search deferred tools",
                        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
                    },
                }
            ],
            reasoning_effort="medium",
        )
    )

    text_out = "".join(
        c.choices[0].delta.content for c in chunks if c.choices and c.choices[0].delta.content
    )
    think_out = "".join(
        c.choices[0].delta.reasoning_content
        for c in chunks
        if c.choices and c.choices[0].delta.reasoning_content
    )
    tool_deltas = [
        tc
        for c in chunks
        if c.choices and c.choices[0].delta.tool_calls
        for tc in c.choices[0].delta.tool_calls
    ]
    assert text_out == "Running search. "
    assert think_out == "Checking repo..."
    assert tool_deltas[0].function.name == "tool_search"
    assert "".join(tc.function.arguments or "" for tc in tool_deltas) == '{"query":"auth"}'
    assert chunks[-1].choices[0].finish_reason == "tool_calls"
    assert chunks[-1].usage.prompt_tokens == 120

    # Verify automatic Device-Code fallback when port 1455 is already occupied
    respx.post(subs.CODEX_DEVICE_USERCODE_URL).mock(
        return_value=httpx.Response(
            200,
            json={"user_code": "ABCD-1234", "device_auth_id": "dev_99", "interval": 60},
        )
    )
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        try:
            blocker.bind(("127.0.0.1", subs.CODEX_CALLBACK_PORT))
            blocker.listen(1)
            port_bound = True
        except OSError:
            port_bound = False
        flow_resp = api_client.post(
            "/providers/openai-codex/oauth/start",
            json={"prefer_device_code": not port_bound},
        ).json()
        assert flow_resp["mode"] == "device_code"
        assert flow_resp["user_code"] == "ABCD-1234"
    finally:
        blocker.close()


@respx.mock
def test_gemini_loopback_callback_failover_and_thought_signature_replay(api_client):
    gem_tok = f"gem_acc_{uuid.uuid4().hex}"
    gem_ref = f"gem_ref_{uuid.uuid4().hex}"
    respx.post(subs.GOOGLE_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={"access_token": gem_tok, "refresh_token": gem_ref, "expires_in": 3600},
        )
    )
    respx.get(subs.GOOGLE_USERINFO_URL).mock(
        return_value=httpx.Response(200, json={"email": "architect@sky-develop.net"})
    )
    respx.post("https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist").mock(
        return_value=httpx.Response(
            200,
            json={
                "cloudaicompanionProject": {"id": "cc-sky-proj-42"},
                "currentTier": {"id": "standard-tier"},
            },
        )
    )

    started = api_client.post("/providers/gemini-subscription/oauth/start", json={}).json()
    assert started["mode"] == "loopback"
    qs = parse_qs(urlparse(started["auth_url"]).query)
    redirect_uri = qs["redirect_uri"][0]
    state = qs["state"][0]

    # Exercise the real ephemeral loopback HTTP callback listener over TCP!
    import urllib.request

    with urllib.request.urlopen(f"{redirect_uri}?code=google_code_77&state={state}", timeout=5) as cb:
        assert cb.status == 200
        assert b"Signed in to VersoWork" in cb.read()

    polled = api_client.get(f"/providers/oauth/flows/{started['flow_id']}").json()
    assert polled["status"] == "completed"
    assert polled["account"]["email"] == "architect@sky-develop.net"

    # First host 503 -> automatic failover to second host 200 with thought + functionCall + thoughtSignature!
    respx.post("https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse").mock(
        return_value=httpx.Response(503, text="capacity unavailable")
    )
    gem_sse = [
        "data: " + json.dumps({
            "response": {
                "candidates": [{
                    "content": {
                        "parts": [
                            {"thought": True, "text": "Inspecting schema..."},
                            {
                                "functionCall": {"name": "read_schema", "args": {"table": "users"}},
                                "thoughtSignature": "sig_opaque_v3",
                            },
                        ]
                    }
                }],
                "usageMetadata": {"promptTokenCount": 55, "candidatesTokenCount": 22},
            }
        }),
        "data: [DONE]",
    ]
    captured_envelopes: list[dict] = []

    def _gem_stream_handler(req: httpx.Request) -> httpx.Response:
        captured_envelopes.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            content=("\n".join(gem_sse) + "\n").encode("utf-8"),
            headers={"Content-Type": "text/event-stream"},
        )

    respx.post("https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse").mock(
        side_effect=_gem_stream_handler
    )

    gclient = llm.get_client("gemini-subscription")
    first_turn = gclient.chat.completions.create(
        model="gemini-3.1-pro-preview",
        stream=False,
        messages=[{"role": "user", "content": "Inspect users table"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "read_schema",
                    "description": "Read table schema",
                    "parameters": {
                        "$schema": "http://json-schema.org/draft-07/schema#",
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {"table": {"type": "string"}},
                    },
                },
            }
        ],
    )
    assert first_turn.choices[0].finish_reason == "tool_calls"
    tc = first_turn.choices[0].message.tool_calls[0]
    assert tc.function.name == "read_schema"
    assert captured_envelopes[0]["project"] == "cc-sky-proj-42"

    # Follow-up turn must replay `thoughtSignature` on the model's functionCall part!
    gclient.chat.completions.create(
        model="gemini-3.1-pro-preview",
        stream=False,
        messages=[
            {"role": "user", "content": "Inspect users table"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": tc.id, "content": "id INT, email TEXT"},
        ],
    )
    model_turn_parts = captured_envelopes[1]["request"]["contents"][1]["parts"]
    assert model_turn_parts[0]["thoughtSignature"] == "sig_opaque_v3"
