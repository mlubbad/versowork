"""Code workspace routes — unified bridge supporting both registered harness workspaces
(``workspace_id``) and the legacy per-project sandbox (``project``) when no repository
is attached."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from ocd_core import workspace, workspace_registry
from ocd_core.harness.workspace_fs import JailError, resolve_in_workspace
from ocd_core.harness.workspace_ops import list_workspace_tree, read_workspace_file

from ..deps import current_user

router = APIRouter()


@router.get("/code/tree")
def code_tree(
    project: str | None = None,
    workspace_id: str | None = None,
    user: str = Depends(current_user),
) -> dict:
    """Flat, sorted file tree for the active registered workspace (or project sandbox fallback)."""
    if workspace_id:
        ws = workspace_registry.get(workspace_id)
        if not ws:
            raise HTTPException(404, "unknown workspace")
        return {
            "project": project or "general",
            "workspace_id": workspace_id,
            "root": ws["root"],
            "entries": list_workspace_tree(ws["root"], ws.get("protected")),
        }
    return {"project": project or "general", "entries": workspace.list_tree(project)}


@router.get("/code/file")
def code_file(
    path: str,
    project: str | None = None,
    workspace_id: str | None = None,
    user: str = Depends(current_user),
) -> dict:
    """Contents of one workspace file (traversal-jailed; binary files return no text)."""
    if workspace_id:
        ws = workspace_registry.get(workspace_id)
        if not ws:
            raise HTTPException(404, "unknown workspace")
        try:
            return read_workspace_file(ws["root"], path, ws.get("protected"))
        except JailError as e:
            raise HTTPException(403, str(e)) from e
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        except IsADirectoryError as e:
            raise HTTPException(400, str(e)) from e
    return workspace.read_file(project, path)


@router.get("/code/download")
def code_download(
    path: str,
    project: str | None = None,
    workspace_id: str | None = None,
    user: str = Depends(current_user),
):
    """Download one workspace file as raw bytes (traversal-jailed)."""
    if workspace_id:
        ws = workspace_registry.get(workspace_id)
        if not ws:
            raise HTTPException(404, "unknown workspace")
        try:
            target = resolve_in_workspace(ws["root"], path)
        except JailError as e:
            raise HTTPException(403, str(e)) from e
        if not target.is_file():
            raise HTTPException(404, "file not found")
        return FileResponse(str(target), filename=target.name)

    target = workspace.file_path(project, path)
    if target is None:
        raise HTTPException(404, "file not found")
    return FileResponse(str(target), filename=target.name)
