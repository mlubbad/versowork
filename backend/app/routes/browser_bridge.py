"""FastAPI HTTP + WebSocket routes for the VersoWork Browser Extension bridge (SKY-1151)."""
from __future__ import annotations

import json
import time
import uuid

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from ocd_core import agent, browser_bridge, events, observability, profile, settings
from pydantic import BaseModel, Field

from ..deps import current_user, require_workspace_role

router = APIRouter(prefix="/browser-bridge", tags=["browser-bridge"])


class PairExchangeRequest(BaseModel):
    code: str = Field(..., min_length=4, max_length=16)
    client_name: str = Field(default="VersoWork Browser Extension", max_length=80)
    browser_family: str = Field(default="chromium", max_length=32)


class BrowserPolicyUpdate(BaseModel):
    site_policy: str | None = None
    allowed_sites: list[str] | None = None
    blocked_sites: list[str] | None = None


class BrowserContextPush(BaseModel):
    kind: str = Field(default="page", max_length=32)
    url: str = Field(default="", max_length=1000)
    title: str = Field(default="Browser Page", max_length=300)
    content: str = Field(default="", max_length=50_000)
    selection: str = Field(default="", max_length=25_000)


class BrowserQuickAskRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8_000)
    url: str = Field(default="", max_length=1000)
    title: str = Field(default="", max_length=300)
    page_context: str = Field(default="", max_length=30_000)


def _require_extension_bridge_auth(
    request: Request,
    x_verso_bridge_token: str | None = Header(default=None),
) -> str:
    origin = request.headers.get("origin", "")
    if not browser_bridge.is_extension_origin(origin):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Forbidden origin: browser-bridge endpoints only accept paired browser extensions.",
        )
    if not browser_bridge.hub.verify_bridge_token(x_verso_bridge_token, origin=origin):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Missing or invalid VersoWork Browser Bridge token. Re-pair in VersoWork Settings.",
        )
    return origin


# ---- Desktop-authenticated control routes (protected by X-OCD-Token) ---- #

@router.get("/status")
def get_bridge_status(_: str = Depends(current_user)) -> dict:
    return browser_bridge.hub.status_snapshot()


@router.post("/pair/init")
def init_bridge_pairing(_: str = Depends(require_workspace_role("member"))) -> dict:
    res = browser_bridge.hub.init_pairing()
    observability.audit({"event": "browser_bridge_pair_init"})
    return res


@router.post("/revoke")
def revoke_bridge_pairing(_: str = Depends(require_workspace_role("member"))) -> dict:
    res = browser_bridge.hub.revoke_pairing()
    observability.audit({"event": "browser_bridge_revoked"})
    return res


@router.put("/policy")
def update_bridge_policy(
    body: BrowserPolicyUpdate,
    _: str = Depends(require_workspace_role("member")),
) -> dict:
    patch: dict = {}
    if body.site_policy is not None:
        if body.site_policy not in ("ask", "allow", "read_only"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid site_policy")
        patch["browser_site_policy"] = body.site_policy
    if body.allowed_sites is not None:
        patch["browser_allowed_sites"] = browser_bridge.sanitize_domain_list(body.allowed_sites)
    if body.blocked_sites is not None:
        patch["browser_blocked_sites"] = browser_bridge.sanitize_domain_list(body.blocked_sites)
    if patch:
        settings.save_settings(patch)
    return browser_bridge.hub.status_snapshot()


@router.get("/inbox")
def list_context_inbox(_: str = Depends(current_user)) -> dict:
    return {"items": browser_bridge.hub.list_inbox()}


@router.delete("/inbox/{item_id}")
def delete_context_inbox_item(item_id: str, _: str = Depends(current_user)) -> dict:
    removed = browser_bridge.hub.remove_inbox_item(item_id)
    return {"ok": removed}


# ---- Extension-authenticated routes (Origin + 6-digit code / Bridge Token) ---- #

@router.post("/pair/exchange")
def exchange_bridge_pairing(body: PairExchangeRequest, request: Request) -> dict:
    origin = request.headers.get("origin", "")
    try:
        res = browser_bridge.hub.exchange_pairing(
            body.code,
            origin=origin,
            client_name=body.client_name,
            browser_family=body.browser_family,
        )
        observability.audit({
            "event": "browser_bridge_paired",
            "origin": origin,
            "browser": body.browser_family,
        })
        return res
    except PermissionError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc


@router.get("/ping")
def extension_ping(origin: str = Depends(_require_extension_bridge_auth)) -> dict:
    s = settings.get_settings()
    return {
        "ok": True,
        "app": "VersoWork",
        "origin": origin,
        "model": s.get("model"),
        "provider": s.get("provider"),
        "site_policy": s.get("browser_site_policy", "ask"),
        "server_time": int(time.time()),
    }


@router.post("/context")
def extension_push_context(
    body: BrowserContextPush,
    _: str = Depends(_require_extension_bridge_auth),
) -> dict:
    decision, reason = browser_bridge.check_url_policy(body.url, "snapshot")
    if decision == "deny":
        raise HTTPException(status.HTTP_403_FORBIDDEN, reason)
    entry = browser_bridge.hub.push_context(body.model_dump())
    return {"ok": True, "item": entry}


@router.post("/quick-ask")
async def extension_quick_ask(
    body: BrowserQuickAskRequest,
    _: str = Depends(_require_extension_bridge_auth),
) -> dict:
    """Side-Panel mini-chat: answers questions about the open page using the user's
    configured VersoWork model/provider (Claude, Gemini, OpenAI, OpenRouter, or Ollama)."""
    if body.url:
        decision, reason = browser_bridge.check_url_policy(body.url, "snapshot")
        if decision == "deny":
            raise HTTPException(status.HTTP_403_FORBIDDEN, reason)

    s = settings.get_settings()
    wrapped_ctx = (
        browser_bridge.wrap_untrusted_dom(body.url, body.title or "Active Tab", body.page_context)
        if body.page_context.strip()
        else ""
    )
    composed_goal = f"{body.prompt.strip()}\n\n{wrapped_ctx}".strip()
    user_prof = profile.render(s.get("profile") or {})
    fold = events.AnswerAccumulator()
    err_text = None
    turn_id = "ext_" + uuid.uuid4().hex[:12]

    async for ev in agent.run_turn(
        composed_goal,
        [],
        "",
        s.get("model"),
        "",
        effort="Low",
        web_search=False,
        research=False,
        web_fetch=False,
        code_exec=False,
        bash=False,
        text_editor=False,
        memory=False,
        artifacts=False,
        subagents=False,
        provider=s.get("provider"),
        turn_id=turn_id,
        permission_mode="ask",
        user_profile=user_prof,
    ):
        if ev.get("type") == "error":
            err_text = ev.get("text")
        fold.feed(ev)

    if err_text and not fold.answer.strip():
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, err_text)
    return {
        "ok": True,
        "answer": fold.answer.strip(),
        "model": s.get("model"),
        "provider": s.get("provider"),
    }


