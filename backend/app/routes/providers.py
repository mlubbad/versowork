"""BYOK model-provider management (Phase 1).

Lists the available model providers and lets the user store/clear their own API
key per provider. Keys are written to the OS keychain / encrypted store via
ocd_core.secrets and are NEVER returned by any endpoint — only a `has_key` flag.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from ocd_core import llm
from ocd_core.llm import keys as llm_keys
from ocd_core.llm import subscriptions as llm_subs
from ocd_core.llm.client import LLMConfigError
from pydantic import BaseModel

from ..deps import current_user

router = APIRouter()


class KeyBody(BaseModel):
    key: str


class OAuthStartBody(BaseModel):
    open_browser: bool = False
    prefer_device_code: bool = False


class OAuthCompleteBody(BaseModel):
    code: str
    flow_id: str | None = None


def _provider_view(p, *, has_key: bool, default_id: str) -> dict:
    sub_view = llm_subs.subscription_status(p.id) if p.auth_mode == "subscription" else None
    return {
        "id": p.id,
        "label": p.label,
        "auth_mode": p.auth_mode,
        "subscription": sub_view,
        "is_local": p.is_local,
        "requires_key": p.requires_key,
        # Key-optional providers (Vertex AI) authenticate without a stored key
        # (ADC) but accept one as an override; the hint explains the setup.
        "key_optional": p.key_optional,
        "key_hint": p.key_hint,
        "has_key": has_key,
        "default_model": p.default_model,
        "models": list(p.models),
        "docs": p.docs,
        "is_default": p.id == default_id,
    }


@router.get("/providers")
def list_providers(user: str = Depends(current_user)) -> list[dict]:
    # has_key is a per-provider secret-store read (a slow OS-keychain IPC on the desktop);
    # resolve them all in ONE concurrent sweep instead of N serial round-trips, and read
    # the default provider once rather than per row.
    provs = llm.list_providers()
    keys = llm_keys.has_key_map([p.id for p in provs])
    default_id = llm.default_provider_id()
    return [_provider_view(p, has_key=keys[p.id], default_id=default_id) for p in provs]


@router.put("/providers/{provider_id}/key")
def set_provider_key(provider_id: str, body: KeyBody,
                     user: str = Depends(current_user)) -> dict:
    llm_keys.set_api_key(provider_id, body.key)
    llm.reset_clients()  # rebuild the client with the new key on next use
    return {"id": provider_id, "has_key": llm_keys.has_key(provider_id)}


@router.delete("/providers/{provider_id}/key")
def delete_provider_key(provider_id: str, user: str = Depends(current_user)) -> dict:
    llm_keys.delete_api_key(provider_id)
    llm.reset_clients()
    return {"id": provider_id, "has_key": llm_keys.has_key(provider_id)}


@router.post("/providers/{provider_id}/test")
def test_provider(provider_id: str, user: str = Depends(current_user)) -> dict:
    """Verify a BYOK provider is reachable and the key works (a 1-token completion)."""
    ok, detail = llm.probe_provider(provider_id)
    return {"id": provider_id, "ok": ok, "detail": detail}


@router.get("/providers/{provider_id}/available-models")
def available_models(provider_id: str, user: str = Depends(current_user)) -> dict:
    """The models the provider's endpoint currently serves (live GET /models). Powers the
    UI's "Load models", so a provider with a large/rotating catalog (e.g. NVIDIA NIM) is
    populated from its real list. Never raises — a failure returns ok=False + detail."""
    try:
        return {"id": provider_id, "ok": True, "models": llm.list_provider_models(provider_id)}
    except Exception as e:  # noqa: BLE001 - report any failure as a clean status
        return {"id": provider_id, "ok": False, "models": [], "detail": str(e)[:200]}


@router.get("/providers/capabilities")
def model_capabilities(model: str, provider: str | None = None,
                       user: str = Depends(current_user)) -> dict:
    """Explicit 5-dimension capability matrix for a specific model id."""
    from ocd_core.llm import catalog
    caps = catalog.capabilities(model)
    return {"model": model, "provider": provider, "capabilities": caps.to_dict()}


@router.get("/providers/{provider_id}/models")
def provider_models(provider_id: str, user: str = Depends(current_user)) -> dict:
    from ocd_core.llm import catalog
    prov = llm.get_provider(provider_id)
    models = list(prov.models) or ([prov.default_model] if prov.default_model else [])
    return {"id": provider_id,
            "models": [{"id": m, "capabilities": catalog.capabilities(m).to_dict()}
                       for m in models]}


@router.post("/providers/{provider_id}/oauth/start")
def start_provider_oauth(provider_id: str, body: OAuthStartBody,
                         user: str = Depends(current_user)) -> dict:
    try:
        return llm_subs.start_oauth_flow(
            provider_id,
            open_browser=body.open_browser,
            prefer_device_code=body.prefer_device_code,
        )
    except LLMConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/providers/oauth/flows/{flow_id}")
def poll_provider_oauth(flow_id: str, user: str = Depends(current_user)) -> dict:
    return llm_subs.poll_oauth_flow(flow_id)


@router.post("/providers/{provider_id}/oauth/complete")
def complete_provider_oauth(provider_id: str, body: OAuthCompleteBody,
                            user: str = Depends(current_user)) -> dict:
    try:
        account = llm_subs.complete_oauth_flow(
            provider_id,
            body.code,
            flow_id=body.flow_id,
        )
        return {"id": provider_id, "has_key": True, "subscription": account}
    except LLMConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/providers/{provider_id}/oauth/import-local")
def import_local_provider_oauth(provider_id: str,
                                user: str = Depends(current_user)) -> dict:
    try:
        account = llm_subs.import_local_subscription(provider_id)
        llm.reset_clients()
        return {"id": provider_id, "has_key": True, "subscription": account}
    except LLMConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/providers/{provider_id}/oauth")
def disconnect_provider_oauth(provider_id: str,
                              user: str = Depends(current_user)) -> dict:
    llm_subs.disconnect_subscription(provider_id)
    llm.reset_clients()
    return {
        "id": provider_id,
        "has_key": False,
        "subscription": llm_subs.subscription_status(provider_id),
    }
