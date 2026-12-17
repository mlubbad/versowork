"""Harness routes: unified code-workspace authority, editor I/O, staged per-hunk patch
proposals, scoped test runner (with disposable worktrees and process-group Cancel),
and non-destructive checkpoint restoration.

NOTE (deviation from legacy bare "/workspaces"): app/routes/workspaces.py owns
"/workspaces" for tenancy membership, so code-workspace routes live under
"/harness/workspaces".
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from ocd_core import config, workspace_registry
from ocd_core.harness.arena import ArenaRunner
from ocd_core.harness.checkpoints import CheckpointStore
from ocd_core.harness.external_cli import ExternalHarnessRunner, list_external_harnesses
from ocd_core.harness.proposals import ProposalStore, StaleProposalError
from ocd_core.harness.test_runner import WorkspaceTestRunner
from ocd_core.harness.workspace_fs import JailError
from ocd_core.harness.workspace_ops import (
    ProtectedPathError,
    StaleBufferError,
    extract_context_selection,
    list_workspace_tree,
    read_workspace_file,
    search_workspace,
    write_workspace_file,
)
from ocd_core.harness.worktree_manager import (
    WorktreeCleanupBlockedError,
    WorktreeError,
    WorktreeManager,
    WorktreeMergeConflictError,
)
from pydantic import BaseModel, Field

from ..deps import current_user

router = APIRouter(prefix="/harness/workspaces")

_RULE_PATTERN = re.compile(r"^([a-z_][a-z0-9_]*|\*)(\(.*\))?$")
_test_runner: WorkspaceTestRunner | None = None
_ext_runner: ExternalHarnessRunner | None = None
_arena_runner: ArenaRunner | None = None


def _require_ws(wid: str) -> dict:
    ws = workspace_registry.get(wid)
    if not ws:
        raise HTTPException(404, "unknown workspace")
    return ws


def _ckpt_store() -> CheckpointStore:
    return CheckpointStore(config.REPO_ROOT / "checkpoints")


def _prop_store() -> ProposalStore:
    return ProposalStore(config.REPO_ROOT / "proposals")


def _runner() -> WorkspaceTestRunner:
    global _test_runner
    base = config.REPO_ROOT / "worktrees"
    if _test_runner is None or _test_runner.worktree_base != base:
        _test_runner = WorkspaceTestRunner(base)
    return _test_runner


def _wt_manager() -> WorktreeManager:
    return WorktreeManager(config.REPO_ROOT)


def _external_runner() -> ExternalHarnessRunner:
    global _ext_runner
    root = Path(config.REPO_ROOT).resolve()
    if _ext_runner is None or _ext_runner.data_root != root:
        _ext_runner = ExternalHarnessRunner(root)
    return _ext_runner


def _arena() -> ArenaRunner:
    global _arena_runner
    root = Path(config.REPO_ROOT).resolve()
    if _arena_runner is None or _arena_runner.data_root != root:
        _arena_runner = ArenaRunner(root)
    return _arena_runner


class WorkspaceCreate(BaseModel):
    root: str


class RulesBody(BaseModel):
    allow: list[str] = []
    deny: list[str] = []
    ask: list[str] = []


class RestoreBody(BaseModel):
    what: Literal["files", "both"] = "files"
    force: bool = False


class FileWriteBody(BaseModel):
    path: str
    content: str
    expected_sha256: str | None = None
    allow_protected: bool = False


class ContextExtractBody(BaseModel):
    path: str
    start_line: int | None = None
    end_line: int | None = None
    permission_mode: str = "default"
    allow_protected: bool = False


class ProposalEditItem(BaseModel):
    op: Literal["modify", "create", "delete", "rename"] = "modify"
    path: str
    new_path: str | None = None
    old_text: str | None = None
    new_text: str | None = None
    content: str | None = None


class ProposalCreateBody(BaseModel):
    summary: str = ""
    edits: list[ProposalEditItem] = Field(default_factory=list)
    turn_id: str | None = None
    session_id: str | None = None


class ProposalApplyBody(BaseModel):
    accepted_hunk_ids: list[str] | None = None
    declined_file_paths: list[str] | None = None
    allow_protected: bool = False


class TestRunBody(BaseModel):
    command: str | None = None
    use_worktree: bool = False
    proposal_id: str | None = None
    accepted_hunk_ids: list[str] | None = None
    declined_file_paths: list[str] | None = None
    timeout_s: float = 120.0
    wait: bool = False


def _validate_rules(body: RulesBody) -> None:
    for rule in (*body.allow, *body.deny, *body.ask):
        if not _RULE_PATTERN.match(rule):
            raise HTTPException(422, f"invalid rule: {rule!r}")


@router.post("")
def create_workspace(body: WorkspaceCreate, user: str = Depends(current_user)) -> dict:
    try:
        return workspace_registry.register(body.root)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("")
def list_workspaces(user: str = Depends(current_user)) -> list[dict]:
    return workspace_registry.list_recents()


@router.get("/{wid}")
def get_workspace(wid: str, user: str = Depends(current_user)) -> dict:
    return _require_ws(wid)


@router.put("/{wid}/rules")
def set_rules(wid: str, body: RulesBody, user: str = Depends(current_user)) -> dict:
    _require_ws(wid)
    _validate_rules(body)
    workspace_registry.set_rules(wid, body.model_dump())
    return {"ok": True}


# --- Unified File Tree, Search, Read, Optimistic-Concurrency Save, Context Selection ---


@router.get("/{wid}/tree")
def workspace_tree(wid: str, user: str = Depends(current_user)) -> dict:
    ws = _require_ws(wid)
    entries = list_workspace_tree(ws["root"], ws.get("protected"))
    return {"workspace_id": wid, "root": ws["root"], "entries": entries}


@router.get("/{wid}/search")
def workspace_search(wid: str, q: str = "", limit: int = 80,
                     user: str = Depends(current_user)) -> dict:
    ws = _require_ws(wid)
    bounded = max(1, min(int(limit), 200))
    matches = search_workspace(ws["root"], q, ws.get("protected"), limit=bounded)
    return {"workspace_id": wid, "query": q, "matches": matches}


@router.get("/{wid}/file")
def workspace_read_file(wid: str, path: str, user: str = Depends(current_user)) -> dict:
    ws = _require_ws(wid)
    try:
        return read_workspace_file(ws["root"], path, ws.get("protected"))
    except JailError as e:
        raise HTTPException(403, str(e)) from e
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except IsADirectoryError as e:
        raise HTTPException(400, str(e)) from e


@router.put("/{wid}/file")
def workspace_write_file(wid: str, body: FileWriteBody,
                         user: str = Depends(current_user)) -> dict:
    ws = _require_ws(wid)
    try:
        return write_workspace_file(
            ws["root"],
            body.path,
            body.content,
            expected_sha256=body.expected_sha256,
            protected_globs=ws.get("protected"),
            allow_protected=body.allow_protected,
        )
    except JailError as e:
        raise HTTPException(403, str(e)) from e
    except ProtectedPathError as e:
        raise HTTPException(403, {"code": "protected_file", "detail": str(e)}) from e
    except StaleBufferError as e:
        raise HTTPException(
            409,
            {
                "code": "stale_buffer",
                "detail": str(e),
                "path": e.path,
                "expected_sha256": e.expected,
                "actual_sha256": e.actual,
            },
        ) from e
    except IsADirectoryError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/{wid}/context")
def workspace_extract_context(wid: str, body: ContextExtractBody,
                              user: str = Depends(current_user)) -> dict:
    ws = _require_ws(wid)
    try:
        return extract_context_selection(
            ws,
            body.path,
            body.start_line,
            body.end_line,
            permission_mode=body.permission_mode,
            allow_protected=body.allow_protected,
        )
    except (JailError, ProtectedPathError, PermissionError) as e:
        raise HTTPException(403, str(e)) from e
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


# --- Staged Multi-File & Per-Hunk Patch Proposals ---


@router.get("/{wid}/proposals")
def list_workspace_proposals(wid: str, user: str = Depends(current_user)) -> dict:
    ws = _require_ws(wid)
    items = _prop_store().list_proposals(workspace_id=wid, workspace_root=ws["root"])
    return {"workspace_id": wid, "proposals": items}


@router.post("/{wid}/proposals")
def create_workspace_proposal(wid: str, body: ProposalCreateBody,
                              user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _prop_store().create_proposal(
            workspace_id=wid,
            workspace_root=ws["root"],
            edits=[e.model_dump() for e in body.edits],
            summary=body.summary,
            turn_id=body.turn_id,
            session_id=body.session_id,
            protected_globs=ws.get("protected"),
        )
    except JailError as e:
        raise HTTPException(403, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/{wid}/proposals/{proposal_id}")
def get_workspace_proposal(wid: str, proposal_id: str,
                           user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _prop_store().inspect_proposal(proposal_id, workspace_id=wid, workspace_root=ws["root"])
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{wid}/proposals/{proposal_id}/decline")
def decline_workspace_proposal(wid: str, proposal_id: str,
                               user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _prop_store().decline_proposal(proposal_id, workspace_id=wid, workspace_root=ws["root"])
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{wid}/proposals/{proposal_id}/apply")
def apply_workspace_proposal(wid: str, proposal_id: str, body: ProposalApplyBody,
                             user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _prop_store().apply_proposal(
            proposal_id,
            workspace_id=wid,
            workspace_root=ws["root"],
            checkpoint_store=_ckpt_store(),
            accepted_hunk_ids=body.accepted_hunk_ids,
            declined_file_paths=body.declined_file_paths,
            allow_protected=body.allow_protected,
        )
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except (JailError, ProtectedPathError) as e:
        raise HTTPException(403, str(e)) from e
    except StaleProposalError as e:
        raise HTTPException(
            409,
            {
                "code": "stale_proposal",
                "detail": str(e),
                "stale_files": e.stale_files,
                "stale_hunks": e.stale_hunks,
            },
        ) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


# --- Scoped Test Runner & Disposable Worktree Verification ---


@router.post("/{wid}/tests/run")
def run_workspace_tests(wid: str, body: TestRunBody,
                        user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _runner().start_run(
            workspace_id=wid,
            workspace_root=ws["root"],
            command=body.command,
            use_worktree=body.use_worktree,
            proposal_id=body.proposal_id,
            accepted_hunk_ids=body.accepted_hunk_ids,
            declined_file_paths=body.declined_file_paths,
            proposal_store=_prop_store(),
            checkpoint_store=_ckpt_store(),
            timeout_s=body.timeout_s,
            wait=body.wait,
        )
    except PermissionError as e:
        raise HTTPException(403, str(e)) from e
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except StaleProposalError as e:
        raise HTTPException(
            409,
            {"code": "stale_proposal", "detail": str(e), "stale_files": e.stale_files, "stale_hunks": e.stale_hunks},
        ) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/{wid}/tests/{run_id}")
def get_workspace_test_run(wid: str, run_id: str,
                           user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    try:
        return _runner().get_run(run_id, workspace_id=wid)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{wid}/tests/{run_id}/cancel")
def cancel_workspace_test_run(wid: str, run_id: str,
                              user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    try:
        return _runner().cancel_run(run_id, workspace_id=wid)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


# --- Non-Destructive Checkpoints & Rewind ---


@router.get("/{wid}/checkpoints/{turn_id}")
def list_checkpoints(wid: str, turn_id: str, user: str = Depends(current_user)) -> list[dict]:
    ws = _require_ws(wid)
    store = _ckpt_store()
    if not store.owned_by(turn_id, ws["root"]):
        return []
    return store.list(turn_id)


@router.post("/{wid}/checkpoints/{turn_id}/restore")
def restore_checkpoint(wid: str, turn_id: str, body: RestoreBody,
                       user: str = Depends(current_user)) -> dict:
    ws = _require_ws(wid)
    store = _ckpt_store()
    if not store.owned_by(turn_id, ws["root"]):
        raise HTTPException(404, "no such checkpoint for this workspace")
    detail = store.restore_detailed(turn_id, ws["root"], what=body.what, force=body.force)
    return {"ok": True, **detail}


# --- Persistent Per-Session Git Worktrees, 4-Gate Preflight, & Hook-Safe Git/PR ---


class WorktreeCreateBody(BaseModel):
    label: str = ""
    session_id: str | None = None
    base_ref: str | None = None


class WorktreeCommitBody(BaseModel):
    message: str


class WorktreeIntegrateBody(BaseModel):
    mode: Literal["proposal", "merge", "pr"] = "proposal"
    title: str = ""
    body: str = ""
    draft: bool = False


class WorktreeRemoveBody(BaseModel):
    force: bool = False


@router.get("/{wid}/worktrees")
def list_session_worktrees(wid: str, include_removed: bool = False,
                           user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    return {"workspace_id": wid, "worktrees": _wt_manager().list_worktrees(wid, include_removed=include_removed)}


@router.post("/{wid}/worktrees")
def create_session_worktree(wid: str, body: WorktreeCreateBody,
                            user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _wt_manager().create_worktree(
            workspace_id=wid,
            workspace_root=ws["root"],
            label=body.label,
            session_id=body.session_id,
            base_ref=body.base_ref,
        )
    except WorktreeError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/{wid}/worktrees/{wt_id}/preflight")
def preflight_session_worktree(wid: str, wt_id: str,
                               user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    try:
        return _wt_manager().preflight(wt_id, workspace_id=wid)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{wid}/worktrees/{wt_id}/commit")
def commit_session_worktree(wid: str, wt_id: str, body: WorktreeCommitBody,
                            user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    try:
        return _wt_manager().commit_worktree(wt_id, message=body.message, workspace_id=wid)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/{wid}/worktrees/{wt_id}/integrate")
def integrate_session_worktree(wid: str, wt_id: str, body: WorktreeIntegrateBody,
                               user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    try:
        return _wt_manager().integrate_worktree(
            wt_id,
            mode=body.mode,
            workspace_id=wid,
            proposal_store=_prop_store(),
            title=body.title,
            body=body.body,
            draft=body.draft,
        )
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except WorktreeMergeConflictError as e:
        raise HTTPException(
            409,
            {"code": "merge_conflict", "detail": str(e), "conflicts": e.conflicts, "output": e.raw_output},
        ) from e
    except (WorktreeError, ValueError) as e:
        raise HTTPException(400, str(e)) from e


@router.post("/{wid}/worktrees/{wt_id}/remove")
def remove_session_worktree(wid: str, wt_id: str, body: WorktreeRemoveBody,
                            user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    try:
        return _wt_manager().remove_worktree(wt_id, workspace_id=wid, force=body.force)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except WorktreeCleanupBlockedError as e:
        raise HTTPException(
            409,
            {"code": "cleanup_blocked", "detail": str(e), "preflight": e.preflight},
        ) from e
    except WorktreeError as e:
        raise HTTPException(400, str(e)) from e


# --- External CLI Harness Adapter (claude / codex / opencode -> ProposalStore Bridge) ---


class ExternalHarnessRunBody(BaseModel):
    harness_id: str
    goal: str
    selection_context: str = ""
    timeout_s: float = Field(default=180.0, ge=1.0, le=900.0)
    wait: bool = False


@router.get("/{wid}/external-harnesses")
def get_external_harnesses(wid: str, user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    return {"workspace_id": wid, "harnesses": list_external_harnesses()}


@router.get("/{wid}/external-runs")
def list_workspace_external_runs(wid: str, user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    return {"workspace_id": wid, "runs": _external_runner().list_runs(wid)}


@router.post("/{wid}/external-runs")
def start_workspace_external_run(wid: str, body: ExternalHarnessRunBody,
                                 user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _external_runner().start_run(
            workspace_id=wid,
            workspace_root=ws["root"],
            harness_id=body.harness_id,
            goal=body.goal,
            proposal_store=_prop_store(),
            selection_context=body.selection_context,
            protected_globs=ws.get("protected"),
            timeout_s=body.timeout_s,
            wait=body.wait,
        )
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except (WorktreeError, ValueError) as e:
        raise HTTPException(400, str(e)) from e


@router.get("/{wid}/external-runs/{run_id}")
def get_workspace_external_run(wid: str, run_id: str,
                               user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    try:
        return _external_runner().get_run(run_id, workspace_id=wid)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{wid}/external-runs/{run_id}/cancel")
def cancel_workspace_external_run(wid: str, run_id: str,
                                  user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    try:
        return _external_runner().cancel_run(run_id, workspace_id=wid)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


# --- 2-Contender Compare Solutions Arena in Isolated Worktrees (Merit-Only Ranking) ---


class ArenaContenderInput(BaseModel):
    kind: Literal["model", "external_cli"] = "model"
    label: str = ""
    provider: str | None = None
    model: str = ""
    effort: str = "Low"
    harness_id: str | None = None


class ArenaStartBody(BaseModel):
    goal: str
    contenders: list[ArenaContenderInput]
    selection_context: str = ""
    test_command: str | None = None
    timeout_s: float = Field(default=180.0, ge=2.0, le=900.0)
    wait: bool = False


@router.get("/{wid}/arena")
def list_workspace_arenas(wid: str, user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    return {"workspace_id": wid, "arenas": _arena().list_arenas(wid)}


@router.post("/{wid}/arena")
def start_workspace_arena(wid: str, body: ArenaStartBody,
                          user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _arena().start_arena(
            workspace_id=wid,
            workspace_root=ws["root"],
            goal=body.goal,
            contenders=[c.model_dump() for c in body.contenders],
            selection_context=body.selection_context,
            test_command=body.test_command,
            protected_globs=ws.get("protected"),
            timeout_s=body.timeout_s,
            wait=body.wait,
        )
    except PermissionError as e:
        raise HTTPException(403, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/{wid}/arena/{arena_id}")
def get_workspace_arena(wid: str, arena_id: str,
                        user: str = Depends(current_user)) -> dict[str, Any]:
    _require_ws(wid)
    try:
        return _arena().get_arena(arena_id, workspace_id=wid)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{wid}/arena/{arena_id}/adopt/{contender_id}")
def adopt_workspace_arena_contender(wid: str, arena_id: str, contender_id: str,
                                    user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _arena().adopt_contender(
            arena_id,
            contender_id,
            workspace_id=wid,
            workspace_root=ws["root"],
            proposal_store=_prop_store(),
            protected_globs=ws.get("protected"),
        )
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


# --- Next-Gen Workbench: Terminal, Dev-Servers, Security Shield, Memory, Handoff, PR/CI & Hunk Comments (SKY-1181) ---


class ProposalCommentBody(BaseModel):
    file_path: str
    hunk_id: str
    body: str
    line_hint: int | None = None


class ProposalRevisionBody(BaseModel):
    extra_note: str = ""


class WorkbenchExecBody(BaseModel):
    command: str
    kind: Literal["terminal", "dev_server"] = "terminal"
    label: str = ""
    expected_port: int | None = None
    background: bool = False
    timeout_s: float = Field(default=45.0, ge=1.0, le=600.0)
    permission_mode: str = "default"


class ProjectMemoryInitBody(BaseModel):
    path: str = "VERSOWORK.md"
    content: str | None = None


class SessionHandoffBody(BaseModel):
    goal: str = ""
    notes: str = ""
    persist: bool = True


@router.post("/{wid}/proposals/{proposal_id}/comments")
def add_workspace_proposal_comment(wid: str, proposal_id: str, body: ProposalCommentBody,
                                   user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _prop_store().add_review_comment(
            proposal_id,
            workspace_id=wid,
            workspace_root=ws["root"],
            file_path=body.file_path,
            hunk_id=body.hunk_id,
            body=body.body,
            line_hint=body.line_hint,
        )
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.delete("/{wid}/proposals/{proposal_id}/comments/{comment_id}")
def delete_workspace_proposal_comment(wid: str, proposal_id: str, comment_id: str,
                                      user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _prop_store().delete_review_comment(
            proposal_id,
            comment_id,
            workspace_id=wid,
            workspace_root=ws["root"],
        )
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{wid}/proposals/{proposal_id}/revision-prompt")
def format_workspace_proposal_revision(wid: str, proposal_id: str, body: ProposalRevisionBody,
                                       user: str = Depends(current_user)) -> dict[str, Any]:
    ws = _require_ws(wid)
    try:
        return _prop_store().format_revision_prompt(
            proposal_id,
            workspace_id=wid,
            workspace_root=ws["root"],
            extra_note=body.extra_note,
        )
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/{wid}/trust")
def get_workspace_trust_and_memory(wid: str, user: str = Depends(current_user)) -> dict[str, Any]:
    from ocd_core.harness.code_workbench import scan_repository_trust

    ws = _require_ws(wid)
    return {"workspace_id": wid, **scan_repository_trust(ws["root"])}


@router.post("/{wid}/memory/init")
def init_workspace_project_memory(wid: str, body: ProjectMemoryInitBody,
                                  user: str = Depends(current_user)) -> dict[str, Any]:
    from ocd_core.harness.code_workbench import init_or_update_project_memory

    ws = _require_ws(wid)
    try:
        return init_or_update_project_memory(
            ws["root"],
            path=body.path,
            content=body.content,
            protected_globs=ws.get("protected"),
        )
    except (JailError, ProtectedPathError) as e:
        raise HTTPException(403, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/{wid}/handoff")
def create_workspace_session_handoff(wid: str, body: SessionHandoffBody,
                                     user: str = Depends(current_user)) -> dict[str, Any]:
    from ocd_core.harness.code_workbench import generate_session_handoff

    ws = _require_ws(wid)
    props = _prop_store().list_proposals(workspace_id=wid, workspace_root=ws["root"])
    wts = _wt_manager().list_worktrees(wid)
    return generate_session_handoff(
        workspace_id=wid,
        workspace_root=ws["root"],
        goal=body.goal,
        notes=body.notes,
        proposals=props,
        worktrees=wts,
        persist=body.persist,
    )


@router.get("/{wid}/workbench/processes")
def list_workspace_workbench_processes(wid: str, user: str = Depends(current_user)) -> dict[str, Any]:
    from ocd_core.harness.code_workbench import discover_dev_servers, get_lifecycle_manager

    ws = _require_ws(wid)
    mgr = get_lifecycle_manager()
    return {
        "workspace_id": wid,
        "processes": mgr.list_processes(wid),
        "dev_server_presets": discover_dev_servers(ws["root"]),
    }


@router.post("/{wid}/workbench/exec")
def exec_workspace_workbench_command(wid: str, body: WorkbenchExecBody,
                                     user: str = Depends(current_user)) -> dict[str, Any]:
    from ocd_core.harness.code_workbench import get_lifecycle_manager

    ws = _require_ws(wid)
    try:
        return get_lifecycle_manager().execute(
            workspace_id=wid,
            workspace_root=ws["root"],
            command=body.command,
            kind=body.kind,
            label=body.label,
            expected_port=body.expected_port,
            background=body.background,
            timeout_s=body.timeout_s,
            permission_mode=body.permission_mode,
        )
    except PermissionError as e:
        raise HTTPException(403, str(e)) from e
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/{wid}/workbench/processes/{proc_id}")
def get_workspace_workbench_process(wid: str, proc_id: str,
                                    user: str = Depends(current_user)) -> dict[str, Any]:
    from ocd_core.harness.code_workbench import get_lifecycle_manager

    _require_ws(wid)
    try:
        return get_lifecycle_manager().get_process(wid, proc_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{wid}/workbench/processes/{proc_id}/stop")
def stop_workspace_workbench_process(wid: str, proc_id: str,
                                     user: str = Depends(current_user)) -> dict[str, Any]:
    from ocd_core.harness.code_workbench import get_lifecycle_manager

    _require_ws(wid)
    try:
        return get_lifecycle_manager().stop_process(wid, proc_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{wid}/workbench/reap")
def reap_workspace_workbench_processes(wid: str, user: str = Depends(current_user)) -> dict[str, Any]:
    from ocd_core.harness.code_workbench import get_lifecycle_manager

    _require_ws(wid)
    return get_lifecycle_manager().reap_workspace(wid)


@router.get("/{wid}/git/pr-status")
def get_workspace_git_pr_status(wid: str, branch: str | None = None,
                                user: str = Depends(current_user)) -> dict[str, Any]:
    from ocd_core.harness.code_workbench import inspect_pr_and_ci_status

    ws = _require_ws(wid)
    return {"workspace_id": wid, **inspect_pr_and_ci_status(ws["root"], branch=branch)}
