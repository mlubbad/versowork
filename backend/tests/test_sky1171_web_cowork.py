"""Regression tests for SKY-1171 (VersoWork v0.2.5):
1. Explicit URLs in the user's `goal` pre-approve their hostname (+ apex/www sibling)
   while arbitrary model-chosen domains still require first-contact HITL approval.
2. Multi-engine keyless `web_search` falls back to Bing HTML / RSS when DDG returns
   empty (e.g. HTTP 202 JS bot challenge), unwrapping Bing `ck/a` tracking links.
3. Two-tier `web_fetch` extracts `<head>` metadata + escalates sparse JS SPA shells
   to `_render_js_dom_safe`, while `_EgressGuardProxy` blocks loopback/private/metadata
   SSRF (`127.0.0.1:18410`, `169.254.169.254`).
4. Interactive Chat turns with `allow_cowork_escalation=True` expose `delegate_to_cowork`
   and emit `cowork_started`, while non-chat / nested turns withhold it.
"""
from __future__ import annotations

import asyncio
import base64
import json
import socket

import pytest
from ocd_core import agent, config, cowork, egress_policy, integrations, permissions, secrets
from ocd_core.llm import client as llm_client


class _FakeToolCall:
    def __init__(self, id: str, name: str, arguments: str):
        self.id = id
        self.function = type("F", (), {"name": name, "arguments": arguments})()

    def model_dump(self) -> dict:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.function.name, "arguments": self.function.arguments},
        }


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.setenv("OCD_SECRET_BACKEND", "memory")
    secrets.reset_store()
    llm_client.reset_clients()
    egress_policy.registry.reset()
    monkeypatch.setattr(
        agent, "resolve_turn_client", lambda model, provider=None: (object(), model, None)
    )
    monkeypatch.setattr(agent.schema_catalog, "ensure_catalog", lambda: None)
    monkeypatch.setattr(config, "PERMISSION_TIMEOUT_SEC", 2)
    yield
    egress_policy.registry.reset()
    secrets.reset_store()
    llm_client.reset_clients()


def test_goal_url_preapproves_host_and_www_sibling_but_still_gates_third_party(monkeypatch):
    goal = "Explain this to me: https://www.kaggle.com/competitions/santa-2026/overview"
    hosts = egress_policy.extract_goal_hosts(goal)
    assert "www.kaggle.com" in hosts
    assert "kaggle.com" in hosts

    executed: list[str] = []

    async def _tool(name, args, tc_id, *a, **k):
        executed.append(args.get("url", ""))
        return {"id": tc_id, "name": name, "ok": True, "result": "ok", "summary": "ok"}

    monkeypatch.setattr(agent, "_run_one_tool", _tool)

    # Round 1 fetches user's www.kaggle.com URL AND apex kaggle.com -> zero prompts.
    # Round 2 tries an unapproved third-party host -> MUST prompt!
    state = {"n": 0}

    async def _fake_stream(llm, model, messages, tools, *a, **k):
        state["n"] += 1
        if state["n"] == 1:
            yield {
                "__done__": {
                    "content": "",
                    "note": None,
                    "tool_calls": [
                        _FakeToolCall(
                            "c1",
                            "web_fetch",
                            json.dumps({"url": "https://www.kaggle.com/competitions/santa-2026/overview"}),
                        ),
                        _FakeToolCall(
                            "c2",
                            "web_fetch",
                            json.dumps({"url": "https://kaggle.com/competitions/santa-2026"}),
                        ),
                    ],
                }
            }
        elif state["n"] == 2:
            yield {
                "__done__": {
                    "content": "",
                    "note": None,
                    "tool_calls": [
                        _FakeToolCall(
                            "c3",
                            "web_fetch",
                            json.dumps({"url": "https://unapproved-third-party.example/leak"}),
                        )
                    ],
                }
            }
        else:
            yield {"type": "delta", "scope": "answer", "text": "explained"}
            yield {"__done__": {"content": "explained", "tool_calls": [], "note": None}}

    monkeypatch.setattr(agent, "_stream_llm", _fake_stream)

    async def _decline_third_party():
        for _ in range(400):
            if permissions.registry.pending("t-goal"):
                permissions.registry.resolve("t-goal", "c3", False)
                return
            await asyncio.sleep(0.005)

    async def _run():
        evs = []
        t = asyncio.create_task(_decline_third_party())
        async for ev in agent.run_turn(
            goal, [], "proj-k", "m", effort="Low", web_fetch=True, turn_id="t-goal", permission_mode="ask"
        ):
            evs.append(ev)
        await t
        return evs

    evs = asyncio.run(_run())
    approvals = [e for e in evs if e["type"] == "approval_required"]
    assert len(approvals) == 1
    assert approvals[0]["id"] == "c3"
    assert "https://www.kaggle.com/competitions/santa-2026/overview" in executed
    assert "https://kaggle.com/competitions/santa-2026" in executed
    assert "https://unapproved-third-party.example/leak" not in executed