@router.websocket("/ws")
async def extension_websocket(ws: WebSocket) -> None:
    origin = ws.headers.get("origin", "")
    if not browser_bridge.is_extension_origin(origin):
        await ws.close(code=4003, reason="Forbidden origin")
        return

    header_token = ws.headers.get("x-verso-bridge-token")
    await ws.accept()

    import asyncio
    loop = asyncio.get_running_loop()
    client_name = "VersoWork Browser Extension"
    browser_family = "chromium"

    if not browser_bridge.hub.verify_bridge_token(header_token, origin=origin):
        # Require an immediate first-frame auth handshake within 5 seconds (browser
        # WebSocket API in JS cannot set arbitrary custom headers).
        try:
            raw = await asyncio.wait_for(ws.receive_text(), timeout=5.0)
            hello = json.loads(raw)
        except Exception:
            await ws.close(code=4001, reason="Authentication handshake timeout")
            return
        if hello.get("type") != "auth" or not browser_bridge.hub.verify_bridge_token(
            hello.get("token"), origin=origin
        ):
            await ws.close(code=4001, reason="Invalid bridge token")
            return
        client_name = str(hello.get("client_name") or client_name)
        browser_family = str(hello.get("browser_family") or browser_family)

    sid = browser_bridge.hub.register_ws(
        ws,
        loop,
        origin=origin,
        client_name=client_name,
        browser_family=browser_family,
    )
    await ws.send_text(json.dumps({
        "type": "auth_ok",
        "session_id": sid,
        "server_time": int(time.time()),
    }))

    try:
        while True:
            raw_msg = await ws.receive_text()
            msg = json.loads(raw_msg)
            mtype = msg.get("type")
            if mtype == "ping":
                sent_ts = msg.get("ts")
                now_ms = int(time.time() * 1000)
                lat = (now_ms - int(sent_ts)) if isinstance(sent_ts, (int, float)) else None
                browser_bridge.hub.touch_ws(
                    sid,
                    latency_ms=lat if (lat is not None and 0 <= lat < 60_000) else None,
                    active_tab=msg.get("active_tab") if isinstance(msg.get("active_tab"), dict) else None,
                )
                await ws.send_text(json.dumps({"type": "pong", "ts": sent_ts, "server_ms": now_ms}))
            elif mtype == "rpc_response":
                req_id = str(msg.get("id") or "")
                browser_bridge.hub.touch_ws(sid)
                browser_bridge.hub.resolve_rpc(req_id, msg)
            elif mtype == "push_context":
                payload = msg.get("payload") or {}
                url = str(payload.get("url") or "")
                d, _ = browser_bridge.check_url_policy(url, "snapshot")
                if d != "deny":
                    entry = browser_bridge.hub.push_context(payload)
                    await ws.send_text(json.dumps({"type": "context_ack", "id": entry["id"]}))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        browser_bridge.hub.unregister_ws(sid)
