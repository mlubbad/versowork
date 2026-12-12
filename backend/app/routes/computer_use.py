"""FastAPI management routes for Cross-Platform Computer Use (SKY-1152)."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, status
from ocd_core import computer_use, observability, settings
from pydantic import BaseModel

from ..deps import current_user, require_workspace_role

router = APIRouter(prefix="/computer-use", tags=["computer-use"])


class ComputerUsePolicyUpdate(BaseModel):
    enabled: bool | None = None
    require_approval: bool | None = None
    denied_apps: list[str] | None = None


@router.get("/status")
def get_computer_use_status(_: str = Depends(current_user)) -> dict:
    return computer_use.engine.status_snapshot(probe_os=True)


@router.put("/policy")
def update_computer_use_policy(
    body: ComputerUsePolicyUpdate,
    _: str = Depends(require_workspace_role("member")),
) -> dict:
    patch: dict = {}
    if body.enabled is not None:
        patch["computer_use_enabled"] = bool(body.enabled)
        if not body.enabled:
            computer_use.engine.emergency_stop()
    if body.require_approval is not None:
        patch["computer_use_require_approval"] = bool(body.require_approval)
    if body.denied_apps is not None:
        patch["computer_use_denied_apps"] = computer_use.sanitize_denied_apps(body.denied_apps)
    if patch:
        settings.save_settings(patch)
        observability.audit({"event": "computer_use_policy_updated", "patch": list(patch.keys())})
    return computer_use.engine.status_snapshot(probe_os=False)


@router.post("/install-driver")
async def install_computer_use_driver(
    _: str = Depends(require_workspace_role("member")),
) -> dict:
    try:
        meta = await asyncio.to_thread(computer_use.install_driver)
        observability.audit({
            "event": "computer_use_driver_installed",
            "version": meta.get("version"),
            "platform": meta.get("platform"),
        })
        return {"ok": True, "driver": meta, "status": computer_use.engine.status_snapshot(probe_os=True)}
    except Exception as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc


@router.post("/request-permissions")
async def request_os_permissions(
    _: str = Depends(require_workspace_role("member")),
) -> dict:
    perms = await asyncio.to_thread(computer_use.engine.probe_permissions, prompt=True)
    return {"ok": True, "permissions": perms, "status": computer_use.engine.status_snapshot(probe_os=False)}


@router.post("/emergency-stop")
def emergency_stop_computer_use(
    _: str = Depends(require_workspace_role("member")),
) -> dict:
    res = computer_use.engine.emergency_stop()
    settings.save_settings({"computer_use_enabled": False})
    observability.audit({"event": "computer_use_emergency_stop"})
    return {**res, "status": computer_use.engine.status_snapshot(probe_os=False)}