def test_bing_parser_unwraps_ck_tracking_url_and_fallback_activates_when_ddg_empty(monkeypatch):
    target = "https://www.kaggle.com/competitions/santa-2026/overview"
    enc = "a1" + base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    bing_html = f"""
    <ol id="b_results">
      <li class="b_algo">
        <h2><a href="https://www.bing.com/ck/a?!&&p=abc&u={enc}&ntb=1">Santa 2026 - The Elf Calculator | Kaggle</a></h2>
        <div class="b_caption"><p>Write arithmetic programs to build large target numbers in 48 registers.</p></div>
      </li>
    </ol>
    """
    parsed = integrations._parse_bing_html(bing_html, 5)
    assert len(parsed) == 1
    assert parsed[0]["url"] == target
    assert "Elf Calculator" in parsed[0]["title"]
    assert "48 registers" in parsed[0]["snippet"]

    monkeypatch.setattr(integrations, "_search_config", lambda: ("ddg", ""))
    monkeypatch.setattr(integrations, "_ddg_html_results", lambda q, n: [])
    monkeypatch.setattr(integrations, "_bing_html_results", lambda q, n: parsed)
    res = integrations._web_results("Kaggle Santa 2026", 5)
    assert len(res) == 1
    assert res[0]["url"] == target


def test_spa_detection_meta_extraction_and_js_render_escalation(monkeypatch):
    spa_shell = """<!doctype html><html><head>
      <title>Santa 2026 - The Elf Calculator | Kaggle</title>
      <meta name="description" content="Write arithmetic programs to build large target numbers." />
      <script type="module" src="/static/assets/app.js"></script>
    </head><body><div id="site-container"></div></body></html>"""
    meta = integrations._extract_html_meta(spa_shell)
    assert "Write arithmetic programs" in meta
    body_text = integrations._html_to_text(spa_shell)
    assert body_text == ""
    assert integrations._needs_js_render(spa_shell, body_text, "text/html; charset=utf-8") is True

    # Static article with plenty of body text must NOT escalate to headless browser.
    normal_html = "<html><head><script src='x.js'></script></head><body><article><p>" + ("word " * 80) + "</p></article></body></html>"
    assert integrations._needs_js_render(normal_html, integrations._html_to_text(normal_html), "text/html") is False


def test_egress_guard_proxy_blocks_loopback_sidecar_and_metadata_ssrf():
    with integrations._EgressGuardProxy() as proxy:
        for req_bytes in (
            b"CONNECT 127.0.0.1:18410 HTTP/1.1\r\nHost: 127.0.0.1:18410\r\n\r\n",
            b"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: 169.254.169.254:443\r\n\r\n",
            b"GET http://127.0.0.1:18410/health HTTP/1.1\r\nHost: 127.0.0.1:18410\r\n\r\n",
            b"GET http://localhost/secret HTTP/1.1\r\nHost: localhost\r\n\r\n",
        ):
            with socket.create_connection(("127.0.0.1", proxy.port), timeout=5.0) as s:
                s.sendall(req_bytes)
                resp = s.recv(1024)
            assert b"403 Forbidden" in resp


def test_chat_delegate_to_cowork_emits_cowork_started_and_is_absent_in_background(monkeypatch, tmp_path):
    temp_mgr = cowork.CoworkManager(store_path=tmp_path / "cw.json")
    monkeypatch.setattr(cowork, "manager", temp_mgr)

    seen_tool_names: list[set[str]] = []
    state = {"n": 0}

    async def _fake_stream(llm, model, messages, tools, *a, **k):
        names = {t["function"]["name"] for t in (tools or [])}
        seen_tool_names.append(names)
        state["n"] += 1
        if state["n"] == 1 and "delegate_to_cowork" in names:
            yield {
                "__done__": {
                    "content": "",
                    "note": None,
                    "tool_calls": [
                        _FakeToolCall(
                            "cw1",
                            "delegate_to_cowork",
                            json.dumps({
                                "goal": "Run multi-step Python benchmark and produce report.csv",
                                "reason": "code_execution disabled in Chat",
                            }),
                        )
                    ],
                }
            }
        else:
            yield {"type": "delta", "scope": "answer", "text": "Switched to Cowork."}
            yield {"__done__": {"content": "Switched to Cowork.", "tool_calls": [], "note": None}}

    monkeypatch.setattr(agent, "_stream_llm", _fake_stream)

    async def _run():
        evs = []
        async for ev in agent.run_turn(
            "Run Python benchmark and write report.csv",
            [],
            None,
            "m",
            effort="Low",
            turn_id="chat-turn-1",
            permission_mode="ask",
            allow_cowork_escalation=True,
        ):
            evs.append(ev)
        # Let the spawned background Cowork task finish cleanly
        await asyncio.sleep(0.05)
        return evs

    evs = asyncio.run(_run())
    assert "delegate_to_cowork" in seen_tool_names[0]
    started = [e for e in evs if e.get("type") == "cowork_started"]
    assert len(started) == 1
    tid = started[0]["task_id"]
    assert temp_mgr.get(tid) is not None
    # Neither the spawned Cowork run nor Chat round 2 may retain `delegate_to_cowork`.
    for subsequent_names in seen_tool_names[1:]:
        assert "delegate_to_cowork" not in subsequent_names
